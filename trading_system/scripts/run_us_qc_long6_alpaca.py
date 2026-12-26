"""
QC_US_LONG6 Alpaca Paper Trading Runner
=======================================
Executes Protocol QC_US_LONG6 (Dual-Mode Quality-Momentum / Low-Vol Rotation)
against the user's Alpaca Paper account (https://paper-api.alpaca.markets).

Rules:
  - Zero ETFs traded. SPY is read-only as the macro regime sensor.
  - Zero shorting, zero margin/leverage (94% max gross equity, 6% cash buffer).
  - Risk-ON (SPY >= 200-SMA 3d, or SPY >= 50-SMA & 20d ROC > +4%):
      Top 10 Quality-Gated Momentum (50% 12M-1M/Vol60 + 50% 6M-1M/Vol60), Top 20 buffer.
  - Risk-OFF (SPY < 200-SMA 3d, not in recovery):
      Top 10 Lowest-Volatility Quality Large-Caps (MarketCap > $10B, lowest 252d vol), Top 20 buffer.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import re
import sys
import warnings
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd
import yfinance as yf
from dotenv import load_dotenv

warnings.filterwarnings("ignore")

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from trading_system.app.broker.alpaca import AlpacaBrokerAdapter
from trading_system.app.execution.alpaca_live import AlpacaExecutionAdapter
from trading_system.app.notifications.notifier import QuantNotifier

DATA_DIR = os.path.join(PROJECT_ROOT, "trading_system", "data")
UNIVERSE_CSV = os.path.join(DATA_DIR, "us_wider_universe_pit_intervals.csv")
STATE_FILE = os.path.join(DATA_DIR, "us_qc_long6_state.json")
TRADES_CSV = os.path.join(DATA_DIR, "us_qc_long6_trades.csv")
EQUITY_LOG_CSV = os.path.join(DATA_DIR, "us_qc_long6_equity_log.csv")

PAPER_BASE_URL = "https://paper-api.alpaca.markets"
MAX_GROSS_EXPOSURE = 0.94
CASH_BUFFER_PCT = 0.055
TOP_N = 10
HOLD_BUFFER_N = 20


def load_active_us_universe(csv_path: str = UNIVERSE_CSV) -> List[str]:
    """Load currently active non-ETF US common stock tickers from the latest PIT snapshot."""
    df = pd.read_csv(csv_path)
    latest_end = df["end_date"].dropna().astype(str).max()
    active = df[df["end_date"] == latest_end]["ticker"].dropna().astype(str).unique().tolist()
    return sorted(t for t in active if t != "SPY")


def evaluate_spy_regime(spy_closes: pd.Series, prev_risk_off: bool = False) -> bool:
    """Evaluate 3-day confirmed SPY 200-SMA / 50-SMA + 20d ROC regime."""
    s = spy_closes.dropna().astype(float)
    if len(s) < 205:
        return prev_risk_off
    sma200 = s.rolling(200).mean()
    sma50 = s.rolling(50).mean()
    roc20 = (s / s.shift(20)) - 1.0

    risk_off = False
    below_days = 0
    above_days = 0
    for i in range(200, len(s)):
        px = float(s.iloc[i])
        s200 = float(sma200.iloc[i])
        s50 = float(sma50.iloc[i])
        r20 = float(roc20.iloc[i])
        if px < s200:
            below_days += 1
            above_days = 0
        else:
            above_days += 1
            below_days = 0

        if below_days >= 3:
            risk_off = not (px >= s50 and r20 > 0.04)
        elif above_days >= 3:
            risk_off = False
    return risk_off


def _winsorized_z(values: np.ndarray) -> np.ndarray:
    lo, hi = np.percentile(values, [1, 99])
    clipped = np.clip(values, lo, hi)
    std = float(np.std(clipped))
    if std <= 1e-9:
        return np.zeros_like(clipped)
    return (clipped - float(np.mean(clipped))) / std


MIN_VALID_FUNDAMENTALS = 20
REQUIRED_FUNDAMENTAL_FIELDS = ("roe", "gm", "de", "mcap")
MAX_PRICE_STALENESS_SESSIONS = 1
MAX_POSITION_WEIGHT_PCT = 0.15


_XNYS_CALENDAR: Any = None


def _get_xnys_calendar() -> Any:
    """Lazily load authoritative XNYS calendar from exchange-calendars."""
    global _XNYS_CALENDAR
    if _XNYS_CALENDAR is None:
        import exchange_calendars as xcals
        _XNYS_CALENDAR = xcals.get_calendar("XNYS")
    return _XNYS_CALENDAR


def is_xnys_session(d: date) -> bool:
    """Return True iff calendar date `d` is an official XNYS trading session."""
    cal = _get_xnys_calendar()
    return bool(cal.is_session(pd.Timestamp(d)))


def count_xnys_sessions_between(bar_date: date, ref_date: date) -> int:
    """Count official XNYS trading sessions strictly after `bar_date` up to and including `ref_date`."""
    if ref_date <= bar_date:
        return 0
    cal = _get_xnys_calendar()
    start = pd.Timestamp(bar_date + timedelta(days=1))
    end = pd.Timestamp(ref_date)
    return int(len(cal.sessions_in_range(start, end)))


def validate_fresh_prices(
    required_symbols: List[str],
    closes: pd.DataFrame,
    now_utc: datetime,
    max_staleness_sessions: int = MAX_PRICE_STALENESS_SESSIONS,
) -> Tuple[Dict[str, float], Dict[str, str]]:
    """
    Validate latest price and bar-date freshness for every required symbol
    (both selected and held) using an explicit XNYS trading-session calendar.

    - Rejects missing, empty, non-numeric, boolean, non-finite, zero, or negative prices.
    - Rejects invalid, future, or non-XNYS-session bar dates (weekends & holidays).
    - Computes age as actual XNYS trading sessions strictly after `bar_date`
      through `ref_date` (inclusive).
    - Never silently skips a held or selected ticker.
    """
    if max_staleness_sessions < 0:
        raise ValueError(f"max_staleness_sessions must be >= 0 (got {max_staleness_sessions}).")
    ref_ts = pd.Timestamp(now_utc)
    if ref_ts.tzinfo is None:
        ref_ts = ref_ts.tz_localize("UTC")
    else:
        ref_ts = ref_ts.tz_convert("UTC")
    ref_date = ref_ts.date()

    valid_prices: Dict[str, float] = {}
    failures: Dict[str, str] = {}
    for sym in sorted(set(required_symbols)):
        if closes is None or closes.empty or sym not in closes.columns:
            failures[sym] = "MISSING_PRICE_SERIES"
            continue
        raw_col = closes[sym]
        if raw_col.empty:
            failures[sym] = "EMPTY_PRICE_SERIES"
            continue
        # Check the latest row BEFORE dropna so a trailing NaN/Inf is never silently skipped.
        raw_px = raw_col.iloc[-1]
        if isinstance(raw_px, bool):
            failures[sym] = f"INVALID_PRICE_VALUE:{raw_px!r}"
            continue
        try:
            px = float(raw_px)
        except (TypeError, ValueError):
            failures[sym] = f"NON_NUMERIC_PRICE:{raw_px!r}"
            continue
        if not math.isfinite(px):
            failures[sym] = f"NON_FINITE_PRICE:{raw_px!r}"
            continue
        if px <= 0.0:
            failures[sym] = f"NON_POSITIVE_PRICE:{px!r}"
            continue

        try:
            bar_ts = pd.Timestamp(raw_col.index[-1])
            if pd.isna(bar_ts):
                failures[sym] = "INVALID_PRICE_DATE:NaT"
                continue
            if bar_ts.tzinfo is not None:
                bar_ts = bar_ts.tz_convert("UTC")
            bar_date = bar_ts.date()
        except Exception as exc:
            failures[sym] = f"INVALID_PRICE_DATE:{exc}"
            continue

        if bar_date > ref_date:
            failures[sym] = f"FUTURE_PRICE_DATE:{bar_date.isoformat()}>{ref_date.isoformat()}"
            continue
        if not is_xnys_session(bar_date):
            failures[sym] = f"NON_SESSION_PRICE_DATE:{bar_date.isoformat()}"
            continue

        age_sessions = count_xnys_sessions_between(bar_date, ref_date)
        if age_sessions > max_staleness_sessions:
            failures[sym] = (
                f"STALE_PRICE_DATE:{bar_date.isoformat()}"
                f"(age_sessions={age_sessions}>{max_staleness_sessions})"
            )
            continue
        valid_prices[sym] = px

    return valid_prices, failures


def check_concentration_limits(
    positions: Dict[str, Any],
    prices: Dict[str, float],
    equity: float,
    planned_orders: List[Dict[str, Any]],
    max_weight_pct: float = MAX_POSITION_WEIGHT_PCT,
    eps: float = 1e-9,
) -> Dict[str, Any]:
    """
    Fail-closed hard per-symbol concentration ceiling, independent of equal-weight
    targets and rebalance tolerances.

    - Validates every broker position quantity as finite and non-negative (rejects
      NaN, ±inf, bool, non-numeric, and unexpected short/negative positions).
    - Never silently excludes SPY: any nonzero SPY position is rejected.
    - Treats any existing position with weight > max_weight_pct as an active breach.
    - While an active breach exists:
      * No planned orders -> fail closed (`ACTIVE_CONCENTRATION_BREACH`).
      * Any BUY (even on a different symbol) -> fail closed.
      * Any SELL on a non-breached symbol -> fail closed.
      * Only SELL orders that strictly reduce breached positions are permitted.
    - Preserves projected post-BUY concentration check (`proj_w > max_weight_pct`).
    """
    if isinstance(equity, bool):
        return {
            "ok": False,
            "reason": f"INVALID_EQUITY_FOR_CONCENTRATION:{equity!r}",
            "existing_breaches": {},
            "projected_breaches": {},
        }
    try:
        eq = float(equity)
    except (TypeError, ValueError):
        return {
            "ok": False,
            "reason": f"INVALID_EQUITY_FOR_CONCENTRATION:{equity!r}",
            "existing_breaches": {},
            "projected_breaches": {},
        }
    if not math.isfinite(eq) or eq <= 0.0:
        return {
            "ok": False,
            "reason": f"INVALID_EQUITY_FOR_CONCENTRATION:{equity!r}",
            "existing_breaches": {},
            "projected_breaches": {},
        }

    if not isinstance(positions, dict):
        return {
            "ok": False,
            "reason": f"INVALID_POSITIONS_PAYLOAD_FOR_CONCENTRATION:{type(positions).__name__}",
            "existing_breaches": {},
            "projected_breaches": {},
        }

    norm_positions: Dict[str, float] = {}
    existing_breaches: Dict[str, float] = {}
    projected_breaches: Dict[str, Dict[str, float]] = {}

    for raw_sym, raw_qty in sorted(positions.items()):
        sym = str(raw_sym or "").replace(".", "-").upper()
        if not sym:
            return {
                "ok": False,
                "reason": "EMPTY_SYMBOL_IN_POSITIONS_FOR_CONCENTRATION",
                "existing_breaches": existing_breaches,
                "projected_breaches": projected_breaches,
            }
        if isinstance(raw_qty, bool):
            return {
                "ok": False,
                "reason": f"INVALID_POSITION_QTY_FOR_CONCENTRATION:{sym}:{raw_qty!r}",
                "existing_breaches": existing_breaches,
                "projected_breaches": projected_breaches,
            }
        try:
            q = float(raw_qty)
        except (TypeError, ValueError):
            return {
                "ok": False,
                "reason": f"INVALID_POSITION_QTY_FOR_CONCENTRATION:{sym}:{raw_qty!r}",
                "existing_breaches": existing_breaches,
                "projected_breaches": projected_breaches,
            }
        if not math.isfinite(q) or q < 0.0:
            return {
                "ok": False,
                "reason": f"INVALID_OR_SHORT_POSITION_FOR_CONCENTRATION:{sym}:{raw_qty!r}",
                "existing_breaches": existing_breaches,
                "projected_breaches": projected_breaches,
            }
        norm_positions[sym] = q
        if q == 0.0:
            continue
        if sym == "SPY":
            return {
                "ok": False,
                "reason": f"UNEXPECTED_SPY_POSITION:{q}",
                "existing_breaches": existing_breaches,
                "projected_breaches": projected_breaches,
            }
        px = prices.get(sym)
        if px is None or not math.isfinite(px) or px <= 0.0:
            return {
                "ok": False,
                "reason": f"MISSING_VALUATION_PRICE_FOR_HELD:{sym}",
                "existing_breaches": existing_breaches,
                "projected_breaches": projected_breaches,
            }
        w = (q * px) / eq
        if w > max_weight_pct + eps:
            existing_breaches[sym] = round(w, 6)

    # While an active breach exists, block all activity except reducing sells on breached symbols.
    if existing_breaches and not planned_orders:
        return {
            "ok": False,
            "reason": f"ACTIVE_CONCENTRATION_BREACH:{sorted(existing_breaches.keys())}",
            "existing_breaches": existing_breaches,
            "projected_breaches": projected_breaches,
        }

    # Aggregate planned orders per normalized symbol before evaluating exposure.
    agg_buys: Dict[str, float] = {}
    agg_sells: Dict[str, float] = {}
    for order in planned_orders:
        if not isinstance(order, dict):
            return {
                "ok": False,
                "reason": f"MALFORMED_ORDER_FOR_CONCENTRATION:{type(order).__name__}",
                "existing_breaches": existing_breaches,
                "projected_breaches": projected_breaches,
            }
        sym = str(order.get("symbol") or "").replace(".", "-").strip().upper()
        side = str(order.get("side") or "").strip().upper()
        if not sym:
            return {
                "ok": False,
                "reason": "EMPTY_SYMBOL_IN_ORDER_FOR_CONCENTRATION",
                "existing_breaches": existing_breaches,
                "projected_breaches": projected_breaches,
            }
        raw_qty = order.get("quantity", 0)
        if isinstance(raw_qty, bool):
            return {
                "ok": False,
                "reason": f"INVALID_ORDER_QTY_FOR_CONCENTRATION:{sym}:{raw_qty!r}",
                "existing_breaches": existing_breaches,
                "projected_breaches": projected_breaches,
            }
        try:
            ord_qty = float(raw_qty)
        except (TypeError, ValueError):
            return {
                "ok": False,
                "reason": f"INVALID_ORDER_QTY_FOR_CONCENTRATION:{sym}:{raw_qty!r}",
                "existing_breaches": existing_breaches,
                "projected_breaches": projected_breaches,
            }
        if not math.isfinite(ord_qty) or ord_qty <= 0.0:
            return {
                "ok": False,
                "reason": f"INVALID_ORDER_QTY_FOR_CONCENTRATION:{sym}:{raw_qty!r}",
                "existing_breaches": existing_breaches,
                "projected_breaches": projected_breaches,
            }
        px = prices.get(sym)
        if px is None or not math.isfinite(px) or px <= 0.0:
            return {
                "ok": False,
                "reason": f"MISSING_VALUATION_PRICE_FOR_ORDER:{sym}",
                "existing_breaches": existing_breaches,
                "projected_breaches": projected_breaches,
            }
        if side == "BUY":
            agg_buys[sym] = agg_buys.get(sym, 0.0) + ord_qty
        elif side == "SELL":
            agg_sells[sym] = agg_sells.get(sym, 0.0) + ord_qty
        else:
            return {
                "ok": False,
                "reason": f"INVALID_ORDER_SIDE_FOR_CONCENTRATION:{sym}:{side!r}",
                "existing_breaches": existing_breaches,
                "projected_breaches": projected_breaches,
            }

    for sym in sorted(set(agg_buys.keys()) | set(agg_sells.keys())):
        if sym in agg_buys and sym in agg_sells:
            return {
                "ok": False,
                "reason": f"CONTRADICTORY_BUY_AND_SELL_ORDERS:{sym}",
                "existing_breaches": existing_breaches,
                "projected_breaches": projected_breaches,
            }
        px = prices[sym]
        cur_qty = norm_positions.get(sym, 0.0)
        if sym in agg_buys:
            if existing_breaches:
                return {
                    "ok": False,
                    "reason": (
                        f"BUY_BLOCKED_BY_ACTIVE_CONCENTRATION_BREACH:"
                        f"buy={sym},breaches={sorted(existing_breaches.keys())}"
                    ),
                    "existing_breaches": existing_breaches,
                    "projected_breaches": projected_breaches,
                }
            proj_qty = cur_qty + agg_buys[sym]
            proj_w = (proj_qty * px) / eq
            if proj_w > max_weight_pct + eps:
                projected_breaches[sym] = {
                    "side": "BUY",
                    "current_weight": round((cur_qty * px) / eq, 6),
                    "projected_weight": round(proj_w, 6),
                    "max_weight": max_weight_pct,
                }
        else:
            proj_qty = cur_qty - agg_sells[sym]
            if proj_qty < -eps:
                return {
                    "ok": False,
                    "reason": f"SELL_EXCEEDS_POSITION_FOR_CONCENTRATION:{sym}:{agg_sells[sym]}>{cur_qty}",
                    "existing_breaches": existing_breaches,
                    "projected_breaches": projected_breaches,
                }
            if existing_breaches and sym not in existing_breaches:
                return {
                    "ok": False,
                    "reason": (
                        f"SELL_DOES_NOT_REDUCE_ACTIVE_BREACH:"
                        f"sell={sym},breaches={sorted(existing_breaches.keys())}"
                    ),
                    "existing_breaches": existing_breaches,
                    "projected_breaches": projected_breaches,
                }

    if projected_breaches:
        return {
            "ok": False,
            "reason": f"CONCENTRATION_LIMIT_BREACH:{sorted(projected_breaches.keys())}",
            "existing_breaches": existing_breaches,
            "projected_breaches": projected_breaches,
        }
    return {
        "ok": True,
        "reason": None,
        "existing_breaches": existing_breaches,
        "projected_breaches": {},
    }


def _validate_fundamental_record(sym: str, record: Any) -> Optional[Dict[str, float]]:
    """
    Validate a single ticker's fundamentals record.
    Returns normalized {"roe", "gm", "de", "mcap"} floats if complete and finite,
    or None if missing fields, non-numeric, boolean, NaN, infinite, or invalid domain.
    """
    _ = sym
    if not isinstance(record, dict):
        return None
    normalized: Dict[str, float] = {}
    for field in REQUIRED_FUNDAMENTAL_FIELDS:
        if field not in record:
            return None
        raw = record[field]
        if raw is None or isinstance(raw, bool):
            return None
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return None
        if not math.isfinite(val):
            return None
        normalized[field] = val
    if normalized["mcap"] <= 0.0 or normalized["de"] < 0.0:
        return None
    return normalized


def fetch_yfinance_quality(tickers: List[str], cached: Dict[str, Dict[str, float]]) -> Dict[str, Dict[str, float]]:
    """
    Fetch and strictly validate ROE, GrossMargin, Debt/Equity, and MarketCap from
    Yahoo Finance for the requested candidate tickers ONLY.
    - Cached entries for unrelated tickers outside `tickers` are excluded.
    - Invalid/incomplete/non-finite cached entries are discarded and re-fetched.
    - Invalid Yahoo responses are rejected.
    """
    requested_set = {str(t).strip() for t in tickers if str(t).strip()}
    meta: Dict[str, Dict[str, float]] = {}
    if isinstance(cached, dict):
        for sym, rec in cached.items():
            sym_s = str(sym).strip()
            if sym_s not in requested_set:
                continue
            norm = _validate_fundamental_record(sym_s, rec)
            if norm is not None:
                meta[sym_s] = norm

    missing = [t for t in tickers if str(t).strip() in requested_set and str(t).strip() not in meta]
    for sym in missing:
        sym_s = str(sym).strip()
        try:
            info = yf.Ticker(sym_s).info or {}
            if not isinstance(info, dict):
                continue
            roe = info.get("returnOnEquity")
            gm = info.get("grossMargins")
            de = info.get("debtToEquity")
            mcap = info.get("marketCap")
            if roe is None or gm is None or de is None or mcap is None:
                continue
            if isinstance(de, bool):
                continue
            try:
                de_ratio = float(de) / 100.0
            except (TypeError, ValueError):
                continue
            norm = _validate_fundamental_record(
                sym_s,
                {"roe": roe, "gm": gm, "de": de_ratio, "mcap": mcap},
            )
            if norm is not None:
                meta[sym_s] = norm
        except Exception:
            continue
    return meta


def compute_qc_long6_rankings(
    close_df: pd.DataFrame,
    vol_df: pd.DataFrame,
    quality_meta: Optional[Dict[str, Dict[str, float]]] = None,
) -> Tuple[List[str], List[str], List[str]]:
    """
    Compute QC_US_LONG6 Momentum and Low-Vol rankings from daily close & volume panels.
    Returns (mom_ranked[:20], lowvol_ranked[:20], liquid_candidates).
    """
    liquid_rows = []
    for sym in close_df.columns:
        if sym == "SPY":
            continue
        s = close_df[sym].dropna()
        v = vol_df[sym].dropna() if sym in vol_df.columns else pd.Series(dtype=float)
        if len(s) < 252 or len(v) < 20:
            continue
        px = float(s.iloc[-1])
        if px < 10.0:
            continue
        dv20 = float((s.iloc[-20:] * v.iloc[-20:]).mean())
        if dv20 <= 5_000_000:
            continue
        liquid_rows.append((sym, dv20))

    liquid_rows.sort(key=lambda x: x[1], reverse=True)
    top_liquid = [sym for sym, _ in liquid_rows[:600]]

    mom_rows = []
    lowvol_rows = []
    for sym in top_liquid:
        if quality_meta is not None:
            q = quality_meta.get(sym)
            if not q:
                continue
            if q["roe"] <= 0 or q["gm"] <= 0 or q["de"] < 0 or q["de"] > 3.0 or q["mcap"] <= 500_000_000:
                continue

        s = close_df[sym].dropna()
        p_old = float(s.iloc[-252])
        p_6m = float(s.iloc[-126])
        p_1m = float(s.iloc[-21])
        if p_old <= 0 or p_6m <= 0 or p_1m <= 0:
            continue

        rets_all = s.iloc[-252:].pct_change().dropna()
        rets_60 = s.iloc[-61:].pct_change().dropna()
        if len(rets_all) < 200 or len(rets_60) < 40:
            continue

        vol252 = float(np.std(rets_all)) * np.sqrt(252.0)
        vol60 = float(np.std(rets_60)) * np.sqrt(252.0)
        if vol60 <= 1e-6 or vol252 <= 1e-6:
            continue

        mom_12_1 = (p_1m / p_old) - 1.0
        mom_6_1 = (p_1m / p_6m) - 1.0
        mom_rows.append((sym, mom_12_1 / vol60, mom_6_1 / vol60))

        if quality_meta is None or (quality_meta[sym]["mcap"] > 10_000_000_000 and quality_meta[sym]["de"] <= 2.0):
            lowvol_rows.append((sym, vol252))

    mom_ranked: List[str] = []
    if len(mom_rows) >= TOP_N:
        arr = np.array([[r[1], r[2]] for r in mom_rows], dtype=float)
        comp = 0.5 * _winsorized_z(arr[:, 0]) + 0.5 * _winsorized_z(arr[:, 1])
        ranked_m = sorted(
            [(mom_rows[i][0], float(comp[i])) for i in range(len(mom_rows))],
            key=lambda x: x[1],
            reverse=True,
        )
        mom_ranked = [s for s, _ in ranked_m[:HOLD_BUFFER_N]]

    lowvol_rows.sort(key=lambda x: x[1])
    lowvol_ranked = [s for s, _ in lowvol_rows[:HOLD_BUFFER_N]]
    return mom_ranked, lowvol_ranked, top_liquid


def select_with_buffer(ranked: List[str], held: List[str], top_n: int = TOP_N, buffer_n: int = HOLD_BUFFER_N) -> List[str]:
    """Keep existing holdings inside top `buffer_n`, then fill remaining slots up to `top_n`."""
    buf = set(ranked[:buffer_n])
    kept = [s for s in held if s in buf]
    candidates = [s for s in ranked if s not in kept]
    return (kept + candidates)[:top_n]


def compute_rebalance_orders(
    selected: List[str],
    positions: Dict[str, float],
    prices: Dict[str, float],
    equity: float,
    settled_cash: float,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """
    Compute whole-share sell/trim orders first, then buy orders capped within settled cash buffer.
    Returns (sell_orders, buy_orders).
    """
    if equity <= 0 or not selected:
        return [], []
    target_w = MAX_GROSS_EXPOSURE / len(selected)
    selected_set = set(selected)

    sells: List[Dict[str, Any]] = []
    for sym, qty in positions.items():
        if sym == "SPY" or qty <= 0:
            continue
        px = prices.get(sym, 0.0)
        if px <= 0:
            continue
        if sym not in selected_set:
            sells.append({"symbol": sym, "side": "sell", "quantity": int(qty), "price_hint": px})
        else:
            cur_w = (qty * px) / equity
            if cur_w > target_w + 0.008:
                excess_shares = int((cur_w - target_w) * equity // px)
                if excess_shares > 0:
                    sells.append({"symbol": sym, "side": "sell", "quantity": excess_shares, "price_hint": px})

    if sells:
        return sells, []

    avail_cash = max(0.0, settled_cash - CASH_BUFFER_PCT * equity)
    desired_buys: List[Tuple[str, float, float]] = []
    total_buy_dollars = 0.0
    for sym in selected:
        px = prices.get(sym, 0.0)
        if px <= 0:
            continue
        cur_qty = positions.get(sym, 0.0)
        cur_val = cur_qty * px
        cur_w = cur_val / equity
        if target_w - cur_w > 0.015:
            needed = max(0.0, target_w * equity - cur_val)
            desired_buys.append((sym, px, needed))
            total_buy_dollars += needed

    scale = min(1.0, avail_cash / total_buy_dollars) if total_buy_dollars > 0 else 0.0
    buys: List[Dict[str, Any]] = []
    for sym, px, needed in desired_buys:
        qty = int((needed * scale) // px)
        if qty > 0:
            buys.append({"symbol": sym, "side": "buy", "quantity": qty, "price_hint": px})
    return [], buys


def _download_panels(tickers: List[str], period: str = "400d") -> Tuple[pd.DataFrame, pd.DataFrame]:
    all_syms = sorted(set(tickers + ["SPY"]))
    close_frames = []
    vol_frames = []
    chunk_size = 200
    for i in range(0, len(all_syms), chunk_size):
        chunk = all_syms[i : i + chunk_size]
        raw = yf.download(chunk, period=period, interval="1d", auto_adjust=True, progress=False, threads=False)
        if raw.empty:
            continue
        if isinstance(raw.columns, pd.MultiIndex):
            close_frames.append(raw["Close"])
            vol_frames.append(raw["Volume"])
        else:
            sym = chunk[0]
            close_frames.append(raw[["Close"]].rename(columns={"Close": sym}))
            vol_frames.append(raw[["Volume"]].rename(columns={"Volume": sym}))
    if not close_frames:
        return pd.DataFrame(), pd.DataFrame()
    closes = pd.concat(close_frames, axis=1).loc[:, ~pd.concat(close_frames, axis=1).columns.duplicated()]
    vols = pd.concat(vol_frames, axis=1).loc[:, ~pd.concat(vol_frames, axis=1).columns.duplicated()]
    return closes, vols


TERMINAL_ORDER_STATUSES = {"FILLED", "CANCELED", "CANCELLED", "EXPIRED", "REJECTED"}
OPEN_ORDER_STATUSES = {"NEW", "ACCEPTED", "PENDING_NEW", "PARTIALLY_FILLED", "SUBMITTED", "ACCEPTED_FOR_BIDDING", "PENDING_CANCEL", "PENDING_REPLACE"}
STATE_SCHEMA_VERSION = 2


def _build_client_order_id(rebalance_id: str, symbol: str, side: str, attempt: int) -> str:
    """Deterministic idempotency key tied to rebalance intent (never HHMMSS)."""
    clean_sym = symbol.replace(".", "-")
    cid = f"qc6-{rebalance_id}-{clean_sym}-{side.lower()}-a{int(attempt)}"
    return cid[:48]


def _next_attempt_number(state: Dict[str, Any], rebalance_id: str, symbol: str, side: str) -> int:
    side_up = side.upper()
    sym_up = symbol.replace(".", "-").upper()
    max_att = 0
    for rec in state.get("order_intents", {}).values():
        if (
            rec.get("rebalance_id") == rebalance_id
            and str(rec.get("symbol", "")).replace(".", "-").upper() == sym_up
            and str(rec.get("side", "")).upper() == side_up
        ):
            max_att = max(max_att, int(rec.get("attempt", 1)))
    return max_att + 1


def _fetch_orders_complete(broker: Any, limit: int = 500) -> List[Dict[str, Any]]:
    """
    Retrieve broker order history with explicit completeness AND positive
    authentication proof.

    Requires the broker adapter to implement `get_all_orders_complete(page_size=limit)`
    and return:
    - dict response,
    - `complete is True`,
    - `authenticated is True` (positive proof; missing/false/malformed rejected),
    - no mock marker (`not result.get("mock")`), and
    - list-valued `orders`.

    Never infers completeness or authentication from `get_recent_orders()` (even
    for empty or short lists).
    """
    if hasattr(broker, "api_key") and (not broker.api_key or broker.api_key == "mock"):
        raise RuntimeError(
            "Fail-Closed: Cannot establish complete broker order history in mock or unauthenticated mode."
        )
    if not hasattr(broker, "get_all_orders_complete"):
        raise RuntimeError(
            "Fail-Closed: Broker adapter must implement get_all_orders_complete() with explicit "
            "complete=True and authenticated=True proof; unverified get_recent_orders() fallback is disabled."
        )
    result = broker.get_all_orders_complete(page_size=limit)
    if not isinstance(result, dict):
        raise RuntimeError("Fail-Closed: get_all_orders_complete() returned non-dict payload.")
    if result.get("complete") is not True:
        raise RuntimeError("Fail-Closed: get_all_orders_complete() did not establish complete=True.")
    if result.get("authenticated") is not True:
        raise RuntimeError(
            "Fail-Closed: get_all_orders_complete() did not establish positive proof authenticated=True."
        )
    if result.get("mock") is True or bool(result.get("mock")):
        raise RuntimeError(
            "Fail-Closed: Cannot establish complete broker order history from mock response."
        )
    orders = result.get("orders")
    if not isinstance(orders, list):
        raise RuntimeError("Fail-Closed: get_all_orders_complete() returned non-list orders payload.")
    return list(orders)


def reconcile_order_intents(broker: Any, state: Dict[str, Any]) -> Tuple[set, List[str]]:
    """
    Reconcile all locally tracked non-terminal order intents against Alpaca open & recent orders.
    Returns (unresolved_sym_side_set, unresolved_client_order_ids).
    Raises RuntimeError if broker order state cannot be fetched (fail closed).
    """
    open_orders = broker.get_open_orders()
    recent_orders = _fetch_orders_complete(broker, limit=500)

    by_cid: Dict[str, Dict[str, Any]] = {}
    by_id: Dict[str, Dict[str, Any]] = {}
    for o in list(recent_orders) + list(open_orders):
        oid = str(o.get("id") or "")
        cid = str(o.get("client_order_id") or "")
        norm_status = str(o.get("status") or "UNKNOWN").upper()
        norm_rec = {
            "id": oid,
            "client_order_id": cid,
            "symbol": str(o.get("symbol") or "").replace(".", "-").upper(),
            "side": str(o.get("side") or "").upper(),
            "qty": float(o.get("qty") or 0.0),
            "filled_qty": float(o.get("filled_qty") or 0.0),
            "filled_avg_price": float(o.get("filled_avg_price") or 0.0),
            "status": norm_status,
            "submitted_at": str(o.get("submitted_at") or o.get("created_at") or ""),
        }
        if oid:
            by_id[oid] = norm_rec
        if cid:
            by_cid[cid] = norm_rec

    unresolved_pairs: set = set()
    unresolved_cids: List[str] = []

    # Track ALL broker-side open orders (even if missing from local state after a crash!)
    for o in open_orders:
        sym = str(o.get("symbol") or "").replace(".", "-").upper()
        side = str(o.get("side") or "").upper()
        if sym and side:
            unresolved_pairs.add((sym, side))
            cid = str(o.get("client_order_id") or o.get("id") or "")
            if cid and cid not in unresolved_cids:
                unresolved_cids.append(cid)

    intents = state.setdefault("order_intents", {})
    for cid, rec in list(intents.items()):
        cur_status = str(rec.get("status") or "UNKNOWN").upper()
        if cur_status in TERMINAL_ORDER_STATUSES:
            continue

        matched = by_cid.get(cid) or (by_id.get(str(rec.get("order_id") or "")) if rec.get("order_id") else None)
        if matched is None and hasattr(broker, "get_order_by_client_order_id"):
            matched = broker.get_order_by_client_order_id(cid)
            if matched is not None:
                matched = {
                    **matched,
                    "symbol": str(matched.get("symbol") or "").replace(".", "-").upper(),
                    "side": str(matched.get("side") or "").upper(),
                    "status": str(matched.get("status") or "UNKNOWN").upper(),
                }

        if matched is not None:
            rec["order_id"] = str(matched.get("id") or rec.get("order_id") or "")
            rec["status"] = matched["status"]
            rec["filled_qty"] = float(matched.get("filled_qty") or 0.0)
            rec["avg_fill_price"] = float(matched.get("filled_avg_price") or rec.get("avg_fill_price") or 0.0)
            if matched.get("submitted_at"):
                rec["submitted_at"] = str(matched["submitted_at"])
            if rec["status"] not in TERMINAL_ORDER_STATUSES:
                unresolved_pairs.add((str(rec["symbol"]).replace(".", "-").upper(), str(rec["side"]).upper()))
                if cid not in unresolved_cids:
                    unresolved_cids.append(cid)
        else:
            # Never treat missing broker history as proof that an order never reached Alpaca.
            # Keep INTENDED/missing orders unresolved so NO new orders are submitted until reconciled.
            rec["last_error"] = (
                "NOT_FOUND_AT_BROKER_AFTER_INTENT"
                if cur_status == "INTENDED"
                else "MISSING_FROM_BROKER_HISTORY"
            )
            if cur_status != "INTENDED":
                rec["status"] = "UNKNOWN"
            unresolved_pairs.add((str(rec["symbol"]).replace(".", "-").upper(), str(rec["side"]).upper()))
            if cid not in unresolved_cids:
                unresolved_cids.append(cid)

    return unresolved_pairs, unresolved_cids


def _validate_finite_non_negative(value: Any, context: str) -> float:
    """Fail-closed validation for long-only share quantities."""
    if isinstance(value, bool):
        raise RuntimeError(f"Fail-Closed: Invalid boolean quantity for {context}: {value!r}.")
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise RuntimeError(f"Fail-Closed: Invalid numeric quantity for {context}: {value!r}.") from exc
    if not math.isfinite(num):
        raise RuntimeError(f"Fail-Closed: Non-finite quantity for {context}: {value!r}.")
    if num < 0.0:
        raise RuntimeError(f"Fail-Closed: Negative quantity not allowed for long-only strategy ({context}): {num!r}.")
    return num


def _normalize_positions(positions: Any, label: str = "broker") -> Dict[str, float]:
    """Validate and normalize a position mapping; fail closed on malformed values."""
    if not isinstance(positions, dict):
        raise RuntimeError(f"Fail-Closed: Invalid {label} positions payload (expected dict, got {type(positions).__name__}).")
    out: Dict[str, float] = {}
    for sym, qty in positions.items():
        norm = str(sym or "").replace(".", "-").upper()
        if not norm:
            raise RuntimeError(f"Fail-Closed: Empty symbol key in {label} positions payload.")
        out[norm] = _validate_finite_non_negative(qty, f"{label} position {norm}")
    return out


def reconcile_positions_with_fills(
    state: Dict[str, Any],
    rebalance_id: str,
    positions: Any,
    unresolved_pairs: Optional[set] = None,
    eps: float = 1e-6,
) -> Tuple[Dict[str, float], Dict[str, Dict[str, Any]]]:
    """
    Cross-rebalance reconciliation of broker-reported positions against the
    persisted verified baseline plus ALL unreconciled broker-confirmed fills
    across EVERY rebalance_id (FILLED, PARTIALLY_FILLED, CANCELED/EXPIRED with
    partial fills).

    Explicit baseline advancement rules:
    - Never reset or replace rebalance_baseline_positions merely because
      active_rebalance_id changes (monthly rollover or regime flip).
    - NEVER advance baseline[sym] while ANY order for sym is non-terminal
      (INTENDED, UNKNOWN, NEW, ACCEPTED, PENDING_NEW, PARTIALLY_FILLED,
      PENDING_CANCEL, PENDING_REPLACE, SUBMITTED, etc.) or present in
      unresolved_pairs (broker-side open orders). This prevents premature
      baseline advancement when Alpaca's positions endpoint reflects a fill
      before the orders endpoint reports filled_qty.
    - Validate broker positions, persisted baseline quantities, and intent fill
      quantities for finiteness and non-negativity (fail closed on NaN, ±inf,
      negative, bool, or malformed values).
    - For any symbol with unreconciled confirmed fills, baseline[sym] advances
      ONLY when ALL orders for sym are terminal AND
      abs(broker_qty - expected_qty) <= eps, at which point each contributing
      intent's reconciled_filled_qty is advanced to filled_qty (no double-count).
    - For symbols with ZERO unreconciled fills AND ZERO non-terminal orders,
      baseline[sym] tracks the validated broker snapshot.
    """
    _ = rebalance_id  # Reconciliation intentionally spans ALL rebalance IDs.
    broker_pos = _normalize_positions(positions, label="broker")
    intents = state.get("order_intents", {})
    if not isinstance(intents, dict):
        raise RuntimeError("Fail-Closed: Corrupted order_intents payload (expected dict).")

    # Identify every symbol that currently has a non-terminal / unresolved order
    non_terminal_syms: set = set()
    for pair in (unresolved_pairs or set()):
        if isinstance(pair, (tuple, list)) and len(pair) >= 1:
            p_sym = str(pair[0] or "").replace(".", "-").upper()
            if p_sym:
                non_terminal_syms.add(p_sym)

    # Aggregate ALL unreconciled broker-confirmed cumulative fills across ALL rebalance IDs
    net_fills: Dict[str, float] = {}
    contributing_intents: Dict[str, List[Dict[str, Any]]] = {}
    for cid, rec in intents.items():
        if not isinstance(rec, dict):
            raise RuntimeError(f"Fail-Closed: Corrupted order intent record for {cid!r}.")
        sym = str(rec.get("symbol") or "").replace(".", "-").upper()
        side = str(rec.get("side") or "").upper()
        rec_status = str(rec.get("status") or "UNKNOWN").upper()
        if rec_status not in TERMINAL_ORDER_STATUSES and sym:
            non_terminal_syms.add(sym)
        fq = _validate_finite_non_negative(rec.get("filled_qty", 0.0), f"intent {cid} filled_qty")
        rq = _validate_finite_non_negative(rec.get("reconciled_filled_qty", 0.0), f"intent {cid} reconciled_filled_qty")
        if rq > fq + eps:
            raise RuntimeError(
                f"Fail-Closed: Corrupted intent {cid!r}: reconciled_filled_qty ({rq}) > filled_qty ({fq})."
            )
        pending_fq = fq - rq
        if pending_fq <= eps:
            continue
        if not sym or side not in ("BUY", "SELL"):
            raise RuntimeError(f"Fail-Closed: Invalid symbol/side on unreconciled intent {cid!r}: {sym!r}/{side!r}.")
        delta = pending_fq if side == "BUY" else -pending_fq
        net_fills[sym] = net_fills.get(sym, 0.0) + delta
        contributing_intents.setdefault(sym, []).append(rec)

    baseline_raw = state.get("rebalance_baseline_positions")
    if baseline_raw is None:
        if net_fills or non_terminal_syms:
            # Confirmed unreconciled fills or non-terminal orders exist, but no verified baseline exists:
            # fail closed rather than treating a potentially stale/mid-fill snapshot as baseline.
            discrepancies: Dict[str, Dict[str, Any]] = {
                sym: {
                    "baseline": None,
                    "net_fill": net_fills.get(sym, 0.0),
                    "expected": None,
                    "broker": broker_pos.get(sym, 0.0),
                    "reason": "MISSING_BASELINE_WITH_CONFIRMED_FILLS",
                }
                for sym in sorted(set(net_fills.keys()) | non_terminal_syms)
            }
            return broker_pos, discrepancies
        baseline = dict(broker_pos)
        state["rebalance_baseline_positions"] = baseline
        state["rebalance_baseline_id"] = rebalance_id
    else:
        baseline = _normalize_positions(baseline_raw, label="baseline")

    effective_pos = dict(broker_pos)
    discrepancies = {}

    # Advance baseline ONLY for symbols with zero unreconciled fills AND zero non-terminal orders
    for sym in set(baseline.keys()) | set(broker_pos.keys()):
        if sym not in net_fills and sym not in non_terminal_syms:
            baseline[sym] = broker_pos.get(sym, 0.0)

    # Verify every symbol that has unreconciled fills OR non-terminal orders across ANY rebalance_id
    for sym in sorted(set(net_fills.keys()) | non_terminal_syms):
        base_qty = baseline.get(sym, 0.0)
        net_fill = net_fills.get(sym, 0.0)
        raw_expected_qty = base_qty + net_fill
        if raw_expected_qty < -eps:
            raise RuntimeError(
                f"Fail-Closed: Impossible negative expected position for {sym}: "
                f"baseline ({base_qty}) + net_confirmed_fills ({net_fill}) = {raw_expected_qty}."
            )
        expected_qty = 0.0 if raw_expected_qty < 0.0 else raw_expected_qty
        actual_qty = broker_pos.get(sym, 0.0)
        if abs(actual_qty - expected_qty) > eps:
            discrepancies[sym] = {
                "baseline": base_qty,
                "net_fill": net_fill,
                "expected": expected_qty,
                "broker": actual_qty,
                "non_terminal": sym in non_terminal_syms,
            }
            effective_pos[sym] = expected_qty
        elif sym in non_terminal_syms:
            # Position happens to match expected_qty, but order fill state is still non-terminal:
            # freeze baseline[sym] and reconciled_filled_qty until all orders for sym are terminal.
            pass
        else:
            # All orders for sym are terminal AND broker position matches baseline + cumulative fills.
            baseline[sym] = actual_qty
            for rec in contributing_intents.get(sym, []):
                rec["reconciled_filled_qty"] = float(rec.get("filled_qty") or 0.0)

    state["rebalance_baseline_positions"] = baseline
    state["rebalance_baseline_id"] = rebalance_id
    return effective_pos, discrepancies


_APPROVAL_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{3,63}$")


def _read_legacy_trades_csv(trades_csv_path: str) -> List[Dict[str, str]]:
    """
    Read and strictly validate historical trade records.
    - Rejects missing, zero-byte, headerless, and malformed CSV files.
    - Requires mandatory columns: symbol, side, quantity, order_id.
    - Distinguishes an explicitly verified empty trade history (valid header, 0 rows)
      from a missing, zero-byte, or corrupt artifact.
    - Validates every non-empty row's symbol, side (BUY/SELL), finite positive
      quantity, and non-empty unique order_id.
    """
    if not os.path.exists(trades_csv_path) or not os.path.isfile(trades_csv_path):
        raise RuntimeError(f"Fail-Closed: Legacy trades CSV missing: {trades_csv_path}.")
    if os.path.getsize(trades_csv_path) == 0:
        raise RuntimeError(f"Fail-Closed: Legacy trades CSV is zero-byte/empty: {trades_csv_path}.")
    rows: List[Dict[str, str]] = []
    seen_order_ids: set = set()
    try:
        with open(trades_csv_path, "r", encoding="utf-8", newline="") as f:
            reader = csv.DictReader(f)
            if not reader.fieldnames or all(not (h or "").strip() for h in reader.fieldnames):
                raise RuntimeError(f"Fail-Closed: Legacy trades CSV is headerless: {trades_csv_path}.")
            clean_headers = [h.strip() for h in reader.fieldnames if h is not None]
            required_cols = {"symbol", "side", "quantity", "order_id"}
            missing = required_cols - set(clean_headers)
            if missing:
                raise RuntimeError(f"Fail-Closed: Legacy trades CSV missing required columns: {sorted(missing)}.")
            for row_idx, raw_row in enumerate(reader, start=2):
                if raw_row is None:
                    continue
                # Reject ragged rows with extra columns
                if None in raw_row and raw_row[None]:
                    raise RuntimeError(f"Fail-Closed: Malformed legacy trades CSV row {row_idx}: extra columns.")
                if not any((v or "").strip() for v in raw_row.values()):
                    continue
                row = {k.strip(): (v or "").strip() for k, v in raw_row.items() if k is not None}
                sym = row.get("symbol", "").replace(".", "-").upper()
                side = row.get("side", "").upper()
                qty_str = row.get("quantity", "")
                oid = row.get("order_id", "")
                if not sym:
                    raise RuntimeError(f"Fail-Closed: Legacy trades CSV row {row_idx} missing symbol.")
                if side not in ("BUY", "SELL"):
                    raise RuntimeError(f"Fail-Closed: Legacy trades CSV row {row_idx} invalid side: {side!r}.")
                if not oid:
                    raise RuntimeError(f"Fail-Closed: Legacy trades CSV row {row_idx} missing order_id.")
                if oid in seen_order_ids:
                    raise RuntimeError(f"Fail-Closed: Legacy trades CSV row {row_idx} duplicate order_id: {oid!r}.")
                try:
                    qty = float(qty_str)
                except (TypeError, ValueError) as exc:
                    raise RuntimeError(
                        f"Fail-Closed: Legacy trades CSV row {row_idx} invalid quantity: {qty_str!r}."
                    ) from exc
                if not math.isfinite(qty) or qty <= 0.0:
                    raise RuntimeError(
                        f"Fail-Closed: Legacy trades CSV row {row_idx} non-finite/non-positive quantity: {qty_str!r}."
                    )
                seen_order_ids.add(oid)
                rows.append(row)
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError(f"Fail-Closed: Failed to parse legacy trades CSV ({trades_csv_path}): {exc}") from exc
    return rows


def _needs_legacy_bootstrap(state: Dict[str, Any], trades_csv_path: str) -> bool:
    """
    Determine whether state requires explicit legacy migration/bootstrap.
    Raises RuntimeError immediately if migration_status is PENDING_MANUAL_REVIEW
    so automated runs never silently retry migration or bypass human authorization.
    """
    _ = trades_csv_path
    ver = state.get("schema_version")
    status = state.get("migration_status")
    if ver is not None:
        if isinstance(ver, bool) or not isinstance(ver, int) or ver != STATE_SCHEMA_VERSION:
            raise RuntimeError(f"Fail-Closed: Unsupported/corrupted state schema_version: {ver!r}.")
    if status is not None and status not in ("NOT_REQUIRED", "MIGRATED", "PENDING_MANUAL_REVIEW"):
        raise RuntimeError(f"Fail-Closed: Corrupted migration_status: {status!r}.")
    if status == "PENDING_MANUAL_REVIEW":
        raise RuntimeError(
            "Fail-Closed: State is PENDING_MANUAL_REVIEW. Automatic migration retry and order planning "
            "are blocked until explicit human-authorized recovery via authorize_manual_recovery()."
        )
    if ver == STATE_SCHEMA_VERSION and status in ("NOT_REQUIRED", "MIGRATED"):
        return False
    # Missing schema_version or migration_status -> legacy state requiring explicit bootstrap
    return True


def authorize_manual_recovery(
    state: Dict[str, Any],
    *,
    authorized_by: str,
    approval_ref: str,
    broker: Any,
    trades_csv_path: str,
    now_utc: datetime,
    confirm: bool = False,
) -> Dict[str, Any]:
    """
    Explicit, separately authorized human recovery path to resolve a state in
    PENDING_MANUAL_REVIEW.

    Safety guarantees (enforced here, not left to callers):
    - No caller-supplied `positions` override: always pulls authoritative positions
      directly from the authenticated Alpaca PAPER broker.
    - No caller-supplied `allowed_operators` override: always reads the explicit
      allowlist from `QC_LONG6_RECOVERY_OPERATORS` (empty/invalid fails closed).
    - Explicit confirmation (`confirm=True`) and `_APPROVAL_REF_RE`-validated `approval_ref`.
    - Creates and persists an `IN_PROGRESS` audit entry BEFORE broker auth check,
      position retrieval, order-history retrieval, CSV parsing, or reconciliation.
    - Records `FAILED_PENDING_MANUAL_REVIEW` and preserves `PENDING_MANUAL_REVIEW`
      plus prior `migration_evidence` / `recovery_authorization_history` on any failure.
    - If audit persistence itself fails, raises without claiming the attempt was
      recorded or succeeded.
    """
    if confirm is not True:
        raise RuntimeError("Fail-Closed: Manual recovery requires explicit confirmation (confirm=True).")
    if not isinstance(authorized_by, str) or not authorized_by.strip():
        raise RuntimeError("Fail-Closed: Manual recovery requires non-empty authorized_by.")
    operator = authorized_by.strip()
    env_allow = os.getenv("QC_LONG6_RECOVERY_OPERATORS", "")
    allow_set = {x.strip() for x in env_allow.split(",") if x.strip()}
    if not allow_set or operator not in allow_set:
        raise RuntimeError(
            f"Fail-Closed: Operator {operator!r} is not authorized for manual recovery "
            f"(explicit QC_LONG6_RECOVERY_OPERATORS allowlist required)."
        )
    if not isinstance(approval_ref, str) or not _APPROVAL_REF_RE.match(approval_ref.strip()):
        raise RuntimeError(f"Fail-Closed: Invalid or missing approval_ref: {approval_ref!r}.")
    if state.get("migration_status") != "PENDING_MANUAL_REVIEW":
        raise RuntimeError(
            f"Fail-Closed: authorize_manual_recovery() requires migration_status='PENDING_MANUAL_REVIEW' "
            f"(got {state.get('migration_status')!r})."
        )

    # Persist IN_PROGRESS audit record BEFORE broker auth, position fetch, or reconciliation.
    audit_entry: Dict[str, Any] = {
        "authorized_by": operator,
        "approval_ref": approval_ref.strip(),
        "authorized_at": now_utc.isoformat(),
        "prior_migration_evidence": state.get("migration_evidence"),
        "outcome": "IN_PROGRESS",
    }
    history = list(state.get("recovery_authorization_history") or [])
    history.append(audit_entry)
    state["recovery_authorization_history"] = history
    _save_state(state)

    try:
        # Require authenticated PAPER_ONLY broker access
        if str(getattr(broker, "base_url", "")).rstrip("/") != PAPER_BASE_URL:
            raise RuntimeError(
                f"Fail-Closed: Manual recovery requires PAPER_ONLY broker endpoint "
                f"(got {getattr(broker, 'base_url', None)!r})."
            )
        if hasattr(broker, "api_key") and (not broker.api_key or broker.api_key == "mock"):
            raise RuntimeError("Fail-Closed: Manual recovery rejects unauthenticated or mock broker credentials.")
        if hasattr(broker, "api_secret") and (not broker.api_secret or broker.api_secret == "mock"):
            raise RuntimeError("Fail-Closed: Manual recovery rejects missing or mock broker secret.")
        if not hasattr(broker, "is_connected") or broker.is_connected() is not True:
            raise RuntimeError("Fail-Closed: Manual recovery requires authenticated connected Alpaca Paper broker.")

        auth_positions = broker.get_positions()
        result = bootstrap_legacy_state(state, broker, auth_positions, trades_csv_path, now_utc)
    except Exception as exc:
        audit_entry["outcome"] = "FAILED_PENDING_MANUAL_REVIEW"
        audit_entry["failure_reason"] = str(exc)
        state["migration_status"] = "PENDING_MANUAL_REVIEW"
        _save_state(state)
        raise
    audit_entry["outcome"] = "MIGRATED"
    _save_state(state)
    return result


def bootstrap_legacy_state(
    state: Dict[str, Any],
    broker: Any,
    positions: Any,
    trades_csv_path: str,
    now_utc: datetime,
    eps: float = 1e-6,
) -> Dict[str, Any]:
    """
    Explicit, idempotent, fail-closed migration from legacy QC_US_LONG6 state
    (no schema_version / order_intents / baseline) to STATE_SCHEMA_VERSION = 2.

    Safety invariants:
    - Never infer that a historical SUBMITTED CSV row was filled.
    - Never infer that an absent broker order was never submitted or filled.
    - Never establish a baseline if any open order exists, any legacy trade is
      missing from broker history or non-terminal, any sell-fill total makes
      expected position negative, or broker positions disagree with cumulative
      broker-confirmed fills.
    - On any failure, preserve the original state fields and persist auditable
      migration_evidence with migration_status = "PENDING_MANUAL_REVIEW", then
      raise RuntimeError so NO orders are planned or submitted.
    """
    if not isinstance(state, dict):
        raise RuntimeError("Fail-Closed: Corrupted legacy state (expected dict).")

    broker_pos = _normalize_positions(positions, label="broker")
    open_orders = list(broker.get_open_orders())
    recent_orders = _fetch_orders_complete(broker, limit=500)
    legacy_trades = _read_legacy_trades_csv(trades_csv_path)

    # Preserve original snapshot once on first bootstrap attempt for audit trail
    existing_ev = state.get("migration_evidence") if isinstance(state.get("migration_evidence"), dict) else {}
    original_snapshot = existing_ev.get("original_state_snapshot")
    if original_snapshot is None:
        original_snapshot = {
            k: v for k, v in state.items()
            if k not in ("migration_evidence", "migration_status", "schema_version")
        }

    def _fail_bootstrap(reason: str, details: Dict[str, Any]) -> None:
        state["migration_status"] = "PENDING_MANUAL_REVIEW"
        state["migration_evidence"] = {
            "attempted_at": now_utc.isoformat(),
            "reason": reason,
            "details": details,
            "legacy_trades_count": len(legacy_trades),
            "open_orders_count": len(open_orders),
            "recent_orders_count": len(recent_orders),
            "broker_positions": broker_pos,
            "original_state_snapshot": original_snapshot,
            "recovery_action_required": (
                "Explicitly reconcile historical Alpaca orders and positions, resolve any open or "
                "missing orders, and re-run migration before resuming automated order submission."
            ),
        }
        _save_state(state)
        raise RuntimeError(f"Fail-Closed: Legacy state migration blocked ({reason}). Manual recovery required.")

    # 1. Fail closed if any broker open order exists during bootstrap
    if open_orders:
        _fail_bootstrap(
            "OPEN_ORDERS_PRESENT_AT_BOOTSTRAP",
            {
                "open_order_ids": [str(o.get("id") or o.get("client_order_id") or "") for o in open_orders],
            },
        )

    by_id: Dict[str, Dict[str, Any]] = {}
    for o in recent_orders:
        oid = str(o.get("id") or "")
        if oid:
            by_id[oid] = o

    # 2. Verify every legacy trade row against authoritative broker history
    migrated_intents: Dict[str, Dict[str, Any]] = {}
    missing_order_ids: List[str] = []
    non_terminal_order_ids: List[str] = []
    mismatched_orders: List[Dict[str, Any]] = []
    verified_broker_ids: set = set()

    for row in legacy_trades:
        oid = row.get("order_id", "")
        sym = row.get("symbol", "").replace(".", "-").upper()
        side = row.get("side", "").upper()
        if not oid:
            _fail_bootstrap("LEGACY_TRADE_MISSING_ORDER_ID", {"row": row})
        if not sym or side not in ("BUY", "SELL"):
            _fail_bootstrap("LEGACY_TRADE_INVALID_SYMBOL_OR_SIDE", {"row": row})
        matched = by_id.get(oid)
        if matched is None:
            missing_order_ids.append(oid)
            continue
        b_sym = str(matched.get("symbol") or "").replace(".", "-").upper()
        b_side = str(matched.get("side") or "").upper()
        b_status = str(matched.get("status") or "UNKNOWN").upper()
        if b_sym != sym or b_side != side:
            mismatched_orders.append({"order_id": oid, "csv": (sym, side), "broker": (b_sym, b_side)})
            continue
        if b_status not in TERMINAL_ORDER_STATUSES:
            non_terminal_order_ids.append(oid)
            continue
        fq = _validate_finite_non_negative(matched.get("filled_qty", 0.0), f"legacy order {oid} filled_qty")
        intended = _validate_finite_non_negative(matched.get("qty", row.get("quantity", 0)), f"legacy order {oid} qty")
        avg_px = _validate_finite_non_negative(matched.get("filled_avg_price", 0.0), f"legacy order {oid} avg_fill_price")
        cid = str(matched.get("client_order_id") or f"legacy-{oid}")
        migrated_intents[cid] = {
            "rebalance_id": "legacy-migrated",
            "client_order_id": cid,
            "order_id": oid,
            "symbol": b_sym,
            "side": b_side,
            "intended_qty": int(round(intended)),
            "filled_qty": fq,
            "reconciled_filled_qty": fq,
            "avg_fill_price": avg_px,
            "attempt": 1,
            "submitted_at": str(matched.get("submitted_at") or row.get("timestamp") or now_utc.isoformat()),
            "status": b_status,
            "last_error": None,
            "migrated": True,
        }
        verified_broker_ids.add(oid)

    if missing_order_ids:
        _fail_bootstrap("LEGACY_ORDER_MISSING_FROM_BROKER_HISTORY", {"missing_order_ids": missing_order_ids})
    if mismatched_orders:
        _fail_bootstrap("LEGACY_ORDER_METADATA_MISMATCH", {"mismatched_orders": mismatched_orders})
    if non_terminal_order_ids:
        _fail_bootstrap("LEGACY_ORDER_NON_TERMINAL", {"non_terminal_order_ids": non_terminal_order_ids})

    # Include any additional terminal broker recent orders not present in local CSV
    for oid, o in by_id.items():
        if oid in verified_broker_ids:
            continue
        b_status = str(o.get("status") or "UNKNOWN").upper()
        if b_status not in TERMINAL_ORDER_STATUSES:
            _fail_bootstrap("UNTRACKED_BROKER_ORDER_NON_TERMINAL", {"order_id": oid, "status": b_status})
        fq = _validate_finite_non_negative(o.get("filled_qty", 0.0), f"broker order {oid} filled_qty")
        if fq <= eps:
            continue
        b_sym = str(o.get("symbol") or "").replace(".", "-").upper()
        b_side = str(o.get("side") or "").upper()
        if not b_sym or b_side not in ("BUY", "SELL"):
            _fail_bootstrap("UNTRACKED_BROKER_ORDER_INVALID_METADATA", {"order_id": oid})
        intended = _validate_finite_non_negative(o.get("qty", fq), f"broker order {oid} qty")
        avg_px = _validate_finite_non_negative(o.get("filled_avg_price", 0.0), f"broker order {oid} avg_fill_price")
        cid = str(o.get("client_order_id") or f"legacy-{oid}")
        migrated_intents[cid] = {
            "rebalance_id": "legacy-migrated",
            "client_order_id": cid,
            "order_id": oid,
            "symbol": b_sym,
            "side": b_side,
            "intended_qty": int(round(intended)),
            "filled_qty": fq,
            "reconciled_filled_qty": fq,
            "avg_fill_price": avg_px,
            "attempt": 1,
            "submitted_at": str(o.get("submitted_at") or now_utc.isoformat()),
            "status": b_status,
            "last_error": None,
            "migrated": True,
        }

    # 3. Reconcile cumulative broker-confirmed fills from zero baseline against broker positions
    net_fills: Dict[str, float] = {}
    for rec in migrated_intents.values():
        fq = float(rec["filled_qty"])
        if fq <= eps:
            continue
        sym = rec["symbol"]
        delta = fq if rec["side"] == "BUY" else -fq
        net_fills[sym] = net_fills.get(sym, 0.0) + delta

    position_mismatches: Dict[str, Dict[str, float]] = {}
    for sym in sorted(set(net_fills.keys()) | set(broker_pos.keys())):
        raw_expected = net_fills.get(sym, 0.0)
        if raw_expected < -eps:
            _fail_bootstrap(
                "NEGATIVE_EXPECTED_POSITION_FROM_SELL_FILLS",
                {"symbol": sym, "baseline": 0.0, "net_confirmed_fills": raw_expected, "broker": broker_pos.get(sym, 0.0)},
            )
        expected = 0.0 if raw_expected < 0.0 else raw_expected
        actual = broker_pos.get(sym, 0.0)
        if abs(actual - expected) > eps:
            position_mismatches[sym] = {"expected": expected, "broker": actual, "net_fill": raw_expected}

    if position_mismatches:
        _fail_bootstrap("LEGACY_POSITION_MISMATCH", {"position_mismatches": position_mismatches})

    # 4. Migration succeeded with full evidence: establish verified baseline and schema v2
    state["order_intents"] = migrated_intents
    state["rebalance_baseline_positions"] = dict(broker_pos)
    state["rebalance_baseline_id"] = state.get("active_rebalance_id") or "legacy-migrated"
    state["schema_version"] = STATE_SCHEMA_VERSION
    state["migration_status"] = "MIGRATED"
    state["migration_evidence"] = {
        "migrated_at": now_utc.isoformat(),
        "legacy_trades_count": len(legacy_trades),
        "reconciled_orders_count": len(migrated_intents),
        "verified_baseline_positions": dict(broker_pos),
    }
    _save_state(state)
    return state


def _load_state() -> Dict[str, Any]:
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r", encoding="utf-8") as f:
                st = json.load(f)
        except Exception as exc:
            raise RuntimeError(f"Fail-Closed: Corrupted state JSON ({STATE_FILE}): {exc}") from exc
        if not isinstance(st, dict):
            raise RuntimeError(f"Fail-Closed: Corrupted state JSON ({STATE_FILE}): expected object.")
        st.setdefault("active_rebalance_id", None)
        st.setdefault("order_intents", {})
        st.setdefault("rebalance_baseline_id", None)
        st.setdefault("rebalance_baseline_positions", None)
        return st
    return {
        "schema_version": STATE_SCHEMA_VERSION,
        "migration_status": "NOT_REQUIRED",
        "strategy_id": "QC_US_LONG6_ALPACA_PAPER",
        "last_rebal_ym": None,
        "last_session_date": None,
        "risk_off": False,
        "rebal_pending": False,
        "active_rebalance_id": None,
        "order_intents": {},
        "rebalance_baseline_id": None,
        "rebalance_baseline_positions": None,
        "mom_ranked": [],
        "lowvol_ranked": [],
        "fundamentals_ym": None,
        "fundamentals_cache": {},
        "hwm": 0.0,
    }


def _save_state(state: Dict[str, Any]) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp_path = f"{STATE_FILE}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp_path, STATE_FILE)


def _append_csv(path: str, fieldnames: List[str], row: Dict[str, Any]) -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    exists = os.path.exists(path)
    with open(path, "a", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        if not exists:
            writer.writeheader()
        writer.writerow(row)


def run_cycle(
    dry_run: bool = False,
    skip_fundamentals: bool = False,
    *,
    broker: Optional[Any] = None,
    executor: Optional[Any] = None,
    closes_override: Optional[pd.DataFrame] = None,
    vols_override: Optional[pd.DataFrame] = None,
    universe_override: Optional[List[str]] = None,
    now_utc_override: Optional[datetime] = None,
) -> Dict[str, Any]:
    load_dotenv()
    api_key = os.getenv("PAPER_API_KEY") or os.getenv("ALPACA_API_KEY") or os.getenv("ALPACA_KEY") or ""
    api_secret = os.getenv("PAPER_API_SECRET") or os.getenv("ALPACA_SECRET_KEY") or os.getenv("ALPACA_SECRET") or ""

    if broker is None:
        broker = AlpacaBrokerAdapter(api_key=api_key, api_secret=api_secret, base_url=PAPER_BASE_URL)
    if executor is None:
        executor = AlpacaExecutionAdapter(api_key=api_key, api_secret=api_secret, base_url=PAPER_BASE_URL, paper_only=True)

    # Mandatory PAPER_ONLY endpoint enforcement
    if str(getattr(broker, "base_url", "")).rstrip("/") != PAPER_BASE_URL:
        raise RuntimeError(f"Fail-Closed: PAPER_ONLY broker endpoint required (got {getattr(broker, 'base_url', None)!r}).")
    if str(getattr(executor, "base_url", "")).rstrip("/") != PAPER_BASE_URL:
        raise RuntimeError(f"Fail-Closed: PAPER_ONLY executor endpoint required (got {getattr(executor, 'base_url', None)!r}).")

    connected = broker.is_connected() if (broker is not None and (api_key and api_key != "mock" or hasattr(broker, "_is_mock_test"))) else False
    if not dry_run and not connected:
        raise RuntimeError("Fail-Closed: Alpaca Paper authentication failed (401/unreachable). Update PAPER_API_KEY/PAPER_API_SECRET.")

    if connected:
        acct = broker.get_account_details()
        equity = float(acct["equity"])
        settled_cash = float(acct["cash"])
        positions = _normalize_positions(broker.get_positions(), label="broker")
    else:
        equity = 100000.0
        settled_cash = 100000.0
        positions = {}

    state = _load_state()
    now_utc = now_utc_override or datetime.now(timezone.utc)
    cur_ym = f"{now_utc.year:04d}-{now_utc.month:02d}"
    session_date = now_utc.strftime("%Y-%m-%d")

    # Step -1: Always enforce PENDING_MANUAL_REVIEW boundary even on dry_run or disconnected runs.
    if state.get("migration_status") == "PENDING_MANUAL_REVIEW":
        raise RuntimeError(
            "Fail-Closed: State is PENDING_MANUAL_REVIEW. Automatic migration retry and order planning "
            "are blocked until explicit human-authorized recovery via authorize_manual_recovery()."
        )
    needs_bootstrap = _needs_legacy_bootstrap(state, TRADES_CSV)
    if connected and not dry_run and needs_bootstrap:
        bootstrap_legacy_state(state, broker, positions, TRADES_CSV, now_utc)
    elif not dry_run and needs_bootstrap:
        raise RuntimeError("Fail-Closed: Legacy state migration requires connected Alpaca Paper broker.")

    # Step 0: Reconcile all open & locally pending orders from broker BEFORE planning new orders.
    unresolved_pairs: set = set()
    unresolved_cids: List[str] = []
    if connected:
        unresolved_pairs, unresolved_cids = reconcile_order_intents(broker, state)
        if not dry_run:
            _save_state(state)

    tickers = universe_override if universe_override is not None else load_active_us_universe()
    if closes_override is not None and vols_override is not None:
        closes, vols = closes_override, vols_override
    else:
        closes, vols = _download_panels(tickers)
    if closes.empty or "SPY" not in closes.columns:
        raise RuntimeError("Fail-Closed: Failed to download US equity panels from yfinance.")

    valid_syms = sum(1 for t in tickers if t in closes.columns and not closes[t].dropna().empty)
    coverage = valid_syms / len(tickers) if tickers else 0.0
    if coverage < 0.85:
        raise RuntimeError(f"Fail-Closed: Universe coverage {coverage:.1%} < 85% ({valid_syms}/{len(tickers)}).")

    new_risk_off = evaluate_spy_regime(closes["SPY"], prev_risk_off=bool(state.get("risk_off", False)))
    if new_risk_off != state.get("risk_off", False):
        state["risk_off"] = new_risk_off
        state["rebal_pending"] = True
        state["active_rebalance_id"] = f"{cur_ym}-{'LV' if new_risk_off else 'MOM'}-flip-{session_date}"

    need_refresh = (
        state.get("last_rebal_ym") != cur_ym
        or not (state.get("lowvol_ranked") if state.get("risk_off") else state.get("mom_ranked"))
        or bool(state.get("last_fundamentals_gate_failure"))
        or bool(state.get("last_ranking_gate_failure"))
    )
    if need_refresh:
        # Pre-rank price momentum/low-vol without fundamentals first to bound Yahoo .info queries
        pre_mom, pre_lv, _ = compute_qc_long6_rankings(closes, vols, quality_meta=None)
        if skip_fundamentals:
            quality_meta = None
        else:
            if state.get("fundamentals_ym") != cur_ym:
                state["fundamentals_cache"] = {}
                state["fundamentals_ym"] = cur_ym
            candidates = list(dict.fromkeys(pre_mom + pre_lv + list(positions.keys())))
            candidate_set = {str(s).strip() for s in candidates if str(s).strip()}
            fetched_meta = fetch_yfinance_quality(candidates, state.get("fundamentals_cache", {}))
            valid_meta: Dict[str, Dict[str, float]] = {}
            for sym, rec in (fetched_meta.items() if isinstance(fetched_meta, dict) else []):
                sym_s = str(sym).strip()
                if sym_s not in candidate_set:
                    continue
                norm = _validate_fundamental_record(sym_s, rec)
                if norm is not None:
                    valid_meta[sym_s] = norm
            state["fundamentals_cache"] = valid_meta
            # Fail-closed quality gate: require MIN_VALID_FUNDAMENTALS valid records
            # belonging to the CURRENT candidate universe; never retain/trade stale rankings.
            if len(valid_meta) < MIN_VALID_FUNDAMENTALS:
                reason = (
                    f"INSUFFICIENT_VALID_FUNDAMENTALS: {len(valid_meta)} valid current-candidate "
                    f"records < {MIN_VALID_FUNDAMENTALS} required"
                )
                state["last_fundamentals_gate_failure"] = {
                    "timestamp": now_utc.isoformat(),
                    "session_date": session_date,
                    "valid_count": len(valid_meta),
                    "required_count": MIN_VALID_FUNDAMENTALS,
                    "reason": reason,
                }
                # Clear stale rankings so a failed fresh gate can never trade prior rankings.
                state["mom_ranked"] = []
                state["lowvol_ranked"] = []
                state["rebal_pending"] = True
                if not dry_run:
                    _save_state(state)
                raise RuntimeError(f"Fail-Closed: {reason}. Order planning and submission blocked.")
            state["last_fundamentals_gate_failure"] = None
            quality_meta = valid_meta

        mom_ranked, lowvol_ranked, _ = compute_qc_long6_rankings(closes, vols, quality_meta=quality_meta)
        # Never retain stale rankings when fresh ranking computation returns an empty result.
        state["mom_ranked"] = list(mom_ranked)
        state["lowvol_ranked"] = list(lowvol_ranked)
        active_mode = "LOWVOL" if state.get("risk_off") else "MOM"
        active_fresh_ranked = state["lowvol_ranked"] if state.get("risk_off") else state["mom_ranked"]
        if not active_fresh_ranked:
            reason = f"EMPTY_FRESH_RANKING: active regime {active_mode} produced 0 eligible symbols"
            state["last_ranking_gate_failure"] = {
                "timestamp": now_utc.isoformat(),
                "session_date": session_date,
                "mode": active_mode,
                "mom_count": len(state["mom_ranked"]),
                "lowvol_count": len(state["lowvol_ranked"]),
                "reason": reason,
            }
            state["rebal_pending"] = True
            if not dry_run:
                _save_state(state)
            raise RuntimeError(f"Fail-Closed: {reason}. Order planning and submission blocked.")
        state["last_ranking_gate_failure"] = None
        state["last_rebal_ym"] = cur_ym
        state["rebal_pending"] = True
        state["active_rebalance_id"] = f"{cur_ym}-{'LV' if state.get('risk_off') else 'MOM'}"

    mode = "LOWVOL" if state.get("risk_off") else "MOM"
    rebal_id = state.get("active_rebalance_id") or f"{cur_ym}-{mode}"
    state["active_rebalance_id"] = rebal_id

    # Reconcile cumulative broker-confirmed fills against the broker position snapshot.
    # If any confirmed fill disagrees with broker positions (stale snapshot lag or
    # contradictory share count), defer ALL new orders and keep rebal_pending=True.
    effective_positions, position_discrepancies = (
        reconcile_positions_with_fills(state, rebal_id, positions, unresolved_pairs=unresolved_pairs)
        if connected
        else (_normalize_positions(positions), {})
    )
    if connected and not dry_run:
        _save_state(state)

    # Strict regime selection: NEVER substitute mom_ranked for missing lowvol_ranked.
    ranked = state["lowvol_ranked"] if state.get("risk_off") else state["mom_ranked"]
    if not ranked:
        reason = f"EMPTY_ACTIVE_RANKING: active regime {mode} has no valid ranking"
        state["last_ranking_gate_failure"] = {
            "timestamp": now_utc.isoformat(),
            "session_date": session_date,
            "mode": mode,
            "mom_count": len(state.get("mom_ranked") or []),
            "lowvol_count": len(state.get("lowvol_ranked") or []),
            "reason": reason,
        }
        state["rebal_pending"] = True
        if not dry_run:
            _save_state(state)
        raise RuntimeError(f"Fail-Closed: {reason}. Order planning and submission blocked.")
    # Never silently exclude SPY holdings: reject any nonzero SPY position explicitly.
    if float(effective_positions.get("SPY", 0.0) or 0.0) > 0.0:
        reason = f"CONCENTRATION_GATE_FAILED: UNEXPECTED_SPY_POSITION:{effective_positions['SPY']}"
        state["last_concentration_gate_failure"] = {
            "timestamp": now_utc.isoformat(),
            "session_date": session_date,
            "max_weight_pct": MAX_POSITION_WEIGHT_PCT,
            "existing_breaches": {},
            "projected_breaches": {},
            "reason": reason,
        }
        state["rebal_pending"] = True
        if not dry_run:
            _save_state(state)
        raise RuntimeError(f"Fail-Closed: {reason}. Order planning and submission blocked.")
    held = [s for s, q in effective_positions.items() if q > 0]
    selected = select_with_buffer(ranked, held)
    if selected and not held:
        state["rebal_pending"] = True

    # Hard price-freshness gate for EVERY selected and held ticker PLUS SPY (macro regime sensor)
    required_price_syms = sorted(set(selected + held + ["SPY"]))
    prices, price_failures = validate_fresh_prices(
        required_price_syms,
        closes,
        now_utc,
        max_staleness_sessions=MAX_PRICE_STALENESS_SESSIONS,
    )
    if price_failures:
        reason = f"PRICE_FRESHNESS_GATE_FAILED: {len(price_failures)} symbol(s) failed validation"
        state["last_price_gate_failure"] = {
            "timestamp": now_utc.isoformat(),
            "session_date": session_date,
            "max_staleness_sessions": MAX_PRICE_STALENESS_SESSIONS,
            "failures": price_failures,
            "reason": reason,
        }
        state["rebal_pending"] = True
        if not dry_run:
            _save_state(state)
        raise RuntimeError(f"Fail-Closed: {reason}: {price_failures}. Order planning and submission blocked.")
    state["last_price_gate_failure"] = None

    sells, buys = compute_rebalance_orders(selected, effective_positions, prices, equity, settled_cash) if state.get("rebal_pending") else ([], [])

    # Conservative account-wide unresolved-order policy:
    # If ANY locally tracked or broker-reported order remains unresolved (including
    # INTENDED, UNKNOWN, NEW, ACCEPTED, PENDING_NEW, PARTIALLY_FILLED, PENDING_CANCEL,
    # PENDING_REPLACE, SUBMITTED, or any unrecognized non-terminal status), OR if
    # broker positions disagree with confirmed fills, defer ALL new orders (both
    # buys and sells) during this cycle.
    if unresolved_cids or unresolved_pairs or position_discrepancies:
        planned_sells = []
        planned_buys = []
    else:
        planned_sells = list(sells)
        planned_buys = list(buys)

    # Hard per-symbol concentration gate (checked independently of equal-weight targets/tolerances)
    conc_check = check_concentration_limits(
        effective_positions,
        prices,
        equity,
        planned_sells + planned_buys,
        max_weight_pct=MAX_POSITION_WEIGHT_PCT,
    )
    if not conc_check["ok"]:
        reason = f"CONCENTRATION_GATE_FAILED: {conc_check['reason']}"
        state["last_concentration_gate_failure"] = {
            "timestamp": now_utc.isoformat(),
            "session_date": session_date,
            "max_weight_pct": MAX_POSITION_WEIGHT_PCT,
            "existing_breaches": conc_check["existing_breaches"],
            "projected_breaches": conc_check["projected_breaches"],
            "reason": reason,
        }
        state["rebal_pending"] = True
        if not dry_run:
            _save_state(state)
        raise RuntimeError(f"Fail-Closed: {reason}. Order submission blocked.")
    state["last_concentration_gate_failure"] = None

    executed_orders = []
    failed_orders = []
    if not dry_run and (planned_sells or planned_buys):
        intents = state.setdefault("order_intents", {})
        orders_to_send: List[Dict[str, Any]] = []
        for order in planned_sells + planned_buys:
            sym_norm = order["symbol"].replace(".", "-").upper()
            side_up = order["side"].upper()
            # Reuse unsubmitted INTENDED client_order_id for crash recovery; otherwise increment attempt after terminal
            reuse_cid = None
            for existing_cid, existing_rec in intents.items():
                if (
                    existing_rec.get("rebalance_id") == rebal_id
                    and str(existing_rec.get("symbol", "")).replace(".", "-").upper() == sym_norm
                    and str(existing_rec.get("side", "")).upper() == side_up
                    and str(existing_rec.get("status", "")).upper() == "INTENDED"
                ):
                    reuse_cid = existing_cid
                    break
            if reuse_cid is not None:
                cid = reuse_cid
                attempt = int(intents[cid].get("attempt", 1))
            else:
                attempt = _next_attempt_number(state, rebal_id, order["symbol"], order["side"])
                cid = _build_client_order_id(rebal_id, order["symbol"], order["side"], attempt)
                intents[cid] = {
                    "rebalance_id": rebal_id,
                    "client_order_id": cid,
                    "order_id": "",
                    "symbol": sym_norm,
                    "side": side_up,
                    "intended_qty": int(order["quantity"]),
                    "filled_qty": 0.0,
                    "reconciled_filled_qty": 0.0,
                    "avg_fill_price": 0.0,
                    "attempt": attempt,
                    "submitted_at": now_utc.isoformat(),
                    "status": "INTENDED",
                    "last_error": None,
                }
            orders_to_send.append({**order, "client_order_id": cid})

        # Write-ahead persist INTENDED order records BEFORE hitting Alpaca POST /v2/orders
        _save_state(state)

        for order_with_id in orders_to_send:
            cid = order_with_id["client_order_id"]
            res = executor.submit_order(order_with_id)
            status = str(res.get("status") or "UNKNOWN").upper()
            if status == "DUPLICATE_CLIENT_ORDER_ID" and hasattr(broker, "get_order_by_client_order_id"):
                existing = broker.get_order_by_client_order_id(cid)
                if existing is not None:
                    status = str(existing.get("status") or "UNKNOWN").upper()
                    res = {
                        "status": status,
                        "order_id": existing.get("id", ""),
                        "filled_quantity": existing.get("filled_qty", 0.0),
                        "fill_price": existing.get("filled_avg_price", 0.0),
                    }
            rec = {**order_with_id, **res}
            executed_orders.append(rec)

            # Update durable intent record — NEVER infer FILLED from HTTP 200/201 submission!
            intent = intents[cid]
            intent["order_id"] = str(res.get("order_id") or intent.get("order_id") or "")
            intent["status"] = status
            if status in ("FILLED", "PARTIALLY_FILLED"):
                if "filled_quantity" in res and res.get("filled_quantity") is not None:
                    raw_fq = _validate_finite_non_negative(res.get("filled_quantity"), f"submit {cid} filled_quantity")
                    if status == "FILLED" and raw_fq <= 0.0 and int(intent.get("intended_qty", 0)) > 0:
                        raise RuntimeError(
                            f"Fail-Closed: Terminal FILLED response for {cid} missing positive filled_quantity."
                        )
                    intent["filled_qty"] = max(float(intent.get("filled_qty") or 0.0), raw_fq)
                elif status == "FILLED" and int(intent.get("intended_qty", 0)) > 0:
                    raise RuntimeError(
                        f"Fail-Closed: Terminal FILLED response for {cid} missing filled_quantity."
                    )
                if res.get("fill_price") is not None:
                    raw_px = _validate_finite_non_negative(res.get("fill_price"), f"submit {cid} fill_price")
                    if raw_px > 0.0:
                        intent["avg_fill_price"] = raw_px
            if res.get("error"):
                intent["last_error"] = str(res["error"])
            if status not in TERMINAL_ORDER_STATUSES:
                unresolved_pairs.add((intent["symbol"], intent["side"]))
                if cid not in unresolved_cids:
                    unresolved_cids.append(cid)
            if status not in ("SUBMITTED", "NEW", "ACCEPTED", "PENDING_NEW", "PARTIALLY_FILLED", "FILLED"):
                failed_orders.append(rec)

            _append_csv(
                TRADES_CSV,
                ["timestamp", "session_date", "mode", "symbol", "side", "quantity", "price_hint", "status", "order_id"],
                {
                    "timestamp": now_utc.strftime("%Y-%m-%d %H:%M:%S"),
                    "session_date": session_date,
                    "mode": mode,
                    "symbol": order_with_id["symbol"],
                    "side": order_with_id["side"],
                    "quantity": order_with_id["quantity"],
                    "price_hint": round(order_with_id["price_hint"], 4),
                    "status": status,
                    "order_id": res.get("order_id", ""),
                },
            )
            # Persist immediately after each order so crash mid-loop never loses order IDs
            _save_state(state)

    # Clear rebal_pending ONLY when:
    # 1. zero unresolved broker/local orders remain,
    # 2. zero position-vs-fill discrepancies exist,
    # 3. target portfolio verified against confirmed broker positions (no sells/buys), and
    # 4. zero failed orders in this cycle.
    if not dry_run:
        if unresolved_cids or position_discrepancies or sells or buys or failed_orders:
            state["rebal_pending"] = True
        else:
            state["rebal_pending"] = False

    hwm = max(float(state.get("hwm", 0.0)), equity)
    dd_pct = ((equity / hwm) - 1.0) * 100.0 if hwm > 0 else 0.0
    if not dry_run:
        state["hwm"] = hwm
        state["last_session_date"] = session_date
        _save_state(state)

        _append_csv(
            EQUITY_LOG_CSV,
            ["timestamp", "session_date", "mode", "equity", "cash", "hwm", "drawdown_pct", "positions_count", "selected_top10", "orders_count"],
            {
                "timestamp": now_utc.strftime("%Y-%m-%d %H:%M:%S"),
                "session_date": session_date,
                "mode": mode,
                "equity": round(equity, 2),
                "cash": round(settled_cash, 2),
                "hwm": round(hwm, 2),
                "drawdown_pct": round(dd_pct, 2),
                "positions_count": len(held),
                "selected_top10": "|".join(selected),
                "orders_count": len(sells) + len(buys),
            },
        )

    summary = {
        "status": "DRY_RUN" if dry_run else ("PARTIAL_FAILURE" if failed_orders else "EXECUTED"),
        "connected_alpaca": connected,
        "universe_coverage": round(coverage, 4),
        "mode": mode,
        "equity": equity,
        "settled_cash": settled_cash,
        "selected": selected,
        "planned_sells": len(sells),
        "planned_buys": len(buys),
        "executed_orders": executed_orders,
        "failed_orders": len(failed_orders),
    }

    webhook = os.getenv("DISCORD_WEBHOOK_URL")
    if webhook:
        notifier = QuantNotifier(discord_webhook_url=webhook)
        alert_line = f"\n• **⚠️ Failed Orders:** `{len(failed_orders)}` (rebalance kept pending)" if failed_orders else ""
        msg = (
            f"**[US QC_US_LONG6 Alpaca Paper]** `{summary['status']}` ({session_date})\n"
            f"• **Alpaca Connected:** `{connected}` | **Mode:** `{mode}` | **Coverage:** `{coverage:.1%}`\n"
            f"• **Equity:** `${equity:,.2f}` | **Cash:** `${settled_cash:,.2f}` | **DD:** `{dd_pct:.2f}%`\n"
            f"• **Top 10 Selected:** `{', '.join(selected) if selected else 'None'}`\n"
            f"• **Orders:** `{len(sells)} sells / {len(buys)} buys`{alert_line}"
        )
        summary["discord_sent"] = notifier.send_discord_message(msg)
    else:
        summary["discord_sent"] = False

    print(json.dumps(summary, indent=2))
    if failed_orders:
        raise RuntimeError(f"Fail-Closed: {len(failed_orders)} Alpaca order(s) failed to submit.")
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Run QC_US_LONG6 on Alpaca Paper")
    parser.add_argument("--dry-run", action="store_true", help="Compute signals without submitting orders or logging state")
    args = parser.parse_args()
    # Production CLI intentionally provides NO bypass for the fundamentals quality gate.
    run_cycle(dry_run=args.dry_run)


if __name__ == "__main__":
    main()
