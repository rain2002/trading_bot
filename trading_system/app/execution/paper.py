from typing import Any, Dict, Optional
import uuid
from trading_system.app.common.interfaces import ExecutionAdapter

class PaperExecutionAdapter(ExecutionAdapter):
    def __init__(
        self,
        slippage_bps: float = 5.0,
        fixed_fee: float = 1.0,
        spread_bps: float = 0.0,
        max_fill_ratio: float = 1.0,
    ):
        """
        slippage_bps: slippage in basis points (e.g. 5.0 = 0.05%)
        fixed_fee: flat broker fee per trade
        spread_bps: half-spread cost in basis points applied against order direction
        max_fill_ratio: fraction of requested quantity filled (1.0 = full fill, <1.0 = partial fill)
        """
        self.slippage_bps = slippage_bps
        self.fixed_fee = fixed_fee
        self.spread_bps = spread_bps
        self.max_fill_ratio = max(0.0, min(1.0, float(max_fill_ratio)))
        self._orders: Dict[str, Dict[str, Any]] = {}

    def submit_order(self, order: Any) -> Any:
        """
        Simulate order execution with slippage, spread, fees, invalid-price rejection,
        optional partial fills, and idempotent client_order_id handling.
        """
        client_order_id = order.get("client_order_id") or str(uuid.uuid4())
        if client_order_id in self._orders:
            return dict(self._orders[client_order_id])

        intended_price = order.get("price_hint")
        quantity = order.get("quantity")
        symbol = order.get("symbol")

        if intended_price is None or intended_price <= 0 or not quantity:
            receipt = {
                "order_id": client_order_id,
                "status": "REJECTED",
                "symbol": symbol,
                "filled_quantity": 0.0,
                "fill_price": 0.0,
                "fees": 0.0,
                "reason": "INVALID_PRICE_OR_QUANTITY",
            }
            self._orders[client_order_id] = receipt
            return dict(receipt)

        # Calculate slippage + spread direction (worse price for the trader)
        total_cost_factor = (self.slippage_bps + self.spread_bps) / 10000.0
        if quantity > 0:
            fill_price = intended_price * (1.0 + total_cost_factor)
        else:
            fill_price = intended_price * (1.0 - total_cost_factor)

        filled_qty = quantity * self.max_fill_ratio
        if isinstance(quantity, int) and self.max_fill_ratio == 1.0:
            filled_qty = quantity
        status = "FILLED" if self.max_fill_ratio >= 1.0 else "PARTIAL_FILL"

        receipt = {
            "order_id": client_order_id,
            "status": status,
            "symbol": symbol,
            "filled_quantity": filled_qty,
            "fill_price": round(fill_price, 4),
            "fees": self.fixed_fee,
        }
        self._orders[client_order_id] = receipt
        return dict(receipt)

    def get_order_status(self, order_id: str) -> Optional[Dict[str, Any]]:
        """Returns persisted execution receipt for restart/retry recovery."""
        rec = self._orders.get(order_id)
        return dict(rec) if rec is not None else None

    def cancel_order(self, order_id: str) -> bool:
        """Cancels an unfilled/partial order if present."""
        rec = self._orders.get(order_id)
        if not rec or rec["status"] in ("FILLED", "CANCELLED", "REJECTED"):
            return False
        rec["status"] = "CANCELLED"
        return True
