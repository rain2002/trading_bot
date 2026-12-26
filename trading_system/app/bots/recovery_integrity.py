"""Shared recovery, ownership-aware locked trade logging, and full-accounting reconciliation."""

from contextlib import contextmanager
from datetime import datetime, timezone
import os
import socket
import sqlite3
import sys
import threading
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd


def parse_fill_timestamp(raw_ts: Any) -> datetime:
    """Parses a SQLite fill timestamp into a timezone-aware UTC datetime; fails closed if invalid."""
    if not raw_ts or str(raw_ts).strip() == "":
        raise ValueError("FAIL_CLOSED: Missing historical fill timestamp.")
    try:
        dt = datetime.fromisoformat(str(raw_ts).strip().replace(" ", "T"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception as exc:
        raise ValueError(f"FAIL_CLOSED: Invalid historical fill timestamp {raw_ts!r}: {exc}") from exc


def _is_pid_alive(pid: int) -> bool:
    """Checks whether a process ID is currently alive on the local host."""
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        handle = ctypes.windll.kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return False
        try:
            exit_code = ctypes.c_ulong()
            if ctypes.windll.kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return exit_code.value == 259  # STILL_ACTIVE
            return True
        finally:
            ctypes.windll.kernel32.CloseHandle(handle)
    try:
        os.kill(int(pid), 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


_THREAD_LOCKS_GUARD = threading.Lock()
_THREAD_LOCKS: Dict[str, threading.RLock] = {}


def _get_thread_lock(lock_path: str) -> threading.RLock:
    with _THREAD_LOCKS_GUARD:
        if lock_path not in _THREAD_LOCKS:
            _THREAD_LOCKS[lock_path] = threading.RLock()
        return _THREAD_LOCKS[lock_path]


class _FenceLease:
    """
    Represents an active lock lease with atomic renewal, SQLite-backed fencing
    (`BEGIN IMMEDIATE`), and atomic write guarding.
    """

    def __init__(self, target_path: str, lock_path: str, host: str, pid: int, fence_token: str, stale_after_s: float):
        self.target_path = target_path
        self.lock_path = lock_path
        self.lease_db_path = f"{target_path}.lease.db"
        self.host = host
        self.pid = pid
        self.fence_token = fence_token
        self.stale_after_s = stale_after_s

    def _connect_lease_db(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.lease_db_path, timeout=10.0, isolation_level=None)
        conn.execute("PRAGMA journal_mode=DELETE;")
        conn.execute("PRAGMA synchronous=FULL;")
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS lock_leases (
                resource TEXT PRIMARY KEY,
                fence_token TEXT NOT NULL,
                updated_at REAL NOT NULL
            );
            """
        )
        return conn

    def register_in_db(self) -> None:
        conn = self._connect_lease_db()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                "INSERT OR REPLACE INTO lock_leases (resource, fence_token, updated_at) VALUES (?, ?, ?)",
                (self.target_path, self.fence_token, time.time()),
            )
            conn.execute("COMMIT;")
        finally:
            conn.close()

    def read_owner(self) -> Tuple[str, int, float, str]:
        with open(self.lock_path, "r", encoding="utf-8") as lf:
            parts = lf.read().strip().split("|")
        host = parts[0] if len(parts) >= 2 else ""
        pid = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else -1
        exp = float(parts[2]) if len(parts) >= 3 else 0.0
        tok = parts[3] if len(parts) >= 4 else ""
        return host, pid, exp, tok

    def assert_valid(self) -> None:
        """Fails closed if this lock lease was lost or stolen by another process."""
        try:
            _, _, _, tok = self.read_owner()
        except OSError as exc:
            raise RuntimeError(f"FAIL_CLOSED: Lock lease missing before protected write: {exc}") from exc
        if tok != self.fence_token:
            raise RuntimeError(
                f"FAIL_CLOSED: Lock fencing token lost (expected={self.fence_token}, actual={tok})."
            )
        conn = self._connect_lease_db()
        try:
            row = conn.execute(
                "SELECT fence_token FROM lock_leases WHERE resource = ?", (self.target_path,)
            ).fetchone()
            if row is None or row[0] != self.fence_token:
                actual = row[0] if row is not None else "MISSING"
                raise RuntimeError(
                    f"FAIL_CLOSED: Lock fencing token missing or lost in lease DB (expected={self.fence_token}, actual={actual})."
                )
        finally:
            conn.close()

    @contextmanager
    def atomic_write_guard(self):
        """
        Holds an OS-enforced SQLite `BEGIN IMMEDIATE` exclusive transaction on `lease.db`
        and verifies the fencing token inside that transaction before & during the protected write.
        """
        conn = self._connect_lease_db()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            self.assert_valid()
            yield
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def renew(self) -> bool:
        """Atomically extends lease expiration via temp file + os.replace (never truncating in-place)."""
        try:
            _, _, _, tok = self.read_owner()
            if tok != self.fence_token:
                return False
            new_exp = time.time() + self.stale_after_s
            tmp_renew = f"{self.lock_path}.renew.{os.getpid()}.{uuid.uuid4().hex[:6]}"
            with open(tmp_renew, "w", encoding="utf-8") as lf:
                lf.write(f"{self.host}|{self.pid}|{new_exp:.3f}|{self.fence_token}")
                lf.flush()
                os.fsync(lf.fileno())
            # Re-verify ownership before atomic replace
            _, _, _, tok2 = self.read_owner()
            if tok2 != self.fence_token:
                os.unlink(tmp_renew)
                return False
            os.replace(tmp_renew, self.lock_path)
            return True
        except OSError:
            return False


@contextmanager
def _file_lock(target_path: str, timeout_s: float = 10.0, stale_after_s: float = 60.0):
    """
    Lease-based ownership-aware exclusive lockfile guard with background lease renewal
    and fencing-token validation before protected writes.
    """
    lock_path = f"{target_path}.lock"
    tlock = _get_thread_lock(os.path.abspath(lock_path))
    if not tlock.acquire(timeout=timeout_s):
        raise TimeoutError(f"FAIL_CLOSED: Timed out acquiring thread lock {lock_path}")
    deadline = time.monotonic() + timeout_s
    local_host = socket.gethostname()
    fd = None
    lease = None
    stop_renew = threading.Event()
    renew_thread = None
    try:
        while True:
            try:
                fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                lease_expires = time.time() + stale_after_s
                fence_token = uuid.uuid4().hex[:8]
                os.write(fd, f"{local_host}|{os.getpid()}|{lease_expires:.3f}|{fence_token}".encode("utf-8"))
                os.close(fd)
                fd = None
                lease = _FenceLease(target_path, lock_path, local_host, os.getpid(), fence_token, stale_after_s)
                lease.register_in_db()
                break
            except FileExistsError:
                try:
                    now_ts = time.time()
                    age_s = now_ts - os.path.getmtime(lock_path)
                    with open(lock_path, "r", encoding="utf-8") as lf:
                        parts = lf.read().strip().split("|")
                    owner_host = parts[0] if len(parts) >= 2 else ""
                    owner_pid = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else -1
                    lease_exp = float(parts[2]) if len(parts) >= 3 else (os.path.getmtime(lock_path) + stale_after_s)
                    can_reclaim = False
                    if owner_host == local_host:
                        if owner_pid > 0 and not _is_pid_alive(owner_pid) and (age_s > stale_after_s or now_ts > lease_exp):
                            can_reclaim = True
                    elif now_ts > lease_exp or age_s > stale_after_s:
                        can_reclaim = True

                    if can_reclaim:
                        reclaim_path = f"{lock_path}.reclaim.{os.getpid()}.{uuid.uuid4().hex[:6]}"
                        try:
                            os.rename(lock_path, reclaim_path)
                            os.unlink(reclaim_path)
                            continue
                        except OSError:
                            pass
                except (OSError, ValueError):
                    pass
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"FAIL_CLOSED: Timed out acquiring trade log lock {lock_path}")
                time.sleep(0.02)

        def _renew_loop():
            interval = max(0.02, stale_after_s / 3.0)
            while not stop_renew.wait(interval):
                if not lease.renew():
                    break

        renew_thread = threading.Thread(target=_renew_loop, daemon=True)
        renew_thread.start()
        yield lease
    finally:
        stop_renew.set()
        if renew_thread is not None:
            renew_thread.join(timeout=0.5)
        if fd is not None:
            os.close(fd)
        if lease is not None:
            try:
                _, _, _, tok = lease.read_owner()
                if tok == lease.fence_token:
                    for _ in range(10):
                        try:
                            os.unlink(lock_path)
                            break
                        except PermissionError:
                            time.sleep(0.01)
                        except OSError:
                            break
            except OSError:
                pass
        tlock.release()


def _atomic_write_df(df: pd.DataFrame, path: str) -> None:
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8", newline="") as f:
        df.to_csv(f, index=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)


_INVALID_FILL_ID_PLACEHOLDERS = frozenset({"", "nan", "none", "null"})


def validate_trade_fill_id(fill_id: Optional[str]) -> str:
    """Validates and normalizes a fill_id for newly executed trade writes; fails closed on unusable values."""
    if fill_id is None:
        raise ValueError("FAIL_CLOSED: Missing fill_id for newly executed trade record.")
    cleaned = str(fill_id).strip()
    if cleaned.lower() in _INVALID_FILL_ID_PLACEHOLDERS:
        raise ValueError(f"FAIL_CLOSED: Invalid fill_id {fill_id!r} for newly executed trade record.")
    return cleaned


def append_trade_idempotent(
    trades_file: str,
    bot_name: str,
    symbol: str,
    side: str,
    shares: int,
    price: float,
    total_cost: float,
    fees: float,
    tax: float = 0.0,
    fill_id: Optional[str] = None,
    trade_timestamp: Optional[datetime] = None,
) -> bool:
    """
    Atomically appends a trade row to `trades_file` under an ownership-aware file lock,
    deduplicating by `fill_id`. Returns True if a new row was written, False if skipped.
    """
    side_upper = str(side).strip().upper()
    if side_upper in ("BUY", "SELL"):
        clean_fill_id = validate_trade_fill_id(fill_id)
    elif fill_id is not None and str(fill_id) != "":
        clean_fill_id = validate_trade_fill_id(fill_id)
    else:
        clean_fill_id = ""

    os.makedirs(os.path.dirname(trades_file), exist_ok=True)
    ts_str = (trade_timestamp or datetime.now(timezone.utc)).strftime("%Y-%m-%d %H:%M:%S")
    record = {
        "timestamp": ts_str,
        "bot": bot_name,
        "symbol": symbol,
        "side": side,
        "shares": shares,
        "price": round(price, 4),
        "trade_value": round(shares * price, 2),
        "fees_paid": round(fees, 2),
        "tax_paid": round(tax, 2),
        "net_cash_impact": round(total_cost, 2),
        "fill_id": clean_fill_id,
    }

    with _file_lock(trades_file) as lease:
        if os.path.exists(trades_file) and os.path.getsize(trades_file) > 0:
            existing_df = pd.read_csv(trades_file, dtype={"fill_id": str})
            if "fill_id" not in existing_df.columns:
                existing_df["fill_id"] = ""
            elif clean_fill_id:
                existing_ids = {str(v).strip() for v in existing_df["fill_id"].dropna().astype(str)}
                if clean_fill_id in existing_ids:
                    return False
            new_df = pd.concat([existing_df, pd.DataFrame([record])], ignore_index=True)
        else:
            new_df = pd.DataFrame([record])
        with lease.atomic_write_guard():
            _atomic_write_df(new_df, trades_file)
        return True


def _load_trade_rows(trades_file: str) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]], float]:
    """Loads CSV rows split into (executed_trade_rows, cash_event_rows, total_tax_paid)."""
    if not os.path.exists(trades_file) or os.path.getsize(trades_file) == 0:
        return [], [], 0.0
    df = pd.read_csv(trades_file, dtype={"fill_id": str})
    all_rows = df.to_dict(orient="records")
    trade_rows = [
        r
        for r in all_rows
        if str(r.get("side", "")).upper() in ("BUY", "SELL") and float(r.get("shares", 0) or 0) > 0
    ]
    cash_rows = [
        r
        for r in all_rows
        if str(r.get("side", "")).upper() in ("DIVIDEND_CARRY", "DEPOSIT", "WITHDRAWAL", "CORP_ACTION_CASH")
    ]
    total_tax = sum(float(r.get("tax_paid", 0.0) or 0.0) for r in trade_rows)
    return trade_rows, cash_rows, total_tax


def _fill_content_key(
    symbol: str, side: str, shares: float, price: float, fees: float, tax: float = 0.0
) -> Tuple[str, str, int, float, float, float]:
    return (
        str(symbol),
        str(side).upper(),
        int(round(abs(float(shares)))),
        round(float(price), 2),
        round(float(fees), 2),
        round(float(tax), 2),
    )


def _reconcile_journal_and_trades_1to1(all_fills: List[Dict[str, Any]], trades_records: List[Dict[str, Any]]) -> None:
    """Enforces exact one-to-one reconciliation between SQLite fills and CSV trade records."""
    csv_fill_ids = [
        str(r.get("fill_id", "")).strip()
        for r in trades_records
        if r.get("fill_id") is not None and str(r.get("fill_id", "")).strip() not in ("", "nan", "None")
    ]
    if len(csv_fill_ids) != len(set(csv_fill_ids)):
        raise RuntimeError("FAIL_CLOSED: Duplicate fill_id detected in trade log.")

    if csv_fill_ids and len(csv_fill_ids) == len(trades_records):
        journal_by_id = {str(f["fill_id"]): f for f in all_fills}
        csv_by_id = {str(r["fill_id"]).strip(): r for r in trades_records}
        missing = set(journal_by_id.keys()) - set(csv_by_id.keys())
        unexpected = set(csv_by_id.keys()) - set(journal_by_id.keys())
        if missing:
            raise RuntimeError(f"FAIL_CLOSED: Trade log missing fill_id(s): {sorted(missing)}")
        if unexpected:
            raise RuntimeError(f"FAIL_CLOSED: Trade log has unexpected fill_id(s): {sorted(unexpected)}")
        for fid, f in journal_by_id.items():
            tr = csv_by_id[fid]
            f_side = "BUY" if float(f["fill_qty"]) > 0 else "SELL"
            f_key = _fill_content_key(
                f["symbol"], f_side, f["fill_qty"], f["fill_price"], f["fill_fees"], f.get("fill_tax", 0.0) or 0.0
            )
            t_key = _fill_content_key(
                tr["symbol"],
                tr["side"],
                tr["shares"],
                tr["price"],
                tr.get("fees_paid", tr.get("fees", 0.0)) or 0.0,
                tr.get("tax_paid", 0.0) or 0.0,
            )
            if f_key != t_key:
                raise RuntimeError(f"FAIL_CLOSED: Content mismatch for fill_id={fid}: journal={f_key}, csv={t_key}")
        return

    if len(trades_records) != len(all_fills):
        raise RuntimeError(
            f"FAIL_CLOSED: Trade log row count ({len(trades_records)}) does not match SQLite fills ({len(all_fills)})."
        )
    unmatched = list(trades_records)
    for f in all_fills:
        f_side = "BUY" if float(f["fill_qty"]) > 0 else "SELL"
        f_key = _fill_content_key(
            f["symbol"], f_side, f["fill_qty"], f["fill_price"], f["fill_fees"], f.get("fill_tax", 0.0) or 0.0
        )
        match_idx = None
        for idx, tr in enumerate(unmatched):
            t_key = _fill_content_key(
                tr["symbol"],
                tr["side"],
                tr["shares"],
                tr["price"],
                tr.get("fees_paid", tr.get("fees", 0.0)) or 0.0,
                tr.get("tax_paid", 0.0) or 0.0,
            )
            if t_key == f_key:
                match_idx = idx
                break
        if match_idx is None:
            raise RuntimeError(f"FAIL_CLOSED: SQLite fill {f['fill_id']} {f_key} has no matching trade log row.")
        unmatched.pop(match_idx)


def ensure_journal_integrity_and_replay(
    bot: Any,
    bot_prefix: str,
    logger: Any,
) -> None:
    """
    Recovers missing SQLite fills & cash events from CSV when needed, replays unapplied
    events idempotently, and verifies full accounting (positions, cost basis, cash, tax, carry).
    """
    trades_records, cash_csv_records, csv_total_tax = _load_trade_rows(bot.trades_file)
    all_fills = bot.order_journal.get_all_fills()
    all_cash_events = bot.order_journal.get_all_cash_events()

    if not all_fills and trades_records:
        reconstructed = bot.order_journal.reconstruct_from_trade_records(trades_records, bot_prefix=bot_prefix)
        if reconstructed:
            applied_map = bot.state.setdefault("applied_order_fills", {})
            applied_fills = bot.state.setdefault("applied_fill_ids", [])
            for item in reconstructed:
                applied_map[item["order_id"]] = item["shares"]
                if item["fill_id"] not in applied_fills:
                    applied_fills.append(item["fill_id"])
            logger.warning(f"Reconstructed {len(reconstructed)} historical orders into SQLite journal from {bot.trades_file}.")
            all_fills = bot.order_journal.get_all_fills()

    if not all_cash_events and cash_csv_records:
        recon_cash = bot.order_journal.reconstruct_cash_events_from_trade_records(cash_csv_records, bot_prefix=bot_prefix)
        if recon_cash:
            applied_ev = bot.state.setdefault("applied_cash_event_ids", [])
            for item in recon_cash:
                if item["event_id"] not in applied_ev:
                    applied_ev.append(item["event_id"])
            logger.warning(f"Reconstructed {len(recon_cash)} cash event(s) into SQLite ledger from {bot.trades_file}.")
            all_cash_events = bot.order_journal.get_all_cash_events()

    applied_fills = bot.state.setdefault("applied_fill_ids", [])

    # Content-level legacy recovery for fills
    if (not applied_fills) and all_fills and trades_records and bot.state.get("positions"):
        unmatched_trades = list(trades_records)
        for f in all_fills:
            f_side = "BUY" if float(f["fill_qty"]) > 0 else "SELL"
            f_key = _fill_content_key(
                f["symbol"], f_side, f["fill_qty"], f["fill_price"], f["fill_fees"], f.get("fill_tax", 0.0) or 0.0
            )
            match_idx = None
            for idx, tr in enumerate(unmatched_trades):
                t_key = _fill_content_key(
                    tr["symbol"],
                    tr["side"],
                    tr["shares"],
                    tr["price"],
                    tr.get("fees_paid", tr.get("fees", 0.0)) or 0.0,
                    tr.get("tax_paid", 0.0) or 0.0,
                )
                if t_key == f_key:
                    match_idx = idx
                    break
            if match_idx is not None:
                unmatched_trades.pop(match_idx)
                applied_fills.append(f["fill_id"])
                bot.state.setdefault("applied_order_fills", {})[f["order_id"]] = (
                    bot.state.get("applied_order_fills", {}).get(f["order_id"], 0.0) + abs(float(f["fill_qty"]))
                )

    # Replay any fills missing from applied_fill_ids using their validated original fill timestamp
    replayed = 0
    for f in all_fills:
        if f["fill_id"] not in applied_fills:
            side = "BUY" if float(f["fill_qty"]) > 0 else "SELL"
            fill_dt = parse_fill_timestamp(f.get("created_at"))
            applied = bot._apply_single_fill(
                sym=f["symbol"],
                side=side,
                fill_id=f["fill_id"],
                order_id=f["order_id"],
                qty=abs(float(f["fill_qty"])),
                fill_px=float(f["fill_price"]),
                fill_fees=float(f["fill_fees"]),
                now_dt=fill_dt,
            )
            if applied > 0:
                replayed += 1

    # Replay any unapplied non-trade cash events from SQLite paper_cash_events
    applied_ev = bot.state.setdefault("applied_cash_event_ids", [])
    replayed_cash = 0
    for ev in all_cash_events:
        eid = str(ev["event_id"])
        if eid not in applied_ev:
            amt = float(ev["amount"])
            bot.state["cash"] = round(float(bot.state["cash"]) + amt, 2)
            if ev["event_type"] == "DIVIDEND_CARRY":
                if "total_carry_earned" in bot.state:
                    bot.state["total_carry_earned"] = round(float(bot.state.get("total_carry_earned", 0.0)) + amt, 2)
                if ev.get("event_date"):
                    prev_cd = bot.state.get("last_carry_date")
                    ev_cd = str(ev["event_date"])
                    if prev_cd is None or ev_cd > str(prev_cd):
                        bot.state["last_carry_date"] = ev_cd
            applied_ev.append(eid)
            bot.log_trade(
                symbol=str(ev.get("symbol") or "LIQUIDBEES.NS"),
                side=str(ev["event_type"]),
                shares=0,
                price=0.0,
                total_cost=-amt,
                fees=0.0,
                tax=0.0,
                fill_id=eid,
                trade_timestamp=parse_fill_timestamp(ev.get("event_date") or ev.get("created_at")),
            )
            replayed_cash += 1

    if replayed > 0 or replayed_cash > 0:
        logger.warning(f"Replayed {replayed} fill(s) and {replayed_cash} cash event(s) after crash recovery.")
        bot._save_state()
        trades_records, cash_csv_records, csv_total_tax = _load_trade_rows(bot.trades_file)

    if bot.state.get("positions") or bot.state.get("days_incubated", 0) > 0:
        if not all_fills:
            raise RuntimeError(
                "FAIL_CLOSED: SQLite executed fill history is missing/empty while portfolio state has active positions or history."
            )

    if all_fills or all_cash_events:
        all_fills = bot.order_journal.get_all_fills()
        all_cash_events = bot.order_journal.get_all_cash_events()
        net_by_sym: Dict[str, float] = {}
        avg_cost: Dict[str, float] = {}
        cash_delta = 0.0
        journal_total_tax = 0.0
        for f in all_fills:
            sym = str(f["symbol"])
            q = float(f["fill_qty"])
            px = float(f["fill_price"])
            fees = float(f["fill_fees"])
            ftax = float(f.get("fill_tax", 0.0) or 0.0)
            journal_total_tax += ftax
            prev_sh = net_by_sym.get(sym, 0.0)
            if q > 0:
                new_sh = prev_sh + q
                prev_cost = avg_cost.get(sym, 0.0)
                avg_cost[sym] = ((prev_sh * prev_cost) + (q * px)) / new_sh if new_sh > 0 else px
                net_by_sym[sym] = new_sh
                cash_delta -= (q * px) + fees
            else:
                sell_sh = abs(q)
                net_by_sym[sym] = prev_sh - sell_sh
                if net_by_sym[sym] <= 0:
                    avg_cost[sym] = 0.0
                cash_delta += (sell_sh * px) - fees - ftax

        journal_cash_credits = sum(float(ev["amount"]) for ev in all_cash_events)

        # 1. Reconcile complete symbol universe & cost basis
        all_syms = set(net_by_sym.keys()) | set(bot.state.get("positions", {}).keys())
        for sym in all_syms:
            expected_sh = int(round(net_by_sym.get(sym, 0.0)))
            pos = bot.state.get("positions", {}).get(sym)
            actual_sh = int(pos.get("shares", 0)) if pos else 0
            if expected_sh != actual_sh:
                raise RuntimeError(
                    f"FAIL_CLOSED: SQLite journal fill history for {sym} ({expected_sh}) "
                    f"does not reconcile with portfolio shares ({actual_sh})."
                )
            if expected_sh > 0 and pos is not None:
                if abs(float(pos.get("entry_price", 0.0)) - avg_cost[sym]) > 0.05:
                    raise RuntimeError(
                        f"FAIL_CLOSED: Cost basis mismatch for {sym}: state={pos.get('entry_price')}, "
                        f"journal={avg_cost[sym]:.4f}."
                    )

        # 2. Reconcile cash equation independently using SQLite fill_tax & paper_cash_events
        expected_cash = float(bot.initial_capital) + journal_cash_credits + cash_delta
        if abs(float(bot.state.get("cash", 0.0)) - expected_cash) > 1.0:
            raise RuntimeError(
                f"FAIL_CLOSED: Cash balance mismatch: state={bot.state.get('cash')}, "
                f"expected={expected_cash:.2f}."
            )
        if abs(journal_total_tax - csv_total_tax) > 0.05:
            raise RuntimeError(
                f"FAIL_CLOSED: Tax ledger mismatch: SQLite fill_tax={journal_total_tax:.2f}, csv={csv_total_tax:.2f}."
            )

        # 3. Exact 1-to-1 journal-to-trade and cash-event reconciliation
        _reconcile_journal_and_trades_1to1(all_fills, trades_records)
        _reconcile_cash_events_1to1(all_cash_events, cash_csv_records)


def _reconcile_cash_events_1to1(all_cash_events: List[Dict[str, Any]], cash_csv_records: List[Dict[str, Any]]) -> None:
    """Enforces exact one-to-one reconciliation between SQLite paper_cash_events and CSV cash rows."""
    csv_ids = [
        str(r.get("fill_id", "")).strip()
        for r in cash_csv_records
        if r.get("fill_id") is not None and str(r.get("fill_id", "")).strip() not in ("", "nan", "None")
    ]
    if len(csv_ids) != len(set(csv_ids)):
        raise RuntimeError("FAIL_CLOSED: Duplicate cash event_id detected in trade log.")

    if csv_ids and len(csv_ids) == len(cash_csv_records):
        journal_by_id = {str(ev["event_id"]): ev for ev in all_cash_events}
        csv_by_id = {str(r["fill_id"]).strip(): r for r in cash_csv_records}
        missing = set(journal_by_id.keys()) - set(csv_by_id.keys())
        unexpected = set(csv_by_id.keys()) - set(journal_by_id.keys())
        if missing:
            raise RuntimeError(f"FAIL_CLOSED: Trade log missing cash event_id(s): {sorted(missing)}")
        if unexpected:
            raise RuntimeError(f"FAIL_CLOSED: Trade log has unexpected cash event_id(s): {sorted(unexpected)}")
        for eid, ev in journal_by_id.items():
            tr = csv_by_id[eid]
            j_key = (
                str(ev["event_type"]).upper(),
                str(ev.get("symbol") or ""),
                round(float(ev["amount"]), 2),
                str(ev.get("event_date") or "")[:10],
            )
            c_key = (
                str(tr["side"]).upper(),
                str(tr.get("symbol") or ""),
                round(-float(tr.get("net_cash_impact", 0.0) or 0.0), 2),
                str(tr.get("timestamp") or "")[:10],
            )
            if j_key != c_key:
                raise RuntimeError(f"FAIL_CLOSED: Cash event mismatch for {eid}: journal={j_key}, csv={c_key}")
        return

    if len(cash_csv_records) != len(all_cash_events):
        raise RuntimeError(
            f"FAIL_CLOSED: Cash event CSV row count ({len(cash_csv_records)}) does not match SQLite ({len(all_cash_events)})."
        )
    unmatched = list(cash_csv_records)
    for ev in all_cash_events:
        j_key = (
            str(ev["event_type"]).upper(),
            str(ev.get("symbol") or ""),
            round(float(ev["amount"]), 2),
            str(ev.get("event_date") or "")[:10],
        )
        matches = []
        for idx, tr in enumerate(unmatched):
            c_key = (
                str(tr["side"]).upper(),
                str(tr.get("symbol") or ""),
                round(-float(tr.get("net_cash_impact", 0.0) or 0.0), 2),
                str(tr.get("timestamp") or "")[:10],
            )
            if c_key == j_key:
                matches.append(idx)
        if not matches:
            raise RuntimeError(f"FAIL_CLOSED: SQLite cash event {ev['event_id']} {j_key} has no matching CSV row.")
        if len(matches) > 1:
            ev_ts = str(ev.get("created_at") or "").strip()[:19]
            if len(ev_ts) >= 19:
                exact_matches = [
                    idx for idx in matches
                    if str(unmatched[idx].get("timestamp") or "").strip()[:19] == ev_ts
                ]
                if len(exact_matches) == 1:
                    unmatched.pop(exact_matches[0])
                    continue
            raise RuntimeError(
                f"FAIL_CLOSED: Ambiguous legacy cash-event match ({len(matches)} CSV rows) for {ev['event_id']} {j_key}."
            )
        unmatched.pop(matches[0])
