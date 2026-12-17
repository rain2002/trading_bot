from contextlib import contextmanager
from datetime import datetime, timezone
import hashlib
import os
import sqlite3
import tempfile
import uuid
from typing import Any, Dict, List, Optional

from trading_system.app.common.interfaces import ExecutionAdapter


class PaperExecutionAdapter(ExecutionAdapter):
    def __init__(
        self,
        slippage_bps: float = 5.0,
        fixed_fee: float = 1.0,
        spread_bps: float = 0.0,
        max_fill_ratio: float = 1.0,
        journal_path: Optional[str] = None,
        require_durable: bool = False,
    ):
        """
        slippage_bps: slippage in basis points (e.g. 5.0 = 0.05%)
        fixed_fee: flat broker fee per trade
        spread_bps: half-spread cost in basis points applied against order direction
        max_fill_ratio: fraction of requested quantity filled on initial submission (1.0 = full, <1.0 = partial)
        journal_path: SQLite database path for durable transactional order journal
        require_durable: if True, raises ValueError when journal_path is not provided
        """
        if require_durable and not journal_path:
            raise ValueError("journal_path is required when require_durable=True")

        self.slippage_bps = slippage_bps
        self.fixed_fee = fixed_fee
        self.spread_bps = spread_bps
        self.max_fill_ratio = max(0.0, min(1.0, float(max_fill_ratio)))

        self._temp_file = None
        if journal_path:
            parent = os.path.dirname(journal_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            self.journal_path = journal_path
        else:
            # Isolated per-instance SQLite file so unit tests don't collide while preserving SQLite ACID semantics
            tf = tempfile.NamedTemporaryFile(prefix="paper_exec_", suffix=".db", delete=False)
            tf.close()
            self._temp_file = tf.name
            self.journal_path = tf.name

        self._init_db()

    @contextmanager
    def _conn_ctx(self):
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.journal_path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=DELETE;")
        conn.execute("PRAGMA synchronous=FULL;")
        return conn

    def _init_db(self) -> None:
        with self._conn_ctx() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS paper_orders (
                    order_id TEXT PRIMARY KEY,
                    request_fingerprint TEXT NOT NULL,
                    symbol TEXT,
                    requested_quantity REAL NOT NULL,
                    cumulative_filled_quantity REAL NOT NULL,
                    remaining_quantity REAL NOT NULL,
                    avg_fill_price REAL NOT NULL,
                    total_fees REAL NOT NULL,
                    status TEXT NOT NULL,
                    reason TEXT,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                """
            )
            cols = [r["name"] for r in conn.execute("PRAGMA table_info(paper_orders);").fetchall()]
            if "created_at" not in cols:
                conn.execute("ALTER TABLE paper_orders ADD COLUMN created_at TEXT;")
                conn.execute("UPDATE paper_orders SET created_at = datetime('now') WHERE created_at IS NULL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS paper_fills (
                    fill_id TEXT PRIMARY KEY,
                    order_id TEXT NOT NULL,
                    symbol TEXT NOT NULL,
                    fill_qty REAL NOT NULL,
                    fill_price REAL NOT NULL,
                    fill_fees REAL NOT NULL,
                    fill_tax REAL NOT NULL DEFAULT 0.0,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                """
            )
            fill_cols = [r["name"] for r in conn.execute("PRAGMA table_info(paper_fills);").fetchall()]
            if "fill_tax" not in fill_cols:
                conn.execute("ALTER TABLE paper_fills ADD COLUMN fill_tax REAL NOT NULL DEFAULT 0.0;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS paper_cash_events (
                    event_id TEXT PRIMARY KEY,
                    event_type TEXT NOT NULL,
                    symbol TEXT,
                    amount REAL NOT NULL,
                    event_date TEXT NOT NULL,
                    notes TEXT,
                    created_at TEXT NOT NULL DEFAULT (datetime('now'))
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS journal_heartbeat (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    updated_at TEXT NOT NULL
                );
                """
            )
            conn.execute("COMMIT;")

    def touch_heartbeat(self, as_of: Optional[datetime] = None) -> str:
        """Records an authoritative UTC heartbeat timestamp for quiet no-trade sessions."""
        ts = as_of or datetime.now(timezone.utc)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        iso_ts = ts.isoformat()
        with self._conn_ctx() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT INTO journal_heartbeat (id, updated_at) VALUES (1, ?)
                ON CONFLICT(id) DO UPDATE SET updated_at = excluded.updated_at;
                """,
                (iso_ts,),
            )
            conn.execute("COMMIT;")
        return iso_ts

    def _fingerprint(self, order: Any) -> str:
        symbol = order.get("symbol")
        quantity = order.get("quantity")
        side = "BUY" if (quantity or 0) > 0 else "SELL"
        price_hint = order.get("price_hint")
        price_str = f"{float(price_hint):.6f}" if price_hint is not None else "NONE"
        order_type = str(order.get("order_type", "MARKET")).upper()
        tif = str(order.get("time_in_force", "DAY")).upper()
        fee_bps = order.get("fee_bps")
        flat_fee = order.get("flat_fee")
        fee_bps_str = f"{float(fee_bps):.6f}" if fee_bps is not None else "NONE"
        flat_fee_str = f"{float(flat_fee):.6f}" if flat_fee is not None else "NONE"
        raw = f"{symbol}|{side}|{abs(float(quantity or 0.0)):.8f}|{price_str}|{order_type}|{tif}|{fee_bps_str}|{flat_fee_str}"
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()

    @staticmethod
    def _row_to_receipt(row: sqlite3.Row) -> Dict[str, Any]:
        rec = {
            "order_id": row["order_id"],
            "request_fingerprint": row["request_fingerprint"],
            "status": row["status"],
            "symbol": row["symbol"],
            "requested_quantity": row["requested_quantity"],
            "cumulative_filled_quantity": row["cumulative_filled_quantity"],
            "filled_quantity": row["cumulative_filled_quantity"],
            "remaining_quantity": row["remaining_quantity"],
            "avg_fill_price": row["avg_fill_price"],
            "fill_price": row["avg_fill_price"],
            "total_fees": row["total_fees"],
            "fees": row["total_fees"],
            "created_at": row["created_at"] if "created_at" in row.keys() else None,
        }
        if row["reason"]:
            rec["reason"] = row["reason"]
        return rec

    def _calc_exec_price(self, intended_price: float, quantity: float) -> float:
        total_cost_factor = (self.slippage_bps + self.spread_bps) / 10000.0
        if quantity > 0:
            return round(intended_price * (1.0 + total_cost_factor), 4)
        return round(intended_price * (1.0 - total_cost_factor), 4)

    @staticmethod
    def _attach_fill_id(conn: sqlite3.Connection, rec: Dict[str, Any]) -> Dict[str, Any]:
        fill_rows = conn.execute(
            "SELECT * FROM paper_fills WHERE order_id = ? ORDER BY rowid ASC",
            (rec["order_id"],),
        ).fetchall()
        if fill_rows:
            rec["fills"] = [dict(r) for r in fill_rows]
            rec["fill_id"] = fill_rows[-1]["fill_id"]
            rec["last_fill_id"] = fill_rows[-1]["fill_id"]
        return rec

    def submit_order(self, order: Any) -> Dict[str, Any]:
        """
        Simulate order execution with slippage, spread, fees, invalid-price rejection,
        partial-fill lifecycle, fingerprint-validated idempotency, and SQLite ACID durability.
        """
        client_order_id = order.get("client_order_id") or str(uuid.uuid4())
        intended_price = order.get("price_hint")
        quantity = order.get("quantity")
        symbol = order.get("symbol")
        fingerprint = self._fingerprint(order)

        with self._conn_ctx() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                existing = conn.execute(
                    "SELECT * FROM paper_orders WHERE order_id = ?",
                    (client_order_id,),
                ).fetchone()
                if existing is not None:
                    if existing["request_fingerprint"] != fingerprint:
                        conn.execute("COMMIT;")
                        return {
                            "order_id": client_order_id,
                            "status": "REJECTED",
                            "symbol": symbol,
                            "requested_quantity": float(quantity or 0.0),
                            "cumulative_filled_quantity": 0.0,
                            "filled_quantity": 0.0,
                            "remaining_quantity": 0.0,
                            "avg_fill_price": 0.0,
                            "fill_price": 0.0,
                            "total_fees": 0.0,
                            "fees": 0.0,
                            "reason": "IDEMPOTENCY_CONFLICT",
                        }
                    conn.execute("COMMIT;")
                    return self._attach_fill_id(conn, self._row_to_receipt(existing))

                if intended_price is None or intended_price <= 0 or not quantity:
                    conn.execute(
                        """
                        INSERT INTO paper_orders (
                            order_id, request_fingerprint, symbol, requested_quantity,
                            cumulative_filled_quantity, remaining_quantity, avg_fill_price,
                            total_fees, status, reason
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            client_order_id,
                            fingerprint,
                            symbol,
                            float(quantity or 0.0),
                            0.0,
                            0.0,
                            0.0,
                            0.0,
                            "REJECTED",
                            "INVALID_PRICE_OR_QUANTITY",
                        ),
                    )
                    row = conn.execute("SELECT * FROM paper_orders WHERE order_id = ?", (client_order_id,)).fetchone()
                    conn.execute("COMMIT;")
                    return self._row_to_receipt(row)

                fill_price = self._calc_exec_price(float(intended_price), float(quantity))
                filled_qty = float(quantity) * self.max_fill_ratio
                if isinstance(quantity, int) and self.max_fill_ratio == 1.0:
                    filled_qty = float(quantity)
                remaining_qty = float(quantity) - filled_qty
                status = "FILLED" if abs(remaining_qty) <= 1e-9 else "PARTIAL_FILL"
                if status == "FILLED":
                    remaining_qty = 0.0

                fee_bps = float(order.get("fee_bps", 0.0) or 0.0)
                flat_fee = float(order.get("flat_fee", self.fixed_fee) if "flat_fee" in order else self.fixed_fee)
                order_fees = round(abs(filled_qty) * fill_price * (fee_bps / 10000.0) + flat_fee, 4)

                conn.execute(
                    """
                    INSERT INTO paper_orders (
                        order_id, request_fingerprint, symbol, requested_quantity,
                        cumulative_filled_quantity, remaining_quantity, avg_fill_price,
                        total_fees, status, reason
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        client_order_id,
                        fingerprint,
                        symbol,
                        float(quantity),
                        filled_qty,
                        remaining_qty,
                        fill_price,
                        order_fees,
                        status,
                        None,
                    ),
                )
                fill_id = f"{client_order_id}#fill-1"
                conn.execute(
                    """
                    INSERT INTO paper_fills (fill_id, order_id, symbol, fill_qty, fill_price, fill_fees)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (fill_id, client_order_id, str(symbol or ""), filled_qty, fill_price, order_fees),
                )
                row = conn.execute("SELECT * FROM paper_orders WHERE order_id = ?", (client_order_id,)).fetchone()
                rec = self._attach_fill_id(conn, self._row_to_receipt(row))
                conn.execute("COMMIT;")
                return rec
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def fill_remaining(
        self,
        order_id: str,
        fill_qty: Optional[float] = None,
        price_hint: Optional[float] = None,
        fee_bps: float = 0.0,
        flat_fee: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """Advances a PARTIAL_FILL order by filling remaining quantity (or a slice of it)."""
        with self._conn_ctx() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute("SELECT * FROM paper_orders WHERE order_id = ?", (order_id,)).fetchone()
                if row is None or row["status"] != "PARTIAL_FILL":
                    conn.execute("COMMIT;")
                    return self._row_to_receipt(row) if row is not None else None

                rem = float(row["remaining_quantity"])
                slice_qty = rem if fill_qty is None else (
                    min(rem, abs(float(fill_qty))) if rem > 0 else max(rem, -abs(float(fill_qty)))
                )
                ref_price = float(price_hint) if price_hint and price_hint > 0 else float(row["avg_fill_price"])
                exec_price = self._calc_exec_price(ref_price, slice_qty) if price_hint else ref_price

                prev_filled = float(row["cumulative_filled_quantity"])
                new_cum = prev_filled + slice_qty
                new_rem = rem - slice_qty
                total_abs = abs(prev_filled) + abs(slice_qty)
                new_avg = (
                    ((abs(prev_filled) * float(row["avg_fill_price"])) + (abs(slice_qty) * exec_price)) / total_abs
                    if total_abs > 0
                    else exec_price
                )
                eff_flat = float(self.fixed_fee) if flat_fee is None else float(flat_fee)
                slice_fees = round(abs(slice_qty) * exec_price * (float(fee_bps) / 10000.0) + eff_flat, 4)
                new_fees = round(float(row["total_fees"]) + slice_fees, 4)
                new_status = "FILLED" if abs(new_rem) <= 1e-9 else "PARTIAL_FILL"
                if new_status == "FILLED":
                    new_rem = 0.0

                conn.execute(
                    """
                    UPDATE paper_orders
                    SET cumulative_filled_quantity = ?, remaining_quantity = ?,
                        avg_fill_price = ?, total_fees = ?, status = ?
                    WHERE order_id = ?
                    """,
                    (new_cum, new_rem, round(new_avg, 4), new_fees, new_status, order_id),
                )
                fill_count = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM paper_fills WHERE order_id = ?", (order_id,)
                ).fetchone()["cnt"]
                fill_id = f"{order_id}#fill-{int(fill_count) + 1}"
                conn.execute(
                    """
                    INSERT INTO paper_fills (fill_id, order_id, symbol, fill_qty, fill_price, fill_fees)
                    VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (fill_id, order_id, str(row["symbol"] or ""), slice_qty, round(exec_price, 4), slice_fees),
                )
                updated = conn.execute("SELECT * FROM paper_orders WHERE order_id = ?", (order_id,)).fetchone()
                rec = self._attach_fill_id(conn, self._row_to_receipt(updated))
                conn.execute("COMMIT;")
                rec["last_fill_price"] = round(exec_price, 4)
                rec["last_fill_quantity"] = slice_qty
                rec["last_fill_fees"] = slice_fees
                return rec
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def get_open_partial_orders(self) -> List[Dict[str, Any]]:
        """Returns all orders currently in PARTIAL_FILL state for progression."""
        with self._conn_ctx() as conn:
            rows = conn.execute(
                "SELECT * FROM paper_orders WHERE status = 'PARTIAL_FILL' ORDER BY rowid ASC"
            ).fetchall()
            return [self._row_to_receipt(r) for r in rows]

    def has_orders(self) -> bool:
        """Returns True if the SQLite journal contains at least one order record."""
        with self._conn_ctx() as conn:
            cnt = conn.execute("SELECT COUNT(*) AS cnt FROM paper_orders").fetchone()["cnt"]
            return int(cnt) > 0

    def get_order_fills(self, order_id: str) -> List[Dict[str, Any]]:
        """Returns all individual fill events recorded for an order."""
        with self._conn_ctx() as conn:
            rows = conn.execute(
                "SELECT * FROM paper_fills WHERE order_id = ? ORDER BY rowid ASC", (order_id,)
            ).fetchall()
            return [dict(r) for r in rows]

    def record_fill_tax(self, fill_id: str, fill_tax: float) -> None:
        """Persists realized tax for a fill directly inside the authoritative SQLite journal."""
        with self._conn_ctx() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                cur = conn.execute(
                    "UPDATE paper_fills SET fill_tax = ? WHERE fill_id = ?",
                    (round(float(fill_tax), 4), fill_id),
                )
                if cur.rowcount != 1:
                    raise RuntimeError(
                        f"FAIL_CLOSED: record_fill_tax expected 1 updated row for fill_id={fill_id}, got {cur.rowcount}."
                    )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def get_all_fills(self) -> List[Dict[str, Any]]:
        """Returns every recorded fill event across all orders in chronological order."""
        with self._conn_ctx() as conn:
            rows = conn.execute("SELECT * FROM paper_fills ORDER BY rowid ASC").fetchall()
            return [dict(r) for r in rows]

    def record_cash_event(
        self,
        event_id: str,
        event_type: str,
        amount: float,
        event_date: str,
        symbol: str = "",
        notes: str = "",
    ) -> bool:
        """
        Idempotently records a non-trade cash movement (DIVIDEND_CARRY, DEPOSIT, WITHDRAWAL, CORP_ACTION)
        in SQLite. Returns True if inserted, False if event_id already existed.
        """
        with self._conn_ctx() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                existing = conn.execute(
                    "SELECT event_type, symbol, amount, event_date FROM paper_cash_events WHERE event_id = ?",
                    (event_id,),
                ).fetchone()
                if existing is not None:
                    same = (
                        str(existing["event_type"]).upper() == str(event_type).upper()
                        and str(existing["symbol"] or "") == str(symbol or "")
                        and abs(float(existing["amount"]) - round(float(amount), 4)) <= 1e-4
                        and str(existing["event_date"]) == str(event_date)
                    )
                    if not same:
                        raise RuntimeError(
                            f"FAIL_CLOSED: CASH_EVENT_CONFLICT for event_id={event_id}: "
                            f"existing={dict(existing)}, new=({event_type}, {symbol}, {amount}, {event_date})"
                        )
                    conn.execute("COMMIT;")
                    return False

                conn.execute(
                    """
                    INSERT INTO paper_cash_events (
                        event_id, event_type, symbol, amount, event_date, notes
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (event_id, str(event_type).upper(), symbol, round(float(amount), 4), str(event_date), notes),
                )
                conn.execute("COMMIT;")
                return True
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def get_all_cash_events(self) -> List[Dict[str, Any]]:
        """Returns every recorded non-trade cash event in chronological order."""
        with self._conn_ctx() as conn:
            rows = conn.execute("SELECT * FROM paper_cash_events ORDER BY rowid ASC").fetchall()
            return [dict(r) for r in rows]

    def reconstruct_cash_events_from_trade_records(self, records: List[Dict[str, Any]], bot_prefix: str) -> List[Dict[str, Any]]:
        """Backfills historical non-trade cash events (e.g. DIVIDEND_CARRY) from CSV into SQLite."""
        reconstructed: List[Dict[str, Any]] = []
        with self._conn_ctx() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                for idx, rec in enumerate(records):
                    side = str(rec.get("side", "")).upper()
                    if side not in ("DIVIDEND_CARRY", "DEPOSIT", "WITHDRAWAL", "CORP_ACTION_CASH"):
                        continue
                    # In trades.csv, cash inflows are stored as negative net_cash_impact
                    net_impact = float(rec.get("net_cash_impact", 0.0) or 0.0)
                    amount = -net_impact
                    ts_raw = str(rec.get("timestamp", ""))
                    event_date = ts_raw[:10] if len(ts_raw) >= 10 else "HIST"
                    existing_eid = str(rec.get("fill_id", "") or "").strip()
                    event_id = (
                        existing_eid
                        if existing_eid and existing_eid not in ("nan", "None")
                        else f"{bot_prefix}-CASH-{event_date}-{side}-{idx}"
                    )
                    sym = str(rec.get("symbol", "") or "")
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO paper_cash_events (
                            event_id, event_type, symbol, amount, event_date, notes, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (event_id, side, sym, round(amount, 4), event_date, "RECONSTRUCTED_FROM_TRADES", ts_raw or None),
                    )
                    reconstructed.append({"event_id": event_id, "amount": round(amount, 4), "event_type": side})
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return reconstructed

    def reconstruct_from_trade_records(self, records: List[Dict[str, Any]], bot_prefix: str) -> List[Dict[str, Any]]:
        """
        Deterministically backfills missing SQLite order & fill history from historical trade CSV rows.
        Returns list of reconstructed {order_id, fill_id, shares} dicts.
        """
        reconstructed: List[Dict[str, Any]] = []
        with self._conn_ctx() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                for idx, rec in enumerate(records):
                    side = str(rec.get("side", "")).upper()
                    shares = float(rec.get("shares", 0.0) or 0.0)
                    if side not in ("BUY", "SELL") or shares <= 0:
                        continue
                    sym = str(rec.get("symbol", ""))
                    px = float(rec.get("price", 0.0) or 0.0)
                    fees = float(rec.get("fees_paid", rec.get("fees", 0.0)) or 0.0)
                    tax = float(rec.get("tax_paid", 0.0) or 0.0)
                    ts_raw = str(rec.get("timestamp", ""))
                    date_tag = ts_raw[:10].replace("-", "") if len(ts_raw) >= 10 else "HIST"
                    signed_qty = shares if side == "BUY" else -shares
                    existing_fid = str(rec.get("fill_id", "") or "").strip()
                    if existing_fid and existing_fid not in ("nan", "None"):
                        fill_id = existing_fid
                        order_id = existing_fid.split("#fill-")[0]
                    else:
                        order_id = f"{bot_prefix}-RECON-{date_tag}-{sym}-{side}-{int(round(shares))}-{idx}"
                        fill_id = f"{order_id}#fill-1"
                    fp = self._fingerprint({"symbol": sym, "quantity": signed_qty, "price_hint": px})
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO paper_orders (
                            order_id, request_fingerprint, symbol, requested_quantity,
                            cumulative_filled_quantity, remaining_quantity, avg_fill_price,
                            total_fees, status, reason, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (order_id, fp, sym, signed_qty, signed_qty, 0.0, px, fees, "FILLED", "RECONSTRUCTED_FROM_TRADES", ts_raw or None),
                    )
                    conn.execute(
                        """
                        INSERT OR IGNORE INTO paper_fills (
                            fill_id, order_id, symbol, fill_qty, fill_price, fill_fees, fill_tax, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (fill_id, order_id, sym, signed_qty, px, fees, tax, ts_raw or None),
                    )
                    reconstructed.append({"order_id": order_id, "fill_id": fill_id, "shares": shares})
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise
        return reconstructed

    def get_order_status(self, order_id: str) -> Optional[Dict[str, Any]]:
        """Returns persisted execution receipt for restart/retry recovery."""
        with self._conn_ctx() as conn:
            row = conn.execute("SELECT * FROM paper_orders WHERE order_id = ?", (order_id,)).fetchone()
            return self._attach_fill_id(conn, self._row_to_receipt(row)) if row is not None else None

    def cancel_order(self, order_id: str) -> bool:
        """Cancels an unfilled/partial order if present and zeroes remaining quantity."""
        with self._conn_ctx() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                row = conn.execute("SELECT * FROM paper_orders WHERE order_id = ?", (order_id,)).fetchone()
                if row is None or row["status"] in ("FILLED", "CANCELLED", "REJECTED"):
                    conn.execute("COMMIT;")
                    return False
                conn.execute(
                    "UPDATE paper_orders SET status = 'CANCELLED', remaining_quantity = 0.0 WHERE order_id = ?",
                    (order_id,),
                )
                conn.execute("COMMIT;")
                return True
            except Exception:
                conn.execute("ROLLBACK;")
                raise
