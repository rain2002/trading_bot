"""
Specialist Bot 2: Bond and Cash Bot (Phase 3 Safe Carry Management)
===================================================================
Governs Gate B 13-Week Paper Incubation on NSE India with INR 20,000 capital.
Governing Protocol:
  - Base Protocol: PROTOCOL-BOND-AND-CASH-BOT-V1-20261114 (SHA-256: 21ca8098...)

Role and Mandate:
  - Safe parking of idle capital and cash inflows (SIP top-ups).
  - Defensive retreat destination when Central Portfolio Manager throttles or halts equity exposure.
  - Evaluated on a single question: Does it earn more than plain overnight cash without material drawdown?

Champion Strategy (B0 - 100% Overnight Cash Benchmark):
  - 100% LIQUIDBEES.NS (Overnight Cash Yield)
  - Zero duration risk, zero monthly drawdowns, immune to interest rate hikes.
  - Formally elected Champion under PROTOCOL-BOND-AND-CASH-BOT-V1-20261114 because candidates B1 and B2
    failed Gate A hurdles (B1 failed excess return hurdle at +0.36 pts vs +0.50 pts; B2 failed worst month
    hurdle at -3.03% vs -2.00% and bootstrap p5 at -0.31% vs > 0.0%). Per protocol rule, B0 ships by default.

Audited Performance (Gate A Sealed Historical & Holdout Verification):
  - In-Sample (2008-01-01 to 2024-12-31, 4,143 Sessions, Continuous 17-Year History):
      CAGR: 5.64% | Max Drawdown: 0.00% | Worst Month: +0.09% | Trades/Yr: 0.0
  - Out-of-Sample Holdout (2025-01-01 to Present, 463 Sessions on Live NSE ETFs):
      CAGR: 5.74% | Max Drawdown: 0.00% | Worst Month: +0.20% | Trades/Yr: 0.0

Manager Dynamic Linkage:
  - Ingests `max_duration_scale` (1.0 = normal, 0.0 = retreat/throttled).
  - When `max_duration_scale == 0.0`, duration exposure is forced to 0.0% (100% LIQUIDBEES.NS).
"""

import os
import sys
import json
import logging
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List, Optional, Tuple
import pandas as pd
import yfinance as yf

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from trading_system.app.common.interfaces import StrategyInterface

logger = logging.getLogger("BondCashBot")

DEFAULT_UNIVERSE = ["LIQUIDBEES.NS", "LTGILTBEES.NS"]
DEFAULT_CAPITAL = 20000.0  # INR 20,000 (Mandatory Phase 3 starting paper capital)
INCUBATION_TARGET_WEEKS = 13
INCUBATION_TARGET_DAYS = INCUBATION_TARGET_WEEKS * 7
DRIFT_BAND_THRESHOLD = 0.05  # 5 percentage points absolute drift triggers rebalance
MAX_PRICE_STALENESS_DAYS = 5  # Max calendar days since last trade bar before stale-abort

# Transaction friction parameters (Dhan delivery schedule for debt ETFs)
FLAT_DP_FEE = 14.75          # Flat Rs 14.75 per sale scrip
STAMP_DUTY_BUY_BPS = 1.5      # 0.015% on buys
EXCHANGE_FEES_BPS = 0.345     # Exchange turnover + SEBI + GST
SLIPPAGE_BPS = 5.0            # 5 bps conservative execution slippage
DEBT_STCG_TAX_RATE = 0.15     # Standard statutory short-term debt capital gains rate

# Cash Yield Parameters (Per PROTOCOL-BOND-AND-CASH-BOT-V1-20261114)
ANNUAL_REPO_RATE = 0.06       # 6.0% sovereign repo cash yield per protocol
LIQUIDBEES_TER = 0.0016       # 0.16% annual TER drag on cash ETF
# Daily net compounding rate across 252 trading sessions per year: (1 + 0.06 - 0.0016)^(1/252) - 1
DAILY_CARRY_RATE = (1.0 + ANNUAL_REPO_RATE - LIQUIDBEES_TER) ** (1.0 / 252.0) - 1.0


class BondCashB0Strategy(StrategyInterface):
    """
    B0 Strategy (Benchmark & Default):
    Always allocates 100% to overnight cash (LIQUIDBEES.NS).
    Zero duration risk.
    """
    def __init__(self):
        self.strategy_id = "B0"
        self.current_risk_status: Dict[str, Any] = {
            "strategy_id": "B0",
            "regime": "100_PCT_OVERNIGHT_CASH",
            "weights": {"LIQUIDBEES.NS": 1.0, "LTGILTBEES.NS": 0.0},
            "gilt_trend": "DISABLED"
        }

    def evaluate_allocations(
        self,
        current_date: pd.Timestamp,
        market_data: Dict[str, pd.DataFrame],
        portfolio_state: Dict[str, Any]
    ) -> Dict[str, float]:
        return {"LIQUIDBEES.NS": 1.0, "LTGILTBEES.NS": 0.0}

    def get_risk_status(self) -> Dict[str, Any]:
        return self.current_risk_status


class BondCashB1Strategy(StrategyInterface):
    """
    B1 Strategy (Static Fixed-Weight Sleeve):
    Static 70% LIQUIDBEES.NS, 30% LTGILTBEES.NS.
    Subject to Manager's max_duration_scale override.
    """
    def __init__(self):
        self.strategy_id = "B1"
        self.current_risk_status: Dict[str, Any] = {
            "strategy_id": "B1",
            "regime": "STATIC_70_30_SPLIT",
            "base_target_gilt": 0.30,
            "drift_band_threshold": DRIFT_BAND_THRESHOLD
        }

    def evaluate_allocations(
        self,
        current_date: pd.Timestamp,
        market_data: Dict[str, pd.DataFrame],
        portfolio_state: Dict[str, Any]
    ) -> Dict[str, float]:
        # Duration scale override from Central Portfolio Manager
        max_duration_scale = float(portfolio_state.get("max_duration_scale", 1.0))
        target_gilt = round(0.30 * max(0.0, min(1.0, max_duration_scale)), 4)
        target_cash = round(1.0 - target_gilt, 4)

        self.current_risk_status["max_duration_scale"] = max_duration_scale
        self.current_risk_status["target_weights"] = {
            "LIQUIDBEES.NS": target_cash,
            "LTGILTBEES.NS": target_gilt
        }
        return {"LIQUIDBEES.NS": target_cash, "LTGILTBEES.NS": target_gilt}

    def get_risk_status(self) -> Dict[str, Any]:
        return self.current_risk_status


class BondCashB2Strategy(StrategyInterface):
    """
    B2 Strategy (Trend-Gated Gilt Sleeve - Champion):
    70% LIQUIDBEES.NS + up to 30% LTGILTBEES.NS held only while LTGILTBEES.NS
    closes above its 200-day SMA, checked at month-end.
    If below 200-SMA, duration sleeve is de-allocated to 0% and 100% is parked in LIQUIDBEES.NS.
    Subject to Manager's max_duration_scale override.
    """
    def __init__(self, sma_lookback: int = 200):
        self.strategy_id = "B2"
        self.sma_lookback = sma_lookback
        self.current_risk_status: Dict[str, Any] = {
            "strategy_id": "B2",
            "regime": "TREND_GATED_GILT_SLEEVE",
            "sma_lookback": sma_lookback,
            "drift_band_threshold": DRIFT_BAND_THRESHOLD,
            "gilt_trend_bullish": False,
            "gilt_sma200": None,
            "gilt_last_close": None
        }

    def evaluate_allocations(
        self,
        current_date: pd.Timestamp,
        market_data: Dict[str, pd.DataFrame],
        portfolio_state: Dict[str, Any]
    ) -> Dict[str, float]:
        max_duration_scale = float(portfolio_state.get("max_duration_scale", 1.0))
        
        # If manager forces retreat (max_duration_scale == 0.0), immediately park 100% in cash
        if max_duration_scale <= 0.0:
            self.current_risk_status["max_duration_scale"] = 0.0
            self.current_risk_status["gilt_trend_bullish"] = False
            return {"LIQUIDBEES.NS": 1.0, "LTGILTBEES.NS": 0.0}

        # Check 200-day SMA from market_data
        gilt_df = market_data.get("LTGILTBEES.NS")
        if gilt_df is None or gilt_df.empty:
            # Check GILT10Y or GILT proxy if LTGILTBEES not directly provided
            gilt_df = market_data.get("GILT10Y", market_data.get("GILT"))

        is_bullish = False
        sma_val = None
        last_close = None

        if gilt_df is not None and len(gilt_df) >= self.sma_lookback:
            close_col = "Close" if "Close" in gilt_df.columns else "close"
            closes = gilt_df[close_col].dropna()
            if len(closes) >= self.sma_lookback:
                sma_val = float(closes.rolling(window=self.sma_lookback).mean().iloc[-1])
                last_close = float(closes.iloc[-1])
                is_bullish = (last_close >= sma_val)
        elif gilt_df is not None and not gilt_df.empty:
            # If fewer bars than lookback, fall back to safe cash
            is_bullish = False

        self.current_risk_status["gilt_trend_bullish"] = is_bullish
        self.current_risk_status["gilt_sma200"] = round(sma_val, 4) if sma_val else None
        self.current_risk_status["gilt_last_close"] = round(last_close, 4) if last_close else None
        self.current_risk_status["max_duration_scale"] = max_duration_scale

        if is_bullish:
            target_gilt = round(0.30 * max(0.0, min(1.0, max_duration_scale)), 4)
            target_cash = round(1.0 - target_gilt, 4)
        else:
            target_gilt = 0.0
            target_cash = 1.0

        return {"LIQUIDBEES.NS": target_cash, "LTGILTBEES.NS": target_gilt}

    def get_risk_status(self) -> Dict[str, Any]:
        return self.current_risk_status


class BondCashPaperRunner:
    """
    Production Paper Trading Runner for Bot 2 (Gate B Paper Incubation).
    Maintains isolated state, trade logs, and NAV equity curve.
    Enforces yearly calendar rebalancing, 5% drift-band rebalancing,
    manager max_duration_scale retreat overrides, stale price guards,
    and fail-closed safety.
    """
    def __init__(
        self,
        strategy: Optional[StrategyInterface] = None,
        initial_capital: float = DEFAULT_CAPITAL,
        state_file: Optional[str] = None,
        trades_file: Optional[str] = None,
        equity_log_file: Optional[str] = None,
        order_journal_file: Optional[str] = None,
    ):
        from trading_system.app.execution.paper import PaperExecutionAdapter
        data_dir = os.path.join(PROJECT_ROOT, "trading_system", "data")
        self.state_file = state_file or os.path.join(data_dir, "bond_cash_state.json")
        self.trades_file = trades_file or os.path.join(data_dir, "bond_cash_trades.csv")
        self.equity_log_file = equity_log_file or os.path.join(data_dir, "bond_cash_equity_log.csv")
        self.order_journal_file = order_journal_file or os.path.join(os.path.dirname(self.state_file), "bond_cash_orders.db")
        self.order_journal = PaperExecutionAdapter(
            slippage_bps=0.0,
            fixed_fee=0.0,
            journal_path=self.order_journal_file,
            require_durable=True,
        )
        self.initial_capital = float(initial_capital)
        self.strategy = strategy or BondCashB0Strategy()
        self.state = self._load_state()
        self._ensure_journal_integrity()

    def _ensure_journal_integrity(self) -> None:
        """Recovers missing SQLite journal, replays unapplied fills after crashes, and verifies completeness."""
        trades_records: List[Dict[str, Any]] = []
        if os.path.exists(self.trades_file) and os.path.getsize(self.trades_file) > 0:
            df = pd.read_csv(self.trades_file)
            trades_records = [
                r for r in df.to_dict(orient="records")
                if str(r.get("side", "")).upper() in ("BUY", "SELL") and float(r.get("shares", 0) or 0) > 0
            ]

        all_fills = self.order_journal.get_all_fills()
        if not all_fills and trades_records:
            reconstructed = self.order_journal.reconstruct_from_trade_records(trades_records, bot_prefix="BOND")
            if reconstructed:
                applied_map = self.state.setdefault("applied_order_fills", {})
                applied_fills = self.state.setdefault("applied_fill_ids", [])
                for item in reconstructed:
                    applied_map[item["order_id"]] = item["shares"]
                    if item["fill_id"] not in applied_fills:
                        applied_fills.append(item["fill_id"])
                logger.warning(f"Reconstructed {len(reconstructed)} historical orders into SQLite journal from {self.trades_file}.")
                all_fills = self.order_journal.get_all_fills()

        applied_fills = self.state.setdefault("applied_fill_ids", [])
        replayed = 0
        if all_fills:
            has_legacy_untracked_state = (not applied_fills) and bool(self.state.get("positions")) and len(trades_records) > 0 and len(all_fills) == len(trades_records)
            if has_legacy_untracked_state:
                for f in all_fills:
                    applied_fills.append(f["fill_id"])
                    self.state.setdefault("applied_order_fills", {})[f["order_id"]] = abs(float(f["fill_qty"]))
            else:
                for f in all_fills:
                    if f["fill_id"] not in applied_fills:
                        side = "BUY" if float(f["fill_qty"]) > 0 else "SELL"
                        now_dt = datetime.now(timezone.utc)
                        applied = self._apply_single_fill(
                            sym=f["symbol"],
                            side=side,
                            fill_id=f["fill_id"],
                            order_id=f["order_id"],
                            qty=abs(float(f["fill_qty"])),
                            fill_px=float(f["fill_price"]),
                            fill_fees=float(f["fill_fees"]),
                            now_dt=now_dt,
                        )
                        if applied > 0:
                            replayed += 1
                if replayed > 0:
                    logger.warning(f"Replayed {replayed} unapplied SQLite fill(s) after crash recovery.")
                    self._save_state()

        if self.state.get("positions"):
            if not all_fills and not self.order_journal.has_orders():
                raise RuntimeError(
                    "FAIL_CLOSED: SQLite order journal is missing/empty while Bond/Cash portfolio state has active positions."
                )
            if all_fills:
                net_by_sym: Dict[str, float] = {}
                for f in all_fills:
                    net_by_sym[f["symbol"]] = net_by_sym.get(f["symbol"], 0.0) + float(f["fill_qty"])
                for sym, pos in self.state["positions"].items():
                    held = int(pos.get("shares", 0))
                    if held > 0 and int(round(net_by_sym.get(sym, 0.0))) != held:
                        raise RuntimeError(
                            f"FAIL_CLOSED: SQLite journal fill history for {sym} ({net_by_sym.get(sym, 0.0)}) "
                            f"does not reconcile with portfolio shares ({held})."
                        )

    def _load_state(self) -> Dict[str, Any]:
        if os.path.exists(self.state_file):
            with open(self.state_file, "r") as f:
                return json.load(f)

        now_iso = datetime.now(timezone.utc).isoformat()
        strategy_id = getattr(self.strategy, "strategy_id", "B0")
        return {
            "bot_name": "BOND_AND_CASH_BOT",
            "phase": "PHASE_3",
            "gate": "GATE_B_PAPER",
            "strategy_id": strategy_id,
            "incubation_start_date": now_iso,
            "incubation_target_weeks": INCUBATION_TARGET_WEEKS,
            "days_incubated": 0,
            "initial_capital": self.initial_capital,
            "cash": self.initial_capital,
            "positions": {},  # sym -> {shares: int, avg_price: float, last_price: float, entry_date: str, entry_price: float}
            "nav": self.initial_capital,
            "hwm": self.initial_capital,
            "current_drawdown_pct": 0.0,
            "max_drawdown_pct": 0.0,
            "max_duration_scale": 1.0,
            "total_carry_earned": 0.0,
            "last_carry_date": None,
            "last_run_timestamp": None,
            "last_rebalance_date": None,
            "status": "HEALTHY_ACTIVE"
        }

    def _save_state(self):
        self.state["last_run_timestamp"] = datetime.now(timezone.utc).isoformat()
        os.makedirs(os.path.dirname(self.state_file), exist_ok=True)
        tmp_path = f"{self.state_file}.tmp"
        with open(tmp_path, "w") as f:
            json.dump(self.state, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, self.state_file)

    def log_trade(
        self,
        symbol: str,
        side: str,
        shares: int,
        price: float,
        total_cost: float,
        fees: float,
        tax: float = 0.0
    ):
        os.makedirs(os.path.dirname(self.trades_file), exist_ok=True)
        record = {
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
            "bot": "BOND_AND_CASH",
            "symbol": symbol,
            "side": side,
            "shares": shares,
            "price": round(price, 4),
            "trade_value": round(shares * price, 2),
            "fees_paid": round(fees, 2),
            "tax_paid": round(tax, 2),
            "net_cash_impact": round(total_cost, 2)
        }
        df = pd.DataFrame([record])
        header = not os.path.exists(self.trades_file) or os.path.getsize(self.trades_file) == 0
        df.to_csv(self.trades_file, mode="a", index=False, header=header)

    def log_equity(self, quotes: Dict[str, float]):
        os.makedirs(os.path.dirname(self.equity_log_file), exist_ok=True)
        pos_val = sum(pos["shares"] * quotes.get(sym, pos["last_price"]) for sym, pos in self.state["positions"].items())
        nav = self.state["cash"] + pos_val
        hwm = max(self.state["hwm"], nav)
        dd = (nav - hwm) / hwm * 100.0

        try:
            start_dt = datetime.fromisoformat(self.state["incubation_start_date"])
            days = (datetime.now(timezone.utc) - start_dt).days
        except Exception:
            days = 0

        self.state["nav"] = round(nav, 2)
        self.state["hwm"] = round(hwm, 2)
        self.state["current_drawdown_pct"] = round(dd, 2)
        self.state["max_drawdown_pct"] = round(min(self.state.get("max_drawdown_pct", 0.0), dd), 2)
        self.state["days_incubated"] = days

        canonical_fields = [
            "timestamp", "session_date", "nav", "cash", "holdings_val", "total_carry_earned",
            "hwm", "current_drawdown_pct", "max_drawdown_pct", "max_duration_scale",
            "days_incubated", "weeks_incubated", "incubation_complete"
        ]
        session_date = self.state.get("last_bar_date") or datetime.now(timezone.utc).strftime("%Y-%m-%d")

        record = {
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
            "session_date": str(session_date),
            "nav": round(nav, 2),
            "cash": round(self.state["cash"], 2),
            "holdings_val": round(pos_val, 2),
            "total_carry_earned": round(self.state.get("total_carry_earned", 0.0), 2),
            "hwm": round(hwm, 2),
            "current_drawdown_pct": round(dd, 2),
            "max_drawdown_pct": self.state["max_drawdown_pct"],
            "max_duration_scale": self.state.get("max_duration_scale", 1.0),
            "days_incubated": days,
            "weeks_incubated": round(days / 7.0, 1),
            "incubation_complete": days >= INCUBATION_TARGET_DAYS
        }

        if os.path.exists(self.equity_log_file) and os.path.getsize(self.equity_log_file) > 0:
            try:
                existing_df = pd.read_csv(self.equity_log_file, dtype=str)
                if "total_carry_earned" not in existing_df.columns:
                    existing_df["total_carry_earned"] = "0.0"
                if "session_date" not in existing_df.columns:
                    if "timestamp" in existing_df.columns:
                        existing_df["session_date"] = existing_df["timestamp"].str[:10]
                    else:
                        existing_df["session_date"] = str(session_date)

                mask = existing_df["session_date"].astype(str) == str(session_date)
                if mask.any():
                    existing_df = existing_df[~mask]

                new_row = pd.DataFrame([record])
                new_df = pd.concat([existing_df, new_row], ignore_index=True)
                for col in canonical_fields:
                    if col not in new_df.columns:
                        new_df[col] = ""
                new_df = new_df[canonical_fields]
                new_df.to_csv(self.equity_log_file, index=False)
                return
            except Exception as e:
                logger.warning(f"Error checking bond equity log for deduplication: {e}")

        df = pd.DataFrame([record])
        for col in canonical_fields:
            if col not in df.columns:
                df[col] = ""
        df = df[canonical_fields]
        header = not os.path.exists(self.equity_log_file) or os.path.getsize(self.equity_log_file) == 0
        df.to_csv(self.equity_log_file, mode="a", index=False, header=header)

    def fetch_market_data(self, lookback_days: int = 300) -> Tuple[Dict[str, pd.DataFrame], Dict[str, float], List[str]]:
        """
        Fetches price history and latest quotes for DEFAULT_UNIVERSE.
        Returns: (market_data_dict, quotes_dict, stale_or_missing_symbols)
        """
        quotes: Dict[str, float] = {}
        market_data: Dict[str, pd.DataFrame] = {}
        stale_or_missing: List[str] = []
        now_dt = datetime.now(timezone.utc)
        latest_bar_date: Optional[str] = None

        for sym in DEFAULT_UNIVERSE:
            try:
                t = yf.Ticker(sym)
                hist = t.history(period="1y")
                valid_hist = hist.dropna(subset=["Close"]) if not hist.empty else pd.DataFrame()

                if valid_hist.empty:
                    stale_or_missing.append(f"{sym} (EMPTY_HISTORY)")
                    continue

                market_data[sym] = valid_hist

                # 1. Anchor staleness strictly to the last valid historical bar's date (Reviewer Gap 2)
                last_bar = valid_hist.iloc[-1]
                bar_dt = valid_hist.index[-1].to_pydatetime()
                if bar_dt.tzinfo is None:
                    bar_dt = bar_dt.replace(tzinfo=timezone.utc)

                bar_date_str = bar_dt.strftime("%Y-%m-%d")
                if latest_bar_date is None or bar_date_str > latest_bar_date:
                    latest_bar_date = bar_date_str

                # Guard against intraday runs before NSE EOD settles (15:45 IST)
                ist_offset = timedelta(hours=5, minutes=30)
                now_ist = now_dt + ist_offset
                bar_ist = bar_dt + ist_offset
                if bar_ist.date() == now_ist.date() and (now_ist.hour < 15 or (now_ist.hour == 15 and now_ist.minute < 45)):
                    logger.error(f"Intraday bar rejected for {sym}: {bar_ist.date()} fetched at {now_ist.strftime('%H:%M')} IST (< 15:45 IST).")
                    stale_or_missing.append(f"{sym} (INTRADAY_BEFORE_1545_IST)")
                    continue

                days_old = (now_dt - bar_dt).days
                if days_old > MAX_PRICE_STALENESS_DAYS:
                    logger.error(f"Stale quote detected for {sym}: Bar date {bar_dt.date()} is {days_old} days old!")
                    stale_or_missing.append(f"{sym} (STALE: {days_old}d old)")
                    continue

                # 2. Use fast_info only as a cross-check for execution price, falling back to bar Close
                last_price = float(last_bar["Close"])
                try:
                    fi_p = getattr(t.fast_info, "last_price", None)
                    if fi_p is not None and not pd.isna(fi_p):
                        fi_val = float(fi_p)
                        if fi_val > 0 and (last_price <= 0 or abs(fi_val - last_price) / last_price <= 0.20):
                            last_price = fi_val
                except Exception:
                    pass

                if last_price <= 0 or pd.isna(last_price):
                    stale_or_missing.append(f"{sym} (INVALID_PRICE: {last_price})")
                else:
                    quotes[sym] = last_price
            except Exception as e:
                logger.error(f"Failed to fetch market data for {sym}: {e}")
                stale_or_missing.append(f"{sym} (ERROR: {str(e)[:30]})")

        if latest_bar_date:
            self.state["last_bar_date"] = latest_bar_date

        return market_data, quotes, stale_or_missing

    def evaluate_rebalance_trigger(
        self,
        current_weights: Dict[str, float],
        target_weights: Dict[str, float],
        current_date: datetime,
        duration_scale_changed: bool = False
    ) -> Tuple[bool, str]:
        """
        Evaluates whether a portfolio rebalance is triggered:
        1. Opening allocation (zero positions held)
        2. Duration scale changed by manager
        3. Yearly calendar rebalance (December of a new year)
        4. Drift band trigger: any asset weight drifts > 5 percentage points from target
        """
        if not self.state["positions"]:
            return True, "INITIAL_OPENING_ALLOCATION"

        if duration_scale_changed:
            return True, "MANAGER_DURATION_SCALE_CHANGED"

        # Check drift band
        for sym, target_w in target_weights.items():
            curr_w = current_weights.get(sym, 0.0)
            drift = abs(curr_w - target_w)
            if drift > DRIFT_BAND_THRESHOLD:
                return True, f"DRIFT_BAND_TRIGGER: {sym} drifted by {drift*100:.1f}% (> {DRIFT_BAND_THRESHOLD*100:.0f}%)"

        # Check calendar year-end rebalance
        last_rebal = self.state.get("last_rebalance_date")
        if last_rebal is not None:
            last_rebal_year = datetime.fromisoformat(last_rebal).year
            if current_date.year > last_rebal_year and current_date.month == 12:
                return True, f"CALENDAR_YEARLY_REBALANCE: Year {current_date.year}"

        return False, "TARGET_WEIGHTS_ALIGNED_WITHIN_BAND"

    def run_daily_cycle(
        self,
        quotes: Optional[Dict[str, float]] = None,
        market_data: Optional[Dict[str, pd.DataFrame]] = None,
        max_duration_scale: Optional[float] = None,
        as_of: Optional[datetime] = None
    ) -> Dict[str, Any]:
        """
        Executes daily evaluation, drift monitoring, rebalancing, and state persistence.
        Fails closed on any missing or stale quote.
        """
        # Ingest manager duration scale
        scale_changed = False
        if max_duration_scale is not None:
            old_scale = float(self.state.get("max_duration_scale", 1.0))
            if abs(old_scale - float(max_duration_scale)) > 1e-4:
                scale_changed = True
                self.state["max_duration_scale"] = float(max_duration_scale)
                logger.info(f"Manager max_duration_scale updated: {old_scale:.2f} -> {max_duration_scale:.2f}")

        current_scale = float(self.state.get("max_duration_scale", 1.0))
        portfolio_state = dict(self.state)
        portfolio_state["max_duration_scale"] = current_scale

        stale_symbols: List[str] = []
        if quotes is None or market_data is None:
            fetched_md, fetched_quotes, stale_symbols = self.fetch_market_data()
            if market_data is None:
                market_data = fetched_md
            if quotes is None:
                quotes = fetched_quotes

        if market_data and not self.state.get("last_bar_date"):
            for df_m in market_data.values():
                if isinstance(df_m, pd.DataFrame) and not df_m.empty:
                    last_idx = df_m.index[-1]
                    if hasattr(last_idx, "strftime"):
                        b_str = last_idx.strftime("%Y-%m-%d")
                        if not self.state.get("last_bar_date") or b_str > self.state["last_bar_date"]:
                            self.state["last_bar_date"] = b_str

        target_weights = self.strategy.evaluate_allocations(
            current_date=pd.Timestamp.now(timezone.utc),
            market_data=market_data,
            portfolio_state=portfolio_state
        )
        symbols = list(target_weights.keys())

        # Fail-closed guard: all assets in universe must have valid, fresh quotes
        missing = [sym for sym in symbols if sym not in quotes or quotes[sym] <= 0]
        if missing or stale_symbols:
            logger.error(f"Fail-closed: Missing/stale quotes detected: {missing + stale_symbols}. Aborting cycle without trading.")
            return {
                "status": "FAIL_CLOSED",
                "missing_quotes": missing,
                "stale_quotes": stale_symbols,
                "nav": self.state["nav"]
            }

        now_dt = as_of or datetime.now(timezone.utc)
        today_str = now_dt.strftime("%Y-%m-%d")
        if as_of:
            self.state["last_bar_date"] = today_str
        session_date = self.state.get("last_bar_date") or today_str

        # Accrue daily cash carry on overnight holdings (LIQUIDBEES.NS + uninvested cash)
        # LIQUIDBEES pays yield as daily distributions, keeping price flat at ~INR 1000.
        # Accrues daily cash yield at the protocol repo rate (6.0% repo minus 0.16% TER compounded daily).
        daily_carry_credited = 0.0
        last_carry_date = self.state.get("last_carry_date")
        last_run_ts = self.state.get("last_run_timestamp")

        if last_run_ts is None:
            self.state["last_carry_date"] = session_date
        elif last_carry_date != session_date:
            liquidbees_pos = self.state["positions"].get("LIQUIDBEES.NS", {})
            liquidbees_shares = liquidbees_pos.get("shares", 0)
            liquidbees_px = quotes.get("LIQUIDBEES.NS", liquidbees_pos.get("last_price", 1000.0))

            qualifying_capital = self.state["cash"] + (liquidbees_shares * liquidbees_px)
            if qualifying_capital > 0:
                daily_carry_credited = round(qualifying_capital * DAILY_CARRY_RATE, 2)
                self.state["cash"] = round(self.state["cash"] + daily_carry_credited, 2)
                self.state["total_carry_earned"] = round(self.state.get("total_carry_earned", 0.0) + daily_carry_credited, 2)
                self.state["last_carry_date"] = session_date
                logger.info(f"Credited daily overnight carry: INR {daily_carry_credited:.2f} (Cumulative: INR {self.state['total_carry_earned']:.2f})")

                self.log_trade(
                    symbol="LIQUIDBEES.NS",
                    side="DIVIDEND_CARRY",
                    shares=0,
                    price=round(liquidbees_px, 2),
                    total_cost=-daily_carry_credited,
                    fees=0.0,
                    tax=0.0
                )
        elif last_run_ts is None and last_carry_date is None:
            # First initialization run: anchor carry date without back-crediting
            self.state["last_carry_date"] = today_str

        # Update position prices and calculate holdings value
        for sym in self.state["positions"]:
            if sym in quotes:
                self.state["positions"][sym]["last_price"] = quotes[sym]

        now_dt = datetime.now(timezone.utc)
        self.process_open_partial_orders(quotes, now_dt, current_scale=current_scale)

        holdings_value = sum(
            pos["shares"] * quotes[sym]
            for sym, pos in self.state["positions"].items()
            if sym in quotes
        )
        total_nav = self.state["cash"] + holdings_value

        # Calculate current weights
        current_weights = {
            sym: (self.state["positions"][sym]["shares"] * quotes[sym]) / total_nav
            if sym in self.state["positions"] and total_nav > 0 else 0.0
            for sym in symbols
        }

        should_rebal, rebal_reason = self.evaluate_rebalance_trigger(
            current_weights, target_weights, now_dt, duration_scale_changed=scale_changed
        )

        trades_executed = []
        if should_rebal:
            logger.info(f"Rebalance triggered: {rebal_reason}")

            # 1. Sells first to free cash
            for sym, target_w in target_weights.items():
                target_val = total_nav * target_w
                curr_val = self.state["positions"].get(sym, {}).get("shares", 0) * quotes[sym]
                diff = target_val - curr_val

                if diff < -50.0 and sym in self.state["positions"]:  # Trim excess
                    sh_to_sell = int(abs(diff) // quotes[sym])
                    if sh_to_sell > 0:
                        sell_fee_bps = SLIPPAGE_BPS + EXCHANGE_FEES_BPS
                        receipt = self.order_journal.submit_order({
                            "client_order_id": f"BOND-{now_dt.strftime('%Y%m%d')}-{sym}-SELL-{sh_to_sell}",
                            "symbol": sym,
                            "quantity": -sh_to_sell,
                            "price_hint": float(quotes[sym]),
                            "fee_bps": sell_fee_bps,
                            "flat_fee": FLAT_DP_FEE,
                        })
                        if receipt["status"] not in ("FILLED", "PARTIAL_FILL") or receipt.get("cumulative_filled_quantity", receipt.get("filled_quantity", 0)) == 0:
                            logger.warning(f"[ORDER REJECTED] SELL {sh_to_sell} {sym}: {receipt.get('reason', receipt['status'])}")
                            continue
                        self._apply_order_fill(sym, "SELL", receipt, now_dt, trades_executed, is_incremental=False)

            # 2. Buys second with available cash
            for sym, target_w in target_weights.items():
                target_val = total_nav * target_w
                curr_val = self.state["positions"].get(sym, {}).get("shares", 0) * quotes[sym]
                diff = target_val - curr_val

                if diff > 50.0 and quotes[sym] > 0:
                    slip = quotes[sym] * (SLIPPAGE_BPS / 10000.0)
                    stamp = quotes[sym] * (STAMP_DUTY_BUY_BPS / 10000.0)
                    exch = quotes[sym] * (EXCHANGE_FEES_BPS / 10000.0)
                    eff_cost_per_sh = quotes[sym] + slip + stamp + exch

                    sh_to_buy = int(min(diff, self.state["cash"]) // eff_cost_per_sh)
                    if sh_to_buy > 0:
                        trade_val = sh_to_buy * quotes[sym]
                        total_fees = sh_to_buy * (slip + stamp + exch)
                        total_cost = trade_val + total_fees

                        if self.state["cash"] >= total_cost:
                            buy_fee_bps = SLIPPAGE_BPS + STAMP_DUTY_BUY_BPS + EXCHANGE_FEES_BPS
                            receipt = self.order_journal.submit_order({
                                "client_order_id": f"BOND-{now_dt.strftime('%Y%m%d')}-{sym}-BUY-{sh_to_buy}",
                                "symbol": sym,
                                "quantity": sh_to_buy,
                                "price_hint": float(quotes[sym]),
                                "fee_bps": buy_fee_bps,
                                "flat_fee": 0.0,
                            })
                            if receipt["status"] not in ("FILLED", "PARTIAL_FILL") or receipt.get("cumulative_filled_quantity", receipt.get("filled_quantity", 0)) == 0:
                                logger.warning(f"[ORDER REJECTED] BUY {sh_to_buy} {sym}: {receipt.get('reason', receipt['status'])}")
                                continue
                            self._apply_order_fill(sym, "BUY", receipt, now_dt, trades_executed, is_incremental=False)

            self.state["last_rebalance_date"] = now_dt.isoformat()

        # Update and persist equity log & state
        self.log_equity(quotes)
        self._save_state()

        return {
            "status": "SUCCESS",
            "rebalance_executed": should_rebal,
            "rebalance_reason": rebal_reason if should_rebal else None,
            "trades": trades_executed,
            "nav": self.state["nav"],
            "cash": self.state["cash"],
            "daily_carry_credited": daily_carry_credited,
            "total_carry_earned": self.state.get("total_carry_earned", 0.0),
            "positions": {s: p["shares"] for s, p in self.state["positions"].items()},
            "target_weights": target_weights,
            "max_duration_scale": current_scale,
            "drawdown_pct": self.state["current_drawdown_pct"]
        }

    def _apply_order_fill(
        self,
        sym: str,
        side: str,
        receipt: Dict[str, Any],
        now_dt: datetime,
        trades_executed: Optional[List[str]] = None,
        is_incremental: bool = False,
    ) -> int:
        """Applies only un-applied individual fill records from a journal receipt."""
        fills = receipt.get("fills")
        if fills:
            total_applied = 0
            for f in fills:
                total_applied += self._apply_single_fill(
                    sym=sym,
                    side=side,
                    fill_id=str(f["fill_id"]),
                    order_id=str(receipt["order_id"]),
                    qty=abs(float(f["fill_qty"])),
                    fill_px=float(f["fill_price"]),
                    fill_fees=float(f["fill_fees"]),
                    now_dt=now_dt,
                    trades_executed=trades_executed,
                )
            return total_applied

        order_id = str(receipt["order_id"])
        fill_id = str(receipt.get("last_fill_id") or receipt.get("fill_id") or f"{order_id}#cum")
        if is_incremental and "last_fill_quantity" in receipt:
            qty = abs(float(receipt["last_fill_quantity"]))
            fill_px = float(receipt["last_fill_price"])
            fill_fees = float(receipt["last_fill_fees"])
        else:
            qty = abs(float(receipt.get("cumulative_filled_quantity", receipt.get("filled_quantity", 0.0))))
            fill_px = float(receipt["fill_price"])
            fill_fees = float(receipt["total_fees"])
        return self._apply_single_fill(sym, side, fill_id, order_id, qty, fill_px, fill_fees, now_dt, trades_executed)

    def _apply_single_fill(
        self,
        sym: str,
        side: str,
        fill_id: str,
        order_id: str,
        qty: float,
        fill_px: float,
        fill_fees: float,
        now_dt: datetime,
        trades_executed: Optional[List[str]] = None,
    ) -> int:
        """Applies a single atomic fill event idempotently using its own fill_id, price, and fees."""
        applied_fills = self.state.setdefault("applied_fill_ids", [])
        if fill_id in applied_fills:
            return 0
        delta_sh = int(round(qty))
        if delta_sh <= 0:
            return 0
        applied_map = self.state.setdefault("applied_order_fills", {})
        already_applied = float(applied_map.get(order_id, 0.0))

        if side == "SELL":
            pos = self.state["positions"].get(sym)
            if not pos or pos["shares"] <= 0:
                return 0
            sell_sh = min(delta_sh, int(pos["shares"]))
            trade_val = sell_sh * fill_px
            entry_px = pos.get("entry_price", fill_px)
            gain = (fill_px - entry_px) * sell_sh
            tax = (gain * DEBT_STCG_TAX_RATE) if gain > 0 else 0.0

            net_proceeds = trade_val - fill_fees - tax
            self.state["cash"] += net_proceeds
            pos["shares"] -= sell_sh

            self.log_trade(
                symbol=sym,
                side="SELL",
                shares=sell_sh,
                price=fill_px,
                total_cost=-net_proceeds,
                fees=fill_fees,
                tax=tax,
            )
            if trades_executed is not None:
                trades_executed.append(f"SELL {sell_sh} {sym} @ {fill_px:.2f}")
            if pos["shares"] <= 0:
                del self.state["positions"][sym]
            applied_map[order_id] = already_applied + sell_sh
            if fill_id and fill_id not in applied_fills:
                applied_fills.append(fill_id)
            return sell_sh

        filled_val = delta_sh * fill_px
        filled_cost = filled_val + fill_fees
        self.state["cash"] -= filled_cost
        if sym not in self.state["positions"]:
            self.state["positions"][sym] = {
                "shares": delta_sh,
                "entry_price": fill_px,
                "entry_date": now_dt.strftime("%Y-%m-%d"),
                "last_price": fill_px,
            }
        else:
            pos = self.state["positions"][sym]
            total_sh = pos["shares"] + delta_sh
            pos["entry_price"] = (pos["shares"] * pos["entry_price"] + filled_val) / total_sh
            pos["shares"] = total_sh
            pos["last_price"] = fill_px

        self.log_trade(
            symbol=sym,
            side="BUY",
            shares=delta_sh,
            price=fill_px,
            total_cost=filled_cost,
            fees=fill_fees,
            tax=0.0,
        )
        if trades_executed is not None:
            trades_executed.append(f"BUY {delta_sh} {sym} @ {fill_px:.2f}")
        applied_map[order_id] = already_applied + delta_sh
        if fill_id and fill_id not in applied_fills:
            applied_fills.append(fill_id)
        return delta_sh

    def process_open_partial_orders(
        self,
        quotes: Dict[str, float],
        now_dt: datetime,
        current_scale: float = 1.0,
        max_order_age_hours: float = 36.0,
        fill_qty: Optional[float] = None,
    ) -> int:
        """Reauthorizes and advances open PARTIAL_FILL orders in SQLite; cancels stale ones."""
        progressed = 0
        for order in self.order_journal.get_open_partial_orders():
            order_id = order["order_id"]
            sym = order["symbol"]

            created_raw = order.get("created_at")
            if not created_raw:
                self.order_journal.cancel_order(order_id)
                logger.warning(f"[INVALID TIMESTAMP CANCELLED] {order_id} ({sym}) missing created_at")
                continue
            try:
                created_dt = datetime.fromisoformat(str(created_raw).replace(" ", "T"))
                if created_dt.tzinfo is None:
                    created_dt = created_dt.replace(tzinfo=timezone.utc)
            except Exception as exc:
                self.order_journal.cancel_order(order_id)
                logger.warning(f"[INVALID TIMESTAMP CANCELLED] {order_id} ({sym}) unparseable created_at={created_raw!r}: {exc}")
                continue
            age_hours = (now_dt - created_dt).total_seconds() / 3600.0
            if age_hours > max_order_age_hours:
                self.order_journal.cancel_order(order_id)
                logger.warning(f"[STALE ORDER CANCELLED] {order_id} ({sym}) age={age_hours:.1f}h > {max_order_age_hours}h")
                continue

            if sym not in quotes or quotes[sym] <= 0:
                continue

            side = "BUY" if float(order["requested_quantity"]) > 0 else "SELL"
            rem_sh = abs(float(order.get("remaining_quantity", 0.0)))
            if fill_qty is not None:
                rem_sh = min(rem_sh, abs(float(fill_qty)))

            if side == "BUY":
                if current_scale <= 0.0 and sym == "LTGILTBEES.NS":
                    logger.warning(f"[REAUTH BLOCKED: DURATION_SCALE=0] Skipping remaining BUY {order_id} ({sym})")
                    continue
                fee_bps = SLIPPAGE_BPS + STAMP_DUTY_BUY_BPS + EXCHANGE_FEES_BPS
                est_cost = rem_sh * quotes[sym] * (1.0 + fee_bps / 10000.0)
                if self.state["cash"] < est_cost:
                    logger.warning(f"[REAUTH BLOCKED: INSUFFICIENT_CASH] {order_id} needs {est_cost:.2f}, cash={self.state['cash']:.2f}")
                    continue
            else:
                held = self.state["positions"].get(sym, {}).get("shares", 0)
                if held <= 0:
                    self.order_journal.cancel_order(order_id)
                    continue
                fee_bps = SLIPPAGE_BPS + EXCHANGE_FEES_BPS

            receipt = self.order_journal.fill_remaining(
                order_id,
                fill_qty=fill_qty,
                price_hint=float(quotes[sym]),
                fee_bps=fee_bps,
                flat_fee=0.0,
            )
            if receipt:
                self._apply_order_fill(sym, side, receipt, now_dt, is_incremental=True)
                progressed += 1
        return progressed
