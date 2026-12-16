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

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.journal_path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=DELETE;")
        conn.execute("PRAGMA synchronous=FULL;")
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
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
                    reason TEXT
                );
                """
            )
            conn.execute("COMMIT;")

    @staticmethod
    def _fingerprint(order: Any) -> str:
        symbol = order.get("symbol")
        quantity = order.get("quantity")
        side = "BUY" if (quantity or 0) > 0 else "SELL"
        price_hint = order.get("price_hint")
        price_str = f"{float(price_hint):.6f}" if price_hint is not None else "NONE"
        order_type = str(order.get("order_type", "MARKET")).upper()
        tif = str(order.get("time_in_force", "DAY")).upper()
        raw = f"{symbol}|{side}|{abs(float(quantity or 0.0)):.8f}|{price_str}|{order_type}|{tif}"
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
        }
        if row["reason"]:
            rec["reason"] = row["reason"]
        return rec

    def _calc_exec_price(self, intended_price: float, quantity: float) -> float:
        total_cost_factor = (self.slippage_bps + self.spread_bps) / 10000.0
        if quantity > 0:
            return round(intended_price * (1.0 + total_cost_factor), 4)
        return round(intended_price * (1.0 - total_cost_factor), 4)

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

        with self._connect() as conn:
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
                    return self._row_to_receipt(existing)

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
                row = conn.execute("SELECT * FROM paper_orders WHERE order_id = ?", (client_order_id,)).fetchone()
                conn.execute("COMMIT;")
                return self._row_to_receipt(row)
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
        with self._connect() as conn:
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
                updated = conn.execute("SELECT * FROM paper_orders WHERE order_id = ?", (order_id,)).fetchone()
                conn.execute("COMMIT;")
                rec = self._row_to_receipt(updated)
                rec["last_fill_price"] = round(exec_price, 4)
                rec["last_fill_quantity"] = slice_qty
                rec["last_fill_fees"] = slice_fees
                return rec
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def get_open_partial_orders(self) -> List[Dict[str, Any]]:
        """Returns all orders currently in PARTIAL_FILL state for progression."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM paper_orders WHERE status = 'PARTIAL_FILL' ORDER BY rowid ASC"
            ).fetchall()
            return [self._row_to_receipt(r) for r in rows]

    def get_order_status(self, order_id: str) -> Optional[Dict[str, Any]]:
        """Returns persisted execution receipt for restart/retry recovery."""
        with self._connect() as conn:
            row = conn.execute("SELECT * FROM paper_orders WHERE order_id = ?", (order_id,)).fetchone()
            return self._row_to_receipt(row) if row is not None else None

    def cancel_order(self, order_id: str) -> bool:
        """Cancels an unfilled/partial order if present and zeroes remaining quantity."""
        with self._connect() as conn:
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
