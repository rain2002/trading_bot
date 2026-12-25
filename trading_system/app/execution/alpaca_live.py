import os
import requests
import uuid
from typing import Any
from trading_system.app.common.interfaces import ExecutionAdapter
from trading_system.app.common.logger import get_logger

logger = get_logger("AlpacaExecutionAdapter")

class AlpacaExecutionAdapter(ExecutionAdapter):
    """
    Routes production orders to the Alpaca live or paper API.
    """
    def __init__(
        self,
        api_key: str,
        api_secret: str,
        base_url: str = "https://paper-api.alpaca.markets",
        paper_only: bool = False,
    ):
        self.api_key = api_key
        self.api_secret = api_secret
        self.base_url = str(base_url).rstrip("/")
        self.paper_only = bool(paper_only)
        if self.paper_only and self.base_url != "https://paper-api.alpaca.markets":
            raise RuntimeError(
                f"Fail-Closed: PAPER_ONLY mode rejects non-paper endpoint {self.base_url!r}."
            )
        self.headers = {
            "APCA-API-KEY-ID": self.api_key,
            "APCA-API-SECRET-KEY": self.api_secret
        }
        
    def submit_order(self, order: Any) -> Any:
        if self.paper_only and self.base_url != "https://paper-api.alpaca.markets":
            raise RuntimeError(
                f"Fail-Closed: PAPER_ONLY mode rejects non-paper endpoint {self.base_url!r}."
            )
        # Mandatory Two-Factor Live Safety Fuse: checked before ANY execution
        is_live_endpoint = "paper-api.alpaca.markets" not in self.base_url
        is_live_env = os.environ.get("ALPACA_LIVE", "0").lower() in ("1", "true", "yes")
        if is_live_endpoint or is_live_env:
            if self.paper_only:
                raise RuntimeError("Fail-Closed: ALPACA_LIVE=1 is prohibited in PAPER_ONLY mode.")
            from trading_system.app.broker.live_safety_fuse import verify_live_safety_fuse
            verify_live_safety_fuse("Alpaca Live Trading Engine")

        symbol = order.get("symbol")
        quantity = order.get("quantity")
        if not symbol or not quantity:
            return {"status": "REJECTED", "reason": "Missing symbol or zero quantity"}
            
        abs_qty = abs(quantity)
        if abs_qty == 0:
            return {"status": "REJECTED", "reason": "Zero quantity"}
            
        # Determine side (support explicit side or infer from sign)
        if "side" in order:
            side = str(order["side"]).lower()
        else:
            side = "buy" if quantity > 0 else "sell"
        
        # Alpaca V2 Order Payload: market orders strictly require time_in_force = "day"
        alpaca_symbol = symbol.replace('-', '.')
        payload = {
            "symbol": alpaca_symbol,
            "qty": str(abs_qty),
            "side": side,
            "type": "market",
            "time_in_force": "day"
        }
        if order.get("client_order_id"):
            payload["client_order_id"] = str(order.get("client_order_id"))
        
        # Dry Run Mode (If keys aren't provided, log the intent)
        if not self.api_key or self.api_key == "mock":
            logger.info(f"[LIVE ROUTING DRY RUN] -> POST {self.base_url}/v2/orders | {side.upper()} {abs_qty} shares of {symbol}")
            return {
                "status": "FILLED",
                "order_id": str(uuid.uuid4()),
                "filled_quantity": abs_qty if side == "buy" else -abs_qty,
                "fill_price": order.get("price_hint", 0.0)
            }
            
        logger.info(f"Routing real live order to Alpaca: {side.upper()} {abs_qty} {symbol}")
        
        try:
            response = requests.post(
                f"{self.base_url}/v2/orders",
                headers=self.headers,
                json=payload,
                timeout=10
            )
        except requests.exceptions.RequestException as e:
            logger.error(f"Alpaca Order Network Error: {e}")
            print(f" -> Alpaca Network Error: {e}")
            return {"status": "NETWORK_ERROR", "error": str(e)}
        
        if response.status_code not in (200, 201):
            body_text = response.text or ""
            if response.status_code == 422 and "client_order_id" in body_text.lower():
                logger.warning(f"Duplicate client_order_id reported by Alpaca: {body_text}")
                return {"status": "DUPLICATE_CLIENT_ORDER_ID", "error": body_text}
            logger.error(f"Alpaca Order Failed ({response.status_code}): {body_text}")
            print(f" -> Alpaca Order Error ({response.status_code}): {body_text}")
            return {"status": "REJECTED", "error": body_text}
            
        data = response.json()
        
        return {
            "status": "SUBMITTED",
            "order_id": data.get("id"),
            "filled_quantity": 0,
            "fill_price": 0.0
        }
