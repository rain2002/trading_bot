"""
Specialist Bot 1: ETF and Gold Execution Bot (Phase 1 Champion)
================================================================
Governs Gate B 13-Week Paper Incubation on NSE India with INR 80,000 capital.
Governing Protocols:
  - Base Protocol: PROTOCOL-ETF-GOLD-BONDS-ROTATION-V1-20261112 (SHA-256: 2434e15b...)
  - Amendment V1.1: AMENDMENT-ETF-GOLD-BONDS-V1-1-20261114 (SHA-256: d49b3b44...)

Champion Strategy (Static 5-Asset Mix with Sovereign Gilts):
  - 25.0% GOLDBEES.NS: Physical Domestic Gold ETF (Precious metals inflation hedge)
  - 25.0% MON100.NS: Nasdaq 100 ETF (US secular innovation & tech growth)
  - 15.0% NIFTYBEES.NS: Nifty 50 ETF (India large-cap core compounder)
  - 15.0% MID150BEES.NS / MIDCAPETF.NS: Nifty Midcap 150 ETF (India mid-cap compounder)
  - 20.0% LTGILTBEES.NS / LIQUIDBEES.NS: Sovereign Gilt & Cash Sleeve

Audited Performance (Gate A Sealed Historical & Holdout Verification):
  - In-Sample (2007-09-24 to 2024-12-31, 4,494 Sessions, Zero bfill lookahead):
      CAGR: 15.15% | Max Drawdown: -25.59% | Sharpe Ratio: 0.75 | Trades/Yr: 4.1
  - Out-of-Sample Holdout (2025-01-01 to Present, 463 Sessions on Live NSE ETFs):
      CAGR: 16.49% | Max Drawdown: -11.90% | Sharpe Ratio: 0.88 | Trades/Yr: 5.4
  - Dynamic 200-SMA Trend Rotation failed Gate A (10.67% CAGR, -17.12% MaxDD, 0.59 Sharpe, 34.5 trades/yr)
    and is formally retired for Phase 1.
"""

import os
import sys
import json
import logging
from datetime import datetime, timezone, timedelta
from typing import Dict, Any, List, Optional, Tuple
import pandas as pd
import requests
import yfinance as yf

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from trading_system.app.common.interfaces import StrategyInterface

logger = logging.getLogger("ETFGoldsBot")

# Canonical 5-Asset Universe with Gilt Sleeve
DEFAULT_UNIVERSE = ["GOLDBEES.NS", "MON100.NS", "NIFTYBEES.NS", "MID150BEES.NS", "LTGILTBEES.NS"]
DEFAULT_TARGET_WEIGHTS = {
    "GOLDBEES.NS": 0.25,
    "MON100.NS": 0.25,
    "NIFTYBEES.NS": 0.15,
    "MID150BEES.NS": 0.15,
    "LTGILTBEES.NS": 0.20
}
ALTERNATIVE_SYMBOLS = {
    "MID150BEES.NS": "MIDCAPETF.NS"  # Liquid Mirae Asset Midcap 150 ETF fallback
}

DEFAULT_CAPITAL = 80000.0  # INR 80,000 (Mandatory Phase 1 starting capital)
INCUBATION_TARGET_WEEKS = 13
INCUBATION_TARGET_DAYS = INCUBATION_TARGET_WEEKS * 7
DRIFT_BAND_THRESHOLD = 0.05  # 5 percentage points absolute drift triggers rebalance
MAX_PRICE_STALENESS_DAYS = 5  # Max calendar days since last trade bar before stale-abort

# Transaction friction parameters (Dhan delivery schedule)
FLAT_DP_FEE = 14.75          # Flat Rs 14.75 per sale scrip
STAMP_DUTY_BUY_BPS = 1.5      # 0.015% on buys
EXCHANGE_FEES_BPS = 0.35      # Exchange turnover + SEBI + GST
SLIPPAGE_BPS = 5.0            # 5 bps conservative execution slippage
STT_EQUITY_SELL_BPS = 10.0    # 0.10% STT on equity delivery sales


class ETFGoldsStrategy(StrategyInterface):
    """
    Implements the StrategyInterface for Bot 1 (ETF and Gold Bot).
    Allocates target weights to the 5 core macro pillars (including 20% Gilt sleeve).
    """
    def __init__(self, target_weights: Optional[Dict[str, float]] = None):
        self.target_weights = target_weights or DEFAULT_TARGET_WEIGHTS.copy()
        self.current_risk_status: Dict[str, Any] = {
            "regime": "ACTIVE_CHAMPION_ALLOCATION",
            "weights": self.target_weights,
            "drift_band_threshold": DRIFT_BAND_THRESHOLD
        }

    def evaluate_allocations(
        self,
        current_date: pd.Timestamp,
        market_data: Dict[str, pd.DataFrame],
        portfolio_state: Dict[str, Any]
    ) -> Dict[str, float]:
        """Returns target weights for the portfolio."""
        return self.target_weights

    def get_risk_status(self) -> Dict[str, Any]:
        return self.current_risk_status


class ETFGoldsPaperRunner:
    """
    Production Paper Trading Runner for Bot 1 (Gate B Incubation).
    Maintains isolated state, trade logs, and NAV equity curve.
    Enforces yearly calendar rebalancing, 5% drift-band rebalancing,
    stale price guards, and fail-closed safety.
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
        self.state_file = state_file or os.path.join(data_dir, "etf_gold_state.json")
        self.trades_file = trades_file or os.path.join(data_dir, "etf_gold_trades.csv")
        self.equity_log_file = equity_log_file or os.path.join(data_dir, "etf_gold_equity_log.csv")
        self.order_journal_file = order_journal_file or os.path.join(os.path.dirname(self.state_file), "etf_gold_orders.db")
        self.order_journal = PaperExecutionAdapter(
            slippage_bps=0.0,
            fixed_fee=0.0,
            journal_path=self.order_journal_file,
            require_durable=True,
        )
        self.initial_capital = initial_capital
        self.strategy = strategy or ETFGoldsStrategy()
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
            reconstructed = self.order_journal.reconstruct_from_trade_records(trades_records, bot_prefix="ETF")
            if reconstructed:
                applied_map = self.state.setdefault("applied_order_fills", {})
                applied_fills = self.state.setdefault("applied_fill_ids", [])
                for item in reconstructed:
                    applied_map[item["order_id"]] = item["shares"]
                    if item["fill_id"] not in applied_fills:
                        applied_fills.append(item["fill_id"])
                logger.warning(f"Reconstructed {len(reconstructed)} historical orders into SQLite journal from {self.trades_file}.")
                all_fills = self.order_journal.get_all_fills()

        # P0: Replay any journal fills committed before a crash that are missing from applied_fill_ids
        applied_fills = self.state.setdefault("applied_fill_ids", [])
        replayed = 0
        if all_fills:
            # Only replay if state already tracks applied_fill_ids OR positions haven't diverged from prior legacy state
            has_legacy_untracked_state = (not applied_fills) and bool(self.state.get("positions")) and len(trades_records) > 0 and len(all_fills) == len(trades_records)
            if has_legacy_untracked_state:
                # Legacy state with matching trade log & journal: anchor fill_ids without double-applying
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

        # P1: Verify completeness against active positions
        if self.state.get("positions") or self.state.get("days_incubated", 0) > 0:
            if not all_fills and not self.order_journal.has_orders():
                raise RuntimeError(
                    "FAIL_CLOSED: SQLite order journal is missing/empty while ETF portfolio state has active positions or history."
                )
            if self.state.get("positions") and all_fills:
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
        return {
            "bot_name": "ETF_AND_GOLD_BOT",
            "phase": "PHASE_1",
            "gate": "GATE_B_PAPER",
            "incubation_start_date": now_iso,
            "incubation_target_weeks": INCUBATION_TARGET_WEEKS,
            "days_incubated": 0,
            "initial_capital": self.initial_capital,
            "cash": self.initial_capital,
            "positions": {},  # sym -> {shares: int, avg_price: float, last_price: float, entry_date: str}
            "nav": self.initial_capital,
            "hwm": self.initial_capital,
            "current_drawdown_pct": 0.0,
            "max_drawdown_pct": 0.0,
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
            "bot": "ETF_AND_GOLD",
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

        # Calculate incubation days from incubation_start_date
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
            "timestamp", "session_date", "nav", "cash", "holdings_val",
            "hwm", "current_drawdown_pct", "max_drawdown_pct",
            "days_incubated", "weeks_incubated", "incubation_complete"
        ]
        session_date = self.state.get("last_bar_date") or datetime.now(timezone.utc).strftime("%Y-%m-%d")

        record = {
            "timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
            "session_date": str(session_date),
            "nav": round(nav, 2),
            "cash": round(self.state["cash"], 2),
            "holdings_val": round(pos_val, 2),
            "hwm": round(hwm, 2),
            "current_drawdown_pct": round(dd, 2),
            "max_drawdown_pct": self.state["max_drawdown_pct"],
            "days_incubated": days,
            "weeks_incubated": round(days / 7.0, 1),
            "incubation_complete": days >= INCUBATION_TARGET_DAYS
        }

        if os.path.exists(self.equity_log_file) and os.path.getsize(self.equity_log_file) > 0:
            try:
                existing_df = pd.read_csv(self.equity_log_file, dtype=str)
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
                logger.warning(f"Error checking ETF equity log for deduplication: {e}")

        df = pd.DataFrame([record])
        for col in canonical_fields:
            if col not in df.columns:
                df[col] = ""
        df = df[canonical_fields]
        header = not os.path.exists(self.equity_log_file) or os.path.getsize(self.equity_log_file) == 0
        df.to_csv(self.equity_log_file, mode="a", index=False, header=header)

    def fetch_current_quotes(self, symbols: List[str]) -> Tuple[Dict[str, float], List[str]]:
        """
        Fetches latest closing prices using yfinance.
        Enforces stale-price guard (<= 5 calendar days old).
        Returns: (quotes_dict, list_of_stale_or_missing_symbols)
        """
        quotes: Dict[str, float] = {}
        stale_or_missing: List[str] = []
        now_dt = datetime.now(timezone.utc)
        latest_bar_date: Optional[str] = None

        for sym in symbols:
            lookup_sym = sym
            try:
                t = yf.Ticker(lookup_sym)
                hist = t.history(period="10d")
                if (hist.empty or hist.dropna(subset=["Close"]).empty) and sym in ALTERNATIVE_SYMBOLS:
                    lookup_sym = ALTERNATIVE_SYMBOLS[sym]
                    t = yf.Ticker(lookup_sym)
                    hist = t.history(period="10d")

                valid_hist = hist.dropna(subset=["Close"]) if not hist.empty else pd.DataFrame()
                if valid_hist.empty:
                    stale_or_missing.append(f"{sym} (EMPTY_HISTORY)")
                    continue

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
                    fi_price = getattr(t.fast_info, "last_price", None)
                    if fi_price is not None and not pd.isna(fi_price):
                        fi_val = float(fi_price)
                        # Ensure cross-check price is positive and within 20% of last close
                        if fi_val > 0 and (last_price <= 0 or abs(fi_val - last_price) / last_price <= 0.20):
                            last_price = fi_val
                except Exception:
                    pass

                if last_price <= 0 or pd.isna(last_price):
                    stale_or_missing.append(f"{sym} (INVALID_PRICE: {last_price})")
                else:
                    quotes[sym] = last_price
            except Exception as e:
                logger.error(f"Failed to fetch quote for {sym}: {e}")
                stale_or_missing.append(f"{sym} (ERROR: {str(e)[:30]})")

        if latest_bar_date:
            self.state["last_bar_date"] = latest_bar_date

        return quotes, stale_or_missing

    def evaluate_rebalance_trigger(
        self,
        current_weights: Dict[str, float],
        target_weights: Dict[str, float],
        current_date: datetime
    ) -> Tuple[bool, str]:
        """
        Evaluates whether a portfolio rebalance is triggered:
        1. Opening allocation (zero positions held)
        2. Yearly calendar rebalance (final trading session of the year)
        3. Drift band trigger: any asset weight drifts > 5 percentage points from target
        """
        if not self.state["positions"]:
            return True, "INITIAL_OPENING_ALLOCATION"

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

    def fetch_mon100_inav(self) -> Tuple[Optional[float], Optional[datetime]]:
        """
        Fetch live iNAV (NSE quote-equity) or latest official EOD NAV (AMFI NAVAll.txt) for MON100.NS.
        Returns (inav_price, as_of_utc_dt) or (None, None) on failure.
        """
        headers = {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36",
            "Accept": "application/json,text/plain,*/*",
        }
        # 1. Primary: NSE quote-equity live iNAV
        try:
            sess = requests.Session()
            sess.get("https://www.nseindia.com", headers=headers, timeout=6)
            resp = sess.get("https://www.nseindia.com/api/quote-equity?symbol=MON100", headers=headers, timeout=6)
            if resp.status_code == 200:
                data = resp.json()
                inav_raw = data.get("priceInfo", {}).get("iNavValue")
                ts_raw = data.get("metadata", {}).get("lastUpdateTime")
                if inav_raw is not None and float(inav_raw) > 0:
                    as_of = datetime.now(timezone.utc)
                    if ts_raw:
                        for fmt in ("%d-%b-%Y %H:%M:%S", "%d-%b-%Y"):
                            try:
                                parsed = datetime.strptime(str(ts_raw).strip(), fmt)
                                as_of = parsed.replace(tzinfo=timezone(timedelta(hours=5, minutes=30))).astimezone(timezone.utc)
                                break
                            except ValueError:
                                continue
                    return float(inav_raw), as_of
        except Exception as e:
            logger.warning(f"NSE MON100 iNAV fetch failed: {e}")

        # 2. Fallback: AMFI official EOD NAV (INF247L01AP3 / Motilal Oswal Nasdaq 100 ETF)
        try:
            resp = requests.get("https://www.amfiindia.com/spages/NAVAll.txt", headers=headers, timeout=10)
            if resp.status_code == 200:
                for line in resp.text.splitlines():
                    if "INF247L01AP3" in line or "Motilal Oswal Nasdaq 100 ETF" in line:
                        parts = [p.strip() for p in line.split(";")]
                        if len(parts) >= 6:
                            nav_val = float(parts[4])
                            nav_dt = datetime.strptime(parts[5], "%d-%b-%Y").replace(tzinfo=timezone.utc)
                            if nav_val > 0:
                                return nav_val, nav_dt
        except Exception as e:
            logger.warning(f"AMFI MON100 NAV fallback failed: {e}")

        return None, None

    def check_mon100_inav_premium(
        self,
        market_price: float,
        inav_override: Optional[Tuple[Optional[float], Optional[datetime]]] = None,
        max_premium: float = 0.02,
        max_age_days: int = 3,
    ) -> Tuple[bool, str]:
        """
        Fail-closed buy guard for MON100.NS: blocks buys if iNAV is missing, older than
        `max_age_days`, or if market price exceeds iNAV by more than `max_premium` (default 2%).
        """
        inav_val, as_of_dt = inav_override if inav_override is not None else self.fetch_mon100_inav()
        if inav_val is None or inav_val <= 0 or as_of_dt is None:
            return False, "MON100_INAV_MISSING"
        age_days = (datetime.now(timezone.utc) - as_of_dt).days
        if age_days > max_age_days:
            return False, f"MON100_INAV_STALE_{age_days}d"
        premium = (market_price / inav_val) - 1.0
        if premium > max_premium:
            return False, f"MON100_PREMIUM_{premium:.2%}_GT_{max_premium:.0%}"
        return True, f"OK_PREMIUM_{premium:.2%}"

    def run_daily_cycle(
        self,
        quotes: Optional[Dict[str, float]] = None,
        inav_quotes: Optional[Dict[str, Tuple[Optional[float], Optional[datetime]]]] = None,
        cro_can_enter: bool = True,
        cro_exposure_scale: float = 1.0,
    ) -> Dict[str, Any]:
        """
        Executes daily evaluation, drift monitoring, rebalancing, and state persistence.
        Fails closed on any missing or stale quote.
        """
        target_weights = self.strategy.evaluate_allocations(
            current_date=pd.Timestamp.now(timezone.utc),
            market_data={},
            portfolio_state=self.state
        )
        # Apply authoritative CRO exposure scaling (e.g. 0.70 at -10% DD, 0.10 at -18% DD, 0.0 on halt)
        scale = max(0.0, min(1.0, float(cro_exposure_scale)))
        if scale < 1.0:
            risky_syms = [s for s in target_weights if s != "LTGILTBEES.NS"]
            freed = 0.0
            for s in risky_syms:
                orig = target_weights[s]
                target_weights[s] = round(orig * scale, 6)
                freed += orig - target_weights[s]
            if "LTGILTBEES.NS" in target_weights:
                target_weights["LTGILTBEES.NS"] = round(target_weights["LTGILTBEES.NS"] + freed, 6)

        symbols = list(target_weights.keys())
        stale_symbols: List[str] = []

        use_live_inav = (quotes is None) or (inav_quotes is not None)
        if quotes is None:
            quotes, stale_symbols = self.fetch_current_quotes(symbols)

        # Fail-closed guard: all 5 assets must have valid, fresh quotes
        missing = [sym for sym in symbols if sym not in quotes or quotes[sym] <= 0]
        if missing or stale_symbols:
            logger.error(f"Fail-closed: Missing/stale quotes detected: {missing + stale_symbols}. Aborting cycle without trading.")
            return {
                "status": "FAIL_CLOSED",
                "missing_quotes": missing,
                "stale_quotes": stale_symbols,
                "nav": self.state["nav"]
            }

        # Update position current prices and calculate holdings value
        for sym in self.state["positions"]:
            if sym in quotes:
                self.state["positions"][sym]["last_price"] = quotes[sym]

        now_dt = datetime.now(timezone.utc)
        self.process_open_partial_orders(
            quotes,
            now_dt,
            cro_can_enter=cro_can_enter,
            cro_exposure_scale=scale,
            inav_quotes=inav_quotes,
            use_live_inav=use_live_inav,
        )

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

        should_rebal, rebal_reason = self.evaluate_rebalance_trigger(current_weights, target_weights, now_dt)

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
                        stt_bps = STT_EQUITY_SELL_BPS if sym in ["NIFTYBEES.NS", "MID150BEES.NS"] else 0.0
                        sell_fee_bps = SLIPPAGE_BPS + stt_bps + EXCHANGE_FEES_BPS
                        receipt = self.order_journal.submit_order({
                            "client_order_id": f"ETF-{now_dt.strftime('%Y%m%d')}-{sym}-SELL-{sh_to_sell}",
                            "symbol": sym,
                            "quantity": -sh_to_sell,
                            "price_hint": float(quotes[sym]),
                            "fee_bps": sell_fee_bps,
                            "flat_fee": FLAT_DP_FEE,
                        })
                        if receipt["status"] not in ("FILLED", "PARTIAL_FILL") or receipt.get("cumulative_filled_quantity", receipt.get("filled_quantity", 0)) == 0:
                            logger.warning(f"[ORDER REJECTED] SELL {sh_to_sell} {sym}: {receipt.get('reason', receipt['status'])}")
                            continue
                        self._apply_order_fill(sym, "SELL", receipt, now_dt, is_incremental=False)

            # 2. Buys second using available cash
            for sym, target_w in target_weights.items():
                target_val = total_nav * target_w
                curr_val = self.state["positions"].get(sym, {}).get("shares", 0) * quotes[sym]
                diff = target_val - curr_val

                if diff > 50.0 and self.state["cash"] > 100.0:
                    if not cro_can_enter and sym != "LTGILTBEES.NS":
                        logger.warning(f"[CRO ENTRY GATE] Blocking BUY for {sym}: CRO can_enter_new_trades=False")
                        continue
                    px = quotes[sym]
                    if sym == "MON100.NS" and use_live_inav:
                        override = inav_quotes.get("MON100.NS") if inav_quotes is not None else None
                        allowed, guard_reason = self.check_mon100_inav_premium(px, inav_override=override)
                        if not allowed:
                            logger.warning(f"[MON100 PREMIUM GUARD] Skipping BUY for MON100.NS @ INR {px:.2f}: {guard_reason}")
                            continue
                    alloc = min(diff, self.state["cash"] * 0.98)
                    sh_to_buy = int(alloc // (px * (1 + (SLIPPAGE_BPS + STAMP_DUTY_BUY_BPS + EXCHANGE_FEES_BPS) / 10000.0)))
                    if sh_to_buy > 0:
                        trade_val = sh_to_buy * px
                        slip = trade_val * (SLIPPAGE_BPS / 10000.0)
                        stamp = trade_val * (STAMP_DUTY_BUY_BPS / 10000.0)
                        exch = trade_val * (EXCHANGE_FEES_BPS / 10000.0)
                        total_fees = slip + stamp + exch
                        total_cost = trade_val + total_fees

                        if self.state["cash"] >= total_cost:
                            buy_fee_bps = SLIPPAGE_BPS + STAMP_DUTY_BUY_BPS + EXCHANGE_FEES_BPS
                            receipt = self.order_journal.submit_order({
                                "client_order_id": f"ETF-{now_dt.strftime('%Y%m%d')}-{sym}-BUY-{sh_to_buy}",
                                "symbol": sym,
                                "quantity": sh_to_buy,
                                "price_hint": float(px),
                                "fee_bps": buy_fee_bps,
                                "flat_fee": 0.0,
                            })
                            if receipt["status"] not in ("FILLED", "PARTIAL_FILL") or receipt.get("cumulative_filled_quantity", receipt.get("filled_quantity", 0)) == 0:
                                logger.warning(f"[ORDER REJECTED] BUY {sh_to_buy} {sym}: {receipt.get('reason', receipt['status'])}")
                                continue
                            self._apply_order_fill(sym, "BUY", receipt, now_dt, is_incremental=False)

            self.state["last_rebalance_date"] = now_dt.isoformat()

        # Update NAV, HWM, drawdown, and incubation days
        self.log_equity(quotes)
        self._save_state()

        return {
            "status": "SUCCESS",
            "nav": self.state["nav"],
            "cash": self.state["cash"],
            "positions": self.state["positions"],
            "current_weights": current_weights,
            "rebalance_executed": should_rebal,
            "rebalance_reason": rebal_reason,
            "current_drawdown_pct": self.state.get("current_drawdown_pct", 0.0),
            "max_drawdown_pct": self.state.get("max_drawdown_pct", 0.0),
            "days_incubated": self.state["days_incubated"],
            "weeks_incubated": round(self.state["days_incubated"] / 7.0, 1),
            "incubation_progress_pct": round(min(100.0, (self.state["days_incubated"] / INCUBATION_TARGET_DAYS) * 100.0), 1)
        }

    def _apply_order_fill(
        self,
        sym: str,
        side: str,
        receipt: Dict[str, Any],
        now_dt: datetime,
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
        return self._apply_single_fill(sym, side, fill_id, order_id, qty, fill_px, fill_fees, now_dt)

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
            tax = 0.0
            if gain > 0:
                entry_dt_str = pos.get("entry_date", now_dt.strftime("%Y-%m-%d"))
                try:
                    h_days = (now_dt.date() - datetime.strptime(entry_dt_str, "%Y-%m-%d").date()).days
                except Exception:
                    h_days = 0
                tax_rate = 0.125 if h_days >= 365 else 0.15
                tax = gain * tax_rate

            proceeds = trade_val - fill_fees - tax
            self.state["cash"] += proceeds
            pos["shares"] -= sell_sh
            if pos["shares"] <= 0:
                del self.state["positions"][sym]
            self.log_trade(sym, "SELL", sell_sh, fill_px, proceeds, fill_fees, tax)
            logger.info(f"Sold {sell_sh} shs of {sym} @ INR {fill_px:.2f} (Proceeds: INR {proceeds:.2f})")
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
                "last_price": fill_px,
                "entry_date": now_dt.strftime("%Y-%m-%d"),
            }
        else:
            pos = self.state["positions"][sym]
            prev_sh = pos["shares"]
            pos["shares"] += delta_sh
            pos["entry_price"] = ((prev_sh * pos["entry_price"]) + (delta_sh * fill_px)) / pos["shares"]
            pos["last_price"] = fill_px
        self.log_trade(sym, "BUY", delta_sh, fill_px, filled_cost, fill_fees, 0.0)
        logger.info(f"Bought {delta_sh} shs of {sym} @ INR {fill_px:.2f} (Cost: INR {filled_cost:.2f})")
        applied_map[order_id] = already_applied + delta_sh
        if fill_id and fill_id not in applied_fills:
            applied_fills.append(fill_id)
        return delta_sh

    def process_open_partial_orders(
        self,
        quotes: Dict[str, float],
        now_dt: datetime,
        cro_can_enter: bool = True,
        cro_exposure_scale: float = 1.0,
        inav_quotes: Optional[Dict[str, Tuple[Optional[float], Optional[datetime]]]] = None,
        use_live_inav: bool = True,
        max_order_age_hours: float = 36.0,
        fill_qty: Optional[float] = None,
    ) -> int:
        """Reauthorizes and advances open PARTIAL_FILL orders in SQLite; cancels stale ones."""
        progressed = 0
        for order in self.order_journal.get_open_partial_orders():
            order_id = order["order_id"]
            sym = order["symbol"]

            # 1. Staleness & timestamp validation (fail closed on missing/invalid timestamps)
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
                if cro_exposure_scale <= 0.0 or (not cro_can_enter and sym != "LTGILTBEES.NS"):
                    logger.warning(f"[REAUTH BLOCKED: CRO] Skipping remaining BUY {order_id} ({sym})")
                    continue
                if sym == "MON100.NS" and use_live_inav:
                    override = inav_quotes.get("MON100.NS") if inav_quotes is not None else None
                    allowed, guard_reason = self.check_mon100_inav_premium(quotes[sym], inav_override=override)
                    if not allowed:
                        logger.warning(f"[REAUTH BLOCKED: MON100] Skipping remaining BUY {order_id}: {guard_reason}")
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
                stt_bps = STT_EQUITY_SELL_BPS if sym in ["NIFTYBEES.NS", "MID150BEES.NS"] else 0.0
                fee_bps = SLIPPAGE_BPS + stt_bps + EXCHANGE_FEES_BPS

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
