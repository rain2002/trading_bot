from datetime import datetime
from typing import Dict, List
import math
import pandas as pd
from sqlalchemy.orm import Session
from trading_system.app.common.logger import get_logger
from trading_system.app.models.core import Experiment, Order
import uuid
import json

logger = get_logger("MultiAssetBacktester")


def _normalize_event_date(ts: object, *, label: str):
    if isinstance(ts, (bool, int, float)) or not isinstance(ts, (pd.Timestamp, datetime)):
        raise ValueError(
            f"FAIL_CLOSED: Invalid {label} timestamp type ({type(ts).__name__}): {ts!r}"
        )
    if pd.isna(ts):
        raise ValueError(f"FAIL_CLOSED: Invalid {label} timestamp: {ts!r}")
    return pd.Timestamp(ts).date()


def _validate_symbol_datetime_index(sym: str, df: pd.DataFrame) -> tuple:
    if not isinstance(df.index, pd.DatetimeIndex):
        raise ValueError(
            f"FAIL_CLOSED: {sym} index must be a pandas DatetimeIndex (got {type(df.index).__name__})"
        )
    if df.index.isna().any():
        raise ValueError(f"FAIL_CLOSED: {sym} index contains missing/NaT timestamps")
    if not df.index.is_monotonic_increasing:
        raise ValueError(
            f"FAIL_CLOSED: {sym} index must be sorted in non-decreasing chronological order"
        )
    tz = df.index.tz
    if tz is None:
        return ("naive", None)
    return ("aware", str(tz))


def _extract_event_action_value(
    sym: str,
    col: str,
    rows: pd.DataFrame,
    current_time: object,
) -> float:
    non_zero_values: List[float] = []
    for raw_val in rows[col].tolist():
        if pd.isna(raw_val):
            continue
        try:
            val = float(raw_val)
        except Exception as exc:
            raise ValueError(
                f"FAIL_CLOSED: Invalid {col} value for {sym} on {current_time}: {raw_val!r}"
            ) from exc
        if not math.isfinite(val) or val < 0.0:
            raise ValueError(
                f"FAIL_CLOSED: Invalid {col} value for {sym} on {current_time}: {raw_val!r}"
            )
        if val > 0.0:
            non_zero_values.append(val)

    if not non_zero_values:
        return 0.0
    first = non_zero_values[0]
    if any(not math.isclose(v, first, rel_tol=0.0, abs_tol=1e-12) for v in non_zero_values[1:]):
        raise ValueError(
            f"FAIL_CLOSED: Ambiguous {col} values for {sym} on {current_time}: {non_zero_values!r}"
        )
    return first

class MultiAssetBacktester:
    """
    Advanced backtesting engine handling an entire universe of stocks simultaneously, 
    maintaining strict point-in-time constraints across all assets.
    """
    def __init__(self, data_provider, strategy, portfolio, risk_engine, portfolio_constructor, execution_adapter, db_session: Session = None, execute_next_bar: bool = True):
        self.data_provider = data_provider
        self.strategy = strategy
        self.portfolio = portfolio
        self.risk_engine = risk_engine
        self.portfolio_constructor = portfolio_constructor
        self.execution_adapter = execution_adapter
        self.db = db_session
        self.execute_next_bar = execute_next_bar
        
    def run(self, symbols: List[str], start_date: datetime, end_date: datetime, experiment_id: str = None):
        if not experiment_id:
            experiment_id = f"EXP-{uuid.uuid4().hex[:8]}"
            
        logger.info(f"Starting Multi-Asset Backtest: {experiment_id} for {len(symbols)} symbols")
        
        # 1. Fetch data for all symbols in the universe
        universe_data = {}
        all_dates = set()
        expected_tz_spec = None
        for sym in symbols:
            df = self.data_provider.fetch_historical_data(sym, start_date, end_date)
            if not df.empty:
                tz_spec = _validate_symbol_datetime_index(sym, df)
                if expected_tz_spec is None:
                    expected_tz_spec = tz_spec
                elif tz_spec != expected_tz_spec:
                    raise ValueError(
                        f"FAIL_CLOSED: Inconsistent timezone convention across symbol indexes: "
                        f"expected {expected_tz_spec!r}, got {tz_spec!r} for {sym}"
                    )
                for ts in df.index.tolist():
                    _normalize_event_date(ts, label=f"{sym} index")
                universe_data[sym] = df
                all_dates.update(df.index.tolist())
                
        if not universe_data:
            logger.error("No data fetched for any symbols.")
            return None
            
        # Sort the global market timeline
        timeline = sorted(list(all_dates))
        applied_splits: Dict[tuple, float] = {}
        applied_dividends: Dict[tuple, float] = {}
        
        # 2. Event loop stepping through the global timeline
        for t_idx in range(len(timeline)):
            current_time = timeline[t_idx]
            current_event_date = _normalize_event_date(current_time, label="timeline event")
            
            # Build strictly point-in-time data dictionary for the entire universe
            point_in_time_universe = {}
            for sym, df in universe_data.items():
                pit_df = df[df.index <= current_time]
                if not pit_df.empty:
                    point_in_time_universe[sym] = pit_df.copy()
                    
            # Check for Corporate Actions (Splits/Dividends) whose effective date matches current_time
            today_splits = {}
            today_dividends = {}
            
            for sym, pit_df in point_in_time_universe.items():
                event_rows = pit_df[pit_df.index == current_time]
                if event_rows.empty:
                    continue
                if 'stock splits' in event_rows.columns:
                    today_split = _extract_event_action_value(sym, 'stock splits', event_rows, current_time)
                    if today_split > 0.0:
                        key = (sym, current_event_date)
                        if key in applied_splits:
                            if not math.isclose(applied_splits[key], today_split, rel_tol=0.0, abs_tol=1e-12):
                                raise ValueError(
                                    f"FAIL_CLOSED: Ambiguous stock splits on event date {current_event_date} "
                                    f"for {sym}: {applied_splits[key]!r} vs {today_split!r}"
                                )
                        else:
                            applied_splits[key] = today_split
                            today_splits[sym] = today_split
                if 'dividends' in event_rows.columns:
                    today_div = _extract_event_action_value(sym, 'dividends', event_rows, current_time)
                    if today_div > 0.0:
                        key = (sym, current_event_date)
                        if key in applied_dividends:
                            if not math.isclose(applied_dividends[key], today_div, rel_tol=0.0, abs_tol=1e-12):
                                raise ValueError(
                                    f"FAIL_CLOSED: Ambiguous dividends on event date {current_event_date} "
                                    f"for {sym}: {applied_dividends[key]!r} vs {today_div!r}"
                                )
                        else:
                            applied_dividends[key] = today_div
                            today_dividends[sym] = today_div
                        
            # Apply Splits
            if today_splits:
                from trading_system.app.data.corporate_actions import CorporateActionProcessor
                new_positions = CorporateActionProcessor.apply_splits_to_portfolio(self.portfolio.get_positions(), today_splits)
                for sym, qty in new_positions.items():
                    if sym in self.portfolio.positions:
                        self.portfolio.positions[sym] = float(qty)
                        
            # Apply Cash Dividends
            if today_dividends:
                for sym, div_per_share in today_dividends.items():
                    shares_held = self.portfolio.get_positions().get(sym, 0)
                    if shares_held > 0:
                        cash_payout = shares_held * div_per_share
                        self.portfolio.cash += cash_payout
                        logger.info(f"CORPORATE ACTION: {sym} paid ${div_per_share} dividend. Added ${cash_payout:.2f} to cash.")
            
            # 3. Strategy evaluates the entire universe and generates cross-sectional signals
            signals = self.strategy.generate_signals(point_in_time_universe)
            
            # 4. Portfolio Construction (Signals -> Target Portfolio Weights)
            target_weights = self.portfolio_constructor.generate_target_weights(signals, point_in_time_universe)
            
            # 5. Order Generation (Compare target weights to current portfolio state)
            total_equity = self.portfolio.cash
            current_positions = self.portfolio.get_positions()
            
            # Estimate total dynamic equity including open positions (Mark-to-Market)
            for sym, qty in current_positions.items():
                if sym in point_in_time_universe and not point_in_time_universe[sym].empty:
                    last_price = point_in_time_universe[sym]['close'].iloc[-1]
                    import math
                    if not math.isnan(last_price):
                        total_equity += (qty * last_price)
                    
            # Record equity curve point for performance analysis
            if not hasattr(self, 'equity_curve'):
                self.equity_curve = {}
            self.equity_curve[current_time] = total_equity
            
            # Ensure any currently held position that is missing from target_weights is explicitly targeted to 0
            for open_sym in current_positions.keys():
                if open_sym not in target_weights:
                    target_weights[open_sym] = 0.0
                    
            # Generate required trades to reach the new target weights
            for sym, target_weight in target_weights.items():
                if target_weight == 'HOLD':
                    continue # Explicit NO TRADE command, preserve current position size
                    
                target_value = total_equity * target_weight
                
                if sym not in point_in_time_universe or point_in_time_universe[sym].empty:
                    continue
                current_price = point_in_time_universe[sym]['close'].iloc[-1]
                
                import math
                if math.isnan(current_price) or current_price <= 0:
                    continue
                    
                current_qty = current_positions.get(sym, 0.0)
                current_value = current_qty * current_price
                
                value_to_trade = target_value - current_value
                if math.isnan(value_to_trade):
                    continue
                qty_to_trade = int(value_to_trade / current_price)
                
                if qty_to_trade != 0:
                    exec_price = current_price
                    if self.execute_next_bar:
                        sym_df = universe_data.get(sym)
                        if sym_df is None:
                            continue
                        future_bars = sym_df[sym_df.index > current_time]
                        if future_bars.empty:
                            continue
                        next_row = future_bars.iloc[0]
                        for ohlc_col in ("open", "high", "low", "close"):
                            if ohlc_col in next_row.index:
                                v = float(next_row[ohlc_col])
                                if math.isnan(v) or v <= 0:
                                    exec_price = -1.0
                                    break
                        if exec_price <= 0:
                            continue
                        if "low" in next_row.index and "high" in next_row.index and float(next_row["low"]) > float(next_row["high"]):
                            continue
                        exec_price = float(next_row["open"]) if "open" in next_row.index else float(next_row["close"])
                        if math.isnan(exec_price) or exec_price <= 0:
                            continue

                    # Re-check buying power at actual execution price (open of next bar)
                    if qty_to_trade > 0 and (qty_to_trade * exec_price) > self.portfolio.cash:
                        qty_to_trade = int(self.portfolio.cash / exec_price)
                        if qty_to_trade <= 0:
                            continue

                    side = "BUY" if qty_to_trade > 0 else "SELL"
                    # V2 Idempotency: Deterministic Order Hash
                    import hashlib
                    order_hash_base = f"{experiment_id}_{current_time.date()}_{sym}_{side}_{qty_to_trade}"
                    deterministic_id = f"V2-{hashlib.md5(order_hash_base.encode()).hexdigest()[:12]}"
                    
                    trade_request = {
                        "client_order_id": deterministic_id,
                        "symbol": sym,
                        "quantity": qty_to_trade,
                        "price_hint": exec_price
                    }
                    
                    # 6. Global Risk Check (e.g., Prop Firm Drawdown limits)
                    if self.risk_engine.evaluate_trade(trade_request, current_positions):
                        # 7. Execute with slippage
                        fill = self.execution_adapter.submit_order(trade_request)
                        if fill['status'] in ('FILLED', 'PARTIAL_FILL') and fill.get('filled_quantity', 0) != 0:
                            self.portfolio.update_position(
                                sym,
                                fill['filled_quantity'],
                                fill['fill_price'],
                                fees=fill.get('fees', 0.0),
                            )

                        # Progress partial fills to completion if supported by adapter
                        if fill['status'] == 'PARTIAL_FILL' and hasattr(self.execution_adapter, 'fill_remaining'):
                            prev_cum = float(fill.get('cumulative_filled_quantity', fill.get('filled_quantity', 0.0)))
                            prev_fees = float(fill.get('total_fees', fill.get('fees', 0.0)))
                            fill2 = self.execution_adapter.fill_remaining(fill['order_id'], price_hint=exec_price)
                            if fill2 is not None:
                                delta_qty = float(fill2.get('cumulative_filled_quantity', 0.0)) - prev_cum
                                delta_fees = float(fill2.get('total_fees', 0.0)) - prev_fees
                                if delta_qty != 0:
                                    self.portfolio.update_position(
                                        sym,
                                        delta_qty,
                                        fill2.get('last_fill_price', exec_price),
                                        fees=max(0.0, delta_fees),
                                    )
                                fill = fill2

                        if self.db:
                            db_order = Order(
                                client_order_id=fill['order_id'],
                                symbol=sym,
                                quantity=fill.get('filled_quantity', 0),
                                price=float(fill.get('fill_price', 0.0)),
                                status=fill['status']
                            )
                            self.db.add(db_order)
                            
        # Attempt to capture the exact git commit for reproducibility
        import subprocess
        try:
            git_commit = subprocess.check_output(['git', 'rev-parse', '--short', 'HEAD']).decode('ascii').strip()
        except Exception:
            git_commit = "unknown"

        # Commit experiment metrics to the rigorous V2 Registry
        exp = Experiment(
            experiment_id=experiment_id,
            strategy_id=self.strategy.__class__.__name__,
            strategy_version="1.0",
            dataset_version="multi-asset-batch",
            git_commit=git_commit,
            universe=",".join(symbols),
            training_period="N/A",
            execution_assumptions={"slippage": "dynamic_simulation", "commission": 0.0},
            parameters={"symbols": symbols},
            metrics={"final_equity": total_equity}
        )
        if self.db:
            self.db.add(exp)
            self.db.commit()
        
        logger.info(f"Multi-Asset Backtest {experiment_id} Complete")
        return self.portfolio
