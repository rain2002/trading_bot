"""Shared recovery, locked idempotent trade logging, and full-accounting reconciliation."""

from contextlib import contextmanager
from datetime import datetime, timezone
import os
import time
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


@contextmanager
def _file_lock(target_path: str, timeout_s: float = 10.0, stale_after_s: float = 60.0):
    """
    Cross-platform exclusive lockfile guard for atomic CSV read-check-write.
    Recovers orphaned stale locks older than `stale_after_s` without disturbing active locks.
    """
    lock_path = f"{target_path}.lock"
    deadline = time.monotonic() + timeout_s
    fd = None
    while True:
        try:
            fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.write(fd, f"{os.getpid()}|{time.time():.3f}".encode("utf-8"))
            break
        except FileExistsError:
            try:
                age_s = time.time() - os.path.getmtime(lock_path)
                if age_s > stale_after_s:
                    os.unlink(lock_path)
                    continue
            except OSError:
                pass
            if time.monotonic() >= deadline:
                raise TimeoutError(f"FAIL_CLOSED: Timed out acquiring trade log lock {lock_path}")
            time.sleep(0.02)
    try:
        yield
    finally:
        if fd is not None:
            os.close(fd)
        try:
            os.unlink(lock_path)
        except OSError:
            pass


def _atomic_write_df(df: pd.DataFrame, path: str) -> None:
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8", newline="") as f:
        df.to_csv(f, index=False)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, path)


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
    Atomically appends a trade row to `trades_file` under a file lock, deduplicating by `fill_id`.
    Returns True if a new row was written, False if skipped as duplicate.
    """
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
        "fill_id": fill_id or "",
    }

    with _file_lock(trades_file):
        if os.path.exists(trades_file) and os.path.getsize(trades_file) > 0:
            existing_df = pd.read_csv(trades_file, dtype={"fill_id": str})
            if "fill_id" not in existing_df.columns:
                existing_df["fill_id"] = ""
            elif fill_id and fill_id in set(existing_df["fill_id"].dropna().astype(str)):
                return False
            new_df = pd.concat([existing_df, pd.DataFrame([record])], ignore_index=True)
        else:
            new_df = pd.DataFrame([record])
        _atomic_write_df(new_df, trades_file)
        return True


def _load_executed_trade_rows(trades_file: str) -> Tuple[List[Dict[str, Any]], float]:
    """Loads BUY/SELL rows from `trades_file` and returns (rows, total_tax_paid)."""
    if not os.path.exists(trades_file) or os.path.getsize(trades_file) == 0:
        return [], 0.0
    df = pd.read_csv(trades_file, dtype={"fill_id": str})
    rows = [
        r
        for r in df.to_dict(orient="records")
        if str(r.get("side", "")).upper() in ("BUY", "SELL") and float(r.get("shares", 0) or 0) > 0
    ]
    total_tax = sum(float(r.get("tax_paid", 0.0) or 0.0) for r in rows)
    return rows, total_tax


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

    # Legacy CSV without fill_id column: enforce exact 1-to-1 content match across all rows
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
    extra_cash_credits: float = 0.0,
) -> None:
    """
    Recovers missing SQLite fills from CSV when needed, matches legacy state by content,
    replays unapplied fills using validated original timestamps, and verifies full accounting.
    """
    trades_records, csv_total_tax = _load_executed_trade_rows(bot.trades_file)
    all_fills = bot.order_journal.get_all_fills()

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

    applied_fills = bot.state.setdefault("applied_fill_ids", [])

    # Content-level legacy recovery: match fills to CSV trade rows by (symbol, side, shares, price, fees)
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
    if replayed > 0:
        logger.warning(f"Replayed {replayed} unapplied SQLite fill(s) after crash recovery.")
        bot._save_state()
        trades_records, csv_total_tax = _load_executed_trade_rows(bot.trades_file)

    # Executed fill history must exist if portfolio state has active positions or incubation history
    if bot.state.get("positions") or bot.state.get("days_incubated", 0) > 0:
        if not all_fills:
            raise RuntimeError(
                "FAIL_CLOSED: SQLite executed fill history is missing/empty while portfolio state has active positions or history."
            )

    if all_fills:
        # Refresh all_fills so any newly recorded fill_tax during replay is included
        all_fills = bot.order_journal.get_all_fills()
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

        # 2. Reconcile cash equation independently using SQLite fill_tax
        expected_cash = float(bot.initial_capital) + float(extra_cash_credits) + cash_delta
        if abs(float(bot.state.get("cash", 0.0)) - expected_cash) > 1.0:
            raise RuntimeError(
                f"FAIL_CLOSED: Cash balance mismatch: state={bot.state.get('cash')}, "
                f"expected={expected_cash:.2f}."
            )
        if abs(journal_total_tax - csv_total_tax) > 0.05:
            raise RuntimeError(
                f"FAIL_CLOSED: Tax ledger mismatch: SQLite fill_tax={journal_total_tax:.2f}, csv={csv_total_tax:.2f}."
            )

        # 3. Exact 1-to-1 journal-to-trade reconciliation
        _reconcile_journal_and_trades_1to1(all_fills, trades_records)
