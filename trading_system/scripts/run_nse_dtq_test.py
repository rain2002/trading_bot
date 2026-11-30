"""
Protocol DTQ1: Delivery-Volume Entry Filter Test Runner
=====================================================
Pre-registered single-run evaluation of DTQ = 20d mean(DELIV_PCT) / 250d median(DELIV_PCT)
as an entry-only filter on Fixed S2 (90 / 150 / 1.0) over 2009-01-01 to 2022-12-31
(with 2013-2022 replication cross-check). Strictly never reads > 2022-12-31.
"""

import os
import sys
import json
import math
import hashlib
from typing import Any, Dict, List, Optional, Set, Tuple

import numpy as np
import pandas as pd

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

import trading_system.app.data.corporate_actions as ca_mod
import trading_system.scripts.run_phase5_nse_whole_market_gate_a as p5
from trading_system.app.validation.gate_evaluator import GateEvaluator
from trading_system.app.validation.trial_logger import log_trial

DATA_DIR = os.path.join(PROJECT_ROOT, "trading_system", "data")
DOCS_DIR = os.path.join(PROJECT_ROOT, "trading_system", "docs")

DTQ_PROTOCOL_PATH = os.path.join(DOCS_DIR, "NSE_DTQ1_PROTOCOL.md")
DTQ_PROTOCOL_SHA_PATH = os.path.join(DOCS_DIR, "NSE_DTQ1_PROTOCOL.sha256")
DELIVERY_PARQUET = os.path.join(DATA_DIR, "nse_delivery_panel_v1.parquet")
DELIVERY_SHA_PATH = os.path.join(DATA_DIR, "nse_delivery_panel_v1.sha256")
PANEL_SHA_PATH = os.path.join(DATA_DIR, "nse_panel_v2.sha256")
CA_V2_CSV = os.path.join(DATA_DIR, "nse_corporate_actions_v2.csv")
RESULTS_JSON = os.path.join(DATA_DIR, "nse_dtq_results.json")

EXPECTED_DTQ_PROTOCOL_SHA = "1121654083adfd55ea5e6ffc712a93c3c309e1c4022a27080633acc8c6421a23"
EXPECTED_DELIVERY_SHA = "4d1fa710d4d3863ea19f4cafb1260f293b0879c9ab421fe265e3c68b97892dd6"
EXPECTED_PANEL_SHA = "d2806b81342339edcd6debf60a8dfcac7042ab7b9f630db1795b925cb68a2156"

MAX_ALLOWED_DATE = "2022-12-31"
TARGET_YEARS = [2015, 2018, 2019, 2022]


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_all_seals() -> Dict[str, str]:
    raw_proto = open(DTQ_PROTOCOL_PATH, "rb").read().replace(b"\r\n", b"\n")
    proto_sha = hashlib.sha256(raw_proto).hexdigest()
    seal_proto = open(DTQ_PROTOCOL_SHA_PATH, "r", encoding="utf-8").read().strip()
    if proto_sha != EXPECTED_DTQ_PROTOCOL_SHA or proto_sha != seal_proto:
        raise ValueError(f"DTQ1 Protocol SHA mismatch: {proto_sha} != {EXPECTED_DTQ_PROTOCOL_SHA}")

    deliv_sha = sha256_file(DELIVERY_PARQUET)
    seal_deliv = open(DELIVERY_SHA_PATH, "r", encoding="utf-8").readline().strip().split()[0]
    if deliv_sha != EXPECTED_DELIVERY_SHA or deliv_sha != seal_deliv:
        raise ValueError(f"Delivery Panel SHA mismatch: {deliv_sha} != {EXPECTED_DELIVERY_SHA}")

    panel_sha = open(PANEL_SHA_PATH, "r", encoding="utf-8").readline().strip().split()[0]
    if panel_sha != EXPECTED_PANEL_SHA:
        raise ValueError(f"Price Panel SHA mismatch: {panel_sha} != {EXPECTED_PANEL_SHA}")

    return {"protocol_sha256": proto_sha, "delivery_sha256": deliv_sha, "panel_sha256": panel_sha}


def compute_dtq_signal(deliv_df: pd.DataFrame) -> pd.DataFrame:
    """
    DTQ_{i,t} = mean(DELIV_PCT over last 20 sessions) / median(DELIV_PCT over last 250 sessions).
    Strict NaN rule:
      - Any NaN in the 20-day window -> NaN (min_periods=20).
      - Fewer than 200 valid values in the 250-day window -> NaN (min_periods=200).
      - Zero fill, zero carry-forward.
    """
    roll20_mean = deliv_df.rolling(20, min_periods=20).mean()
    roll250_med = deliv_df.rolling(250, min_periods=200).median()
    return roll20_mean / roll250_med.replace(0.0, np.nan)


def simulate_s2_dtq(
    close_df: pd.DataFrame,
    open_df: pd.DataFrame,
    turnover_df: pd.DataFrame,
    bench_df: pd.DataFrame,
    mult_df: pd.DataFrame,
    adj_close: pd.DataFrame,
    med_turnover: pd.DataFrame,
    seasoning: pd.DataFrame,
    exit_sma_150: pd.DataFrame,
    dtq_df: Optional[pd.DataFrame],
    sim_start: str,
    sim_end: str,
    dtq_threshold: Optional[float] = None,
    random_block_prob: Optional[float] = None,
    rng: Optional[np.random.Generator] = None,
    buy_friction_bps: float = p5.BUY_FRICTION_BPS_BASE,
    sell_friction_bps: float = p5.SELL_FRICTION_BPS_BASE,
    dp_fee_rupees: float = p5.FLAT_DP_FEE_BASE,
    blocked_entries: Optional[Set[Tuple[str, str]]] = None,
    mom_cache: Optional[Dict[Tuple[pd.Timestamp, str], Optional[float]]] = None,
) -> Dict[str, Any]:
    """
    Fixed S2 (90 / 150 / 1.0) simulation with optional DTQ entry filter or random entry blocker.
    Strictly enforces sim_end <= MAX_ALLOWED_DATE (2022-12-31) so holdout is never touched.
    """
    if sim_end > MAX_ALLOWED_DATE:
        raise ValueError(f"HOLDOUT VIOLATION: sim_end {sim_end} exceeds {MAX_ALLOWED_DATE}")

    dates = close_df.loc[sim_start:sim_end].index
    if len(dates) < 20:
        raise ValueError(f"Insufficient trading days in [{sim_start}, {sim_end}]")

    bench_close = bench_df["close"].loc[dates]
    bench_sma200 = bench_df["sma200"].loc[dates]

    df_d = pd.DataFrame({"date": dates}, index=dates)
    df_d["month"] = df_d["date"].dt.to_period("M")
    rebalance_dates = set(df_d.groupby("month")["date"].max())

    cash = p5.INITIAL_CAPITAL
    hwm_true = p5.INITIAL_CAPITAL
    hwm_ladder = p5.INITIAL_CAPITAL
    holdings: Dict[str, Dict[str, Any]] = {}
    equity_curve: List[float] = []
    trade_log: List[Dict[str, Any]] = []

    in_tier4_defense = False
    cooling_off_counter = 0
    recovery_streak = 0
    recovery_stage = 0
    recovery_stage_days = 0
    daily_cash_yield = (1.0 + p5.CASH_YIELD_PA) ** (1.0 / 252.0) - 1.0

    total_candidates = 0
    valid_dtq_candidates = 0
    blocked_candidates = 0

    for i, current_date in enumerate(dates):
        for sym in list(holdings.keys()):
            if sym in mult_df.columns:
                mult = mult_df.loc[current_date, sym]
                if mult > 1.0001 or mult < 0.9999:
                    holdings[sym]["shares"] *= mult
                    holdings[sym]["fill_price"] /= mult
                    holdings[sym]["peak_price"] /= mult

        current_close = close_df.loc[current_date]
        portfolio_stock_value = 0.0
        for sym, pos in holdings.items():
            price = current_close.get(sym, np.nan)
            if not math.isnan(price) and price > 0.0:
                pos["current_price"] = price
                if price > pos["peak_price"]:
                    pos["peak_price"] = price
                portfolio_stock_value += pos["shares"] * price
            else:
                portfolio_stock_value += pos["shares"] * pos.get("current_price", pos["fill_price"])

        total_equity = cash + portfolio_stock_value
        if total_equity > hwm_true:
            hwm_true = total_equity
        if not in_tier4_defense and total_equity > hwm_ladder:
            hwm_ladder = total_equity

        current_dd = (total_equity - hwm_ladder) / hwm_ladder if hwm_ladder > 0 else 0.0
        b_c = bench_close.iloc[i]
        b_s = bench_sma200.iloc[i]
        macro_bullish = True if math.isnan(b_s) else (b_c >= b_s)

        if in_tier4_defense:
            if cooling_off_counter > 0:
                cooling_off_counter -= 1
            elif macro_bullish:
                recovery_streak += 1
                if recovery_streak >= 3:
                    in_tier4_defense = False
                    hwm_ladder = total_equity
                    recovery_stage = 1
                    recovery_stage_days = 0
            else:
                recovery_streak = 0

        if not in_tier4_defense:
            if recovery_stage == 1:
                recovery_stage_days += 1
                if recovery_stage_days > 20:
                    recovery_stage = 2
                    recovery_stage_days = 0
            elif recovery_stage == 2:
                recovery_stage_days += 1
                if recovery_stage_days > 20:
                    recovery_stage = 0
                    recovery_stage_days = 0

        effective_exposure_cap = 1.0
        if not macro_bullish:
            effective_exposure_cap = 0.25

        if current_dd <= -0.15 and not in_tier4_defense:
            in_tier4_defense = True
            cooling_off_counter = 20
            recovery_streak = 0
            effective_exposure_cap = 0.0
        elif current_dd <= -0.10:
            effective_exposure_cap = min(effective_exposure_cap, 0.25)
        elif current_dd <= -0.05:
            effective_exposure_cap = min(effective_exposure_cap, 0.60)

        if in_tier4_defense:
            effective_exposure_cap = 0.0
        elif recovery_stage == 1:
            effective_exposure_cap = min(effective_exposure_cap, 0.25)
        elif recovery_stage == 2:
            effective_exposure_cap = min(effective_exposure_cap, 0.50)

        cash *= (1.0 + daily_cash_yield)
        equity_curve.append(total_equity)

        if i == len(dates) - 1:
            break

        next_date = dates[i + 1]
        next_open = open_df.loc[next_date]

        exits_to_execute: List[Tuple[str, str]] = []
        if effective_exposure_cap == 0.0 and len(holdings) > 0:
            for sym in list(holdings.keys()):
                exits_to_execute.append((sym, "TIER4_LIQUIDATION"))
        else:
            prev_date = dates[i - 1] if i > 0 else current_date
            prev_close = close_df.loc[prev_date]
            for sym, pos in list(holdings.items()):
                c_p = current_close.get(sym, np.nan)
                p_p = prev_close.get(sym, np.nan)
                is_circuit = False
                if not (math.isnan(c_p) or math.isnan(p_p) or p_p <= 0.0):
                    if abs((c_p - p_p) / p_p) >= 0.1950:
                        is_circuit = True

                curr_p = pos.get("current_price", pos["fill_price"])
                fill_p = pos["fill_price"]
                peak_p = pos["peak_price"]

                if (curr_p - fill_p) / fill_p <= -0.12:
                    if not is_circuit:
                        exits_to_execute.append((sym, "HARD_STOP_12"))
                    continue

                peak_gain = (peak_p - fill_p) / fill_p
                dd_from_peak = (curr_p - peak_p) / peak_p
                trail_hit = False
                if peak_gain >= 1.00 and dd_from_peak <= -0.25:
                    trail_hit = True
                elif peak_gain >= 0.50 and dd_from_peak <= -0.20:
                    trail_hit = True
                elif peak_gain >= 0.25 and dd_from_peak <= -0.15:
                    trail_hit = True

                if trail_hit:
                    if not is_circuit:
                        exits_to_execute.append((sym, "PROFIT_TRAIL_STOP"))
                    continue

                sym_sma = exit_sma_150.loc[current_date, sym] if sym in exit_sma_150.columns else np.nan
                adj_c = adj_close.loc[current_date, sym]
                if not math.isnan(sym_sma) and adj_c < sym_sma:
                    if not is_circuit:
                        exits_to_execute.append((sym, "TREND_EXIT_150SMA"))
                    continue

        for sym, reason in exits_to_execute:
            if sym not in holdings:
                continue
            fill_open = next_open.get(sym, np.nan)
            if math.isnan(fill_open) or fill_open <= 0.0:
                fill_open = holdings[sym]["current_price"]

            eff_sell_price = fill_open * (1.0 - sell_friction_bps / 10000.0)
            gross_proceeds = holdings[sym]["shares"] * eff_sell_price
            net_proceeds = max(0.0, gross_proceeds - dp_fee_rupees)
            cash += net_proceeds

            ret_pct = (eff_sell_price - holdings[sym]["fill_price"]) / max(holdings[sym]["fill_price"], 1e-4)
            trade_log.append({
                "symbol": sym,
                "entry_date": holdings[sym]["entry_date"],
                "exit_date": str(next_date.date()),
                "return_pct": ret_pct,
                "reason": reason,
            })
            del holdings[sym]

        if (current_date in rebalance_dates) and (not in_tier4_defense) and (effective_exposure_cap > 0.05):
            available_slots = p5.CORE_SLOTS - len(holdings)
            if available_slots > 0:
                turnover_60d = med_turnover.loc[current_date]
                p_c = current_close
                p_season = seasoning.loc[current_date]
                prev_d = dates[i - 1] if i > 0 else current_date
                p_prev = close_df.loc[prev_d]
                pct_chg_day = ((p_c - p_prev) / p_prev.replace(0.0, np.nan)).abs()

                eligible_mask = (
                    (turnover_60d >= p5.MIN_MEDIAN_TURNOVER) &
                    (p_c >= p5.MIN_SHARE_PRICE) &
                    (p_season >= p5.MIN_SEASONING_DAYS) &
                    (pct_chg_day < 0.1950) &
                    (~close_df.columns.isin(list(holdings.keys())))
                )
                eligible_syms = close_df.columns[eligible_mask].tolist()

                if eligible_syms:
                    scores_dict = {}
                    window_slice = None
                    for s in eligible_syms:
                        if mom_cache is not None and (current_date, s) in mom_cache:
                            blended = mom_cache[(current_date, s)]
                        else:
                            if window_slice is None:
                                window_slice = adj_close.loc[:current_date].iloc[-(180 + 20):]
                            p_arr = window_slice[s].dropna().values
                            blended = None
                            if len(p_arr) >= 180:
                                s90 = p5.calc_vectorized_momentum(p_arr, 90)[-1]
                                s180 = p5.calc_vectorized_momentum(p_arr, 180)[-1]
                                if not (math.isnan(s90) or math.isnan(s180)):
                                    blended = 0.60 * s90 + 0.40 * s180
                            if mom_cache is not None:
                                mom_cache[(current_date, s)] = blended
                        if blended is not None and blended > 0.15:
                            scores_dict[s] = blended

                    sorted_candidates = sorted(scores_dict.items(), key=lambda x: x[1], reverse=True)
                    if blocked_entries:
                        next_d_str = str(next_date.date())
                        sorted_candidates = [(s, sc) for s, sc in sorted_candidates if (s, next_d_str) not in blocked_entries]

                    # Apply DTQ or Random Entry Filter strictly on entry candidates at t (for t+1 open)
                    if dtq_threshold is not None and dtq_df is not None:
                        dtq_row = dtq_df.loc[current_date]
                        filtered_candidates = []
                        for s, sc in sorted_candidates:
                            total_candidates += 1
                            val = dtq_row.get(s, np.nan)
                            if not math.isnan(val):
                                valid_dtq_candidates += 1
                                if val >= dtq_threshold:
                                    filtered_candidates.append((s, sc))
                                else:
                                    blocked_candidates += 1
                            else:
                                blocked_candidates += 1
                        sorted_candidates = filtered_candidates
                    elif random_block_prob is not None and rng is not None:
                        filtered_candidates = []
                        for s, sc in sorted_candidates:
                            total_candidates += 1
                            if rng.random() >= random_block_prob:
                                filtered_candidates.append((s, sc))
                            else:
                                blocked_candidates += 1
                        sorted_candidates = filtered_candidates

                    picks = [s for s, _ in sorted_candidates[:available_slots]]

                    target_equity_exposure = total_equity * effective_exposure_cap
                    current_invested = sum(pos["shares"] * pos.get("current_price", pos["fill_price"]) for pos in holdings.values())
                    allocatable_cash = max(0.0, min(cash, target_equity_exposure - current_invested))

                    if allocatable_cash > 1000.0 and picks:
                        target_per_slot = min(allocatable_cash / len(picks), total_equity * p5.MAX_ALLOC_PER_STOCK)
                        for sym in picks:
                            open_p = next_open.get(sym, np.nan)
                            if math.isnan(open_p) or open_p <= 0.0:
                                open_p = current_close.get(sym, np.nan)
                            if math.isnan(open_p) or open_p <= 0.0:
                                continue

                            eff_buy_price = open_p * (1.0 + buy_friction_bps / 10000.0)
                            shares = math.floor(target_per_slot / eff_buy_price)
                            if shares > 0 and cash >= (shares * eff_buy_price):
                                cash -= shares * eff_buy_price
                                holdings[sym] = {
                                    "shares": shares,
                                    "fill_price": eff_buy_price,
                                    "peak_price": eff_buy_price,
                                    "entry_date": str(next_date.date()),
                                    "current_price": eff_buy_price,
                                }

    eq_series = pd.Series(equity_curve, index=dates)
    years = max((dates[-1] - dates[0]).days / 365.25, 0.1)
    cagr = (eq_series.iloc[-1] / eq_series.iloc[0]) ** (1.0 / years) - 1.0
    daily_ret = eq_series.pct_change().dropna()
    mean_d = daily_ret.mean()
    std_d = daily_ret.std()
    sharpe = (mean_d / std_d * math.sqrt(252.0)) if std_d > 1e-6 else 0.0
    cummax = eq_series.cummax()
    max_dd = float(((eq_series - cummax) / cummax).min())

    # Annual returns for 2015, 2018, 2019, 2022
    yr_rets: Dict[int, float] = {}
    for yr in TARGET_YEARS:
        sub = eq_series[eq_series.index.year == yr]
        if len(sub) > 1:
            yr_rets[yr] = round(float((sub.iloc[-1] / sub.iloc[0] - 1.0) * 100.0), 2)

    comb_4yr = 1.0
    for yr in TARGET_YEARS:
        comb_4yr *= (1.0 + yr_rets.get(yr, 0.0) / 100.0)
    comb_4yr_pct = round((comb_4yr - 1.0) * 100.0, 2)

    return {
        "cagr_pct": round(float(cagr * 100.0), 2),
        "sharpe_ratio": round(float(sharpe), 4),
        "max_drawdown_pct": round(float(max_dd * 100.0), 2),
        "skewness": round(float(daily_ret.skew()) if len(daily_ret) > 10 else 0.0, 2),
        "kurtosis": round(float(daily_ret.kurtosis() + 3.0) if len(daily_ret) > 10 else 3.0, 2),
        "n_obs": len(daily_ret),
        "total_trades": len(trade_log),
        "total_candidates": total_candidates,
        "valid_dtq_candidates": valid_dtq_candidates,
        "blocked_candidates": blocked_candidates,
        "block_share": round(blocked_candidates / max(total_candidates, 1), 4),
        "valid_signal_share": round(valid_dtq_candidates / max(total_candidates, 1), 4),
        "target_years_pct": yr_rets,
        "combined_4yr_pct": comb_4yr_pct,
        "trade_log": trade_log,
        "equity_curve": eq_series,
    }


def main():
    print("=" * 85)
    print("PROTOCOL DTQ1: DELIVERY-VOLUME ENTRY FILTER FOR FIXED S2")
    print("=" * 85)

    seals = verify_all_seals()
    print(f"  Protocol SHA-256 : {seals['protocol_sha256']}")
    print(f"  Delivery SHA-256 : {seals['delivery_sha256']}")
    print(f"  Panel V2 SHA-256 : {seals['panel_sha256']}")

    ca_mod.CORPORATE_ACTIONS_CSV = CA_V2_CSV
    ca_mod._ACTIONS_CACHE = None
    close_df, open_df, turnover_df, bench_df, _ = p5.load_all_data()

    # Strictly slice <= MAX_ALLOWED_DATE (2022-12-31) so holdout is never touched
    close_df = close_df.loc[:MAX_ALLOWED_DATE]
    open_df = open_df.loc[:MAX_ALLOWED_DATE]
    turnover_df = turnover_df.loc[:MAX_ALLOWED_DATE]
    bench_df = bench_df.loc[:MAX_ALLOWED_DATE]

    deliv_df = pd.read_parquet(DELIVERY_PARQUET).loc[:MAX_ALLOWED_DATE, close_df.columns]
    dtq_df = compute_dtq_signal(deliv_df)

    mult_df, adj_factors = ca_mod.build_verified_split_adjustment_matrix(close_df, csv_path=CA_V2_CSV)
    adj_close = close_df * adj_factors
    med_turnover = turnover_df.rolling(60, min_periods=5).median()
    seasoning = (close_df.notna() & (close_df > 0.0)).cumsum()
    exit_sma_150 = adj_close.rolling(150, min_periods=112).mean()
    mom_cache: Dict[Tuple[pd.Timestamp, str], Optional[float]] = {}

    # 1. Replication cross-check on 2013-2022
    rep_13_22 = simulate_s2_dtq(
        close_df, open_df, turnover_df, bench_df, mult_df, adj_close, med_turnover, seasoning, exit_sma_150,
        None, "2013-01-01", "2022-12-31", dtq_threshold=None, mom_cache=mom_cache
    )
    print(f"\n  Replication Check (Fixed S2 2013-2022): CAGR={rep_13_22['cagr_pct']}% (ref=14.85%), Sh={rep_13_22['sharpe_ratio']:.2f}, MaxDD={rep_13_22['max_drawdown_pct']}%")
    if abs(rep_13_22["cagr_pct"] - 14.85) > 0.5:
        raise RuntimeError(f"REPLICATION MISMATCH: {rep_13_22['cagr_pct']}% vs 14.85% (>0.5pp). Stopping before T1.")

    # 2. Primary 2009-2022 runs (Baseline, T1, T2 at 1x and 2x costs)
    sim_args = (close_df, open_df, turnover_df, bench_df, mult_df, adj_close, med_turnover, seasoning, exit_sma_150)
    base_1x = simulate_s2_dtq(*sim_args, dtq_df, "2009-01-01", "2022-12-31", dtq_threshold=None, mom_cache=mom_cache)
    t1_1x = simulate_s2_dtq(*sim_args, dtq_df, "2009-01-01", "2022-12-31", dtq_threshold=1.00, mom_cache=mom_cache)
    t2_1x = simulate_s2_dtq(*sim_args, dtq_df, "2009-01-01", "2022-12-31", dtq_threshold=1.10, mom_cache=mom_cache)

    base_2x = simulate_s2_dtq(
        *sim_args, dtq_df, "2009-01-01", "2022-12-31", dtq_threshold=None,
        buy_friction_bps=p5.BUY_FRICTION_BPS_STRESSED, sell_friction_bps=p5.SELL_FRICTION_BPS_STRESSED, dp_fee_rupees=p5.FLAT_DP_FEE_STRESSED,
        mom_cache=mom_cache,
    )
    t1_2x = simulate_s2_dtq(
        *sim_args, dtq_df, "2009-01-01", "2022-12-31", dtq_threshold=1.00,
        buy_friction_bps=p5.BUY_FRICTION_BPS_STRESSED, sell_friction_bps=p5.SELL_FRICTION_BPS_STRESSED, dp_fee_rupees=p5.FLAT_DP_FEE_STRESSED,
        mom_cache=mom_cache,
    )

    # Also 2013-2022 comparison
    t1_13_22 = simulate_s2_dtq(*sim_args, dtq_df, "2013-01-01", "2022-12-31", dtq_threshold=1.00, mom_cache=mom_cache)
    t2_13_22 = simulate_s2_dtq(*sim_args, dtq_df, "2013-01-01", "2022-12-31", dtq_threshold=1.10, mom_cache=mom_cache)

    # 3. D5 Top-5 trades removed from both Baseline and T1
    base_top5 = {(t["symbol"], t["entry_date"]) for t in sorted(base_1x["trade_log"], key=lambda x: x["return_pct"], reverse=True)[:5]}
    t1_top5 = {(t["symbol"], t["entry_date"]) for t in sorted(t1_1x["trade_log"], key=lambda x: x["return_pct"], reverse=True)[:5]}
    base_no5 = simulate_s2_dtq(*sim_args, dtq_df, "2009-01-01", "2022-12-31", dtq_threshold=None, blocked_entries=base_top5, mom_cache=mom_cache)
    t1_no5 = simulate_s2_dtq(*sim_args, dtq_df, "2009-01-01", "2022-12-31", dtq_threshold=1.00, blocked_entries=t1_top5, mom_cache=mom_cache)

    # 4. D7 Random-filter control (500 iterations, seed 20261129, exact T1 block share)
    print(f"\n  Running 500 Random-Filter Controls (block_prob={t1_1x['block_share']:.4f}, seed=20261129)...")
    rng = np.random.default_rng(20261129)
    rand_sharpes: List[float] = []
    for k in range(500):
        r_rnd = simulate_s2_dtq(
            *sim_args, None, "2009-01-01", "2022-12-31",
            random_block_prob=t1_1x["block_share"], rng=rng, mom_cache=mom_cache,
        )
        rand_sharpes.append(r_rnd["sharpe_ratio"])
    p95_rand = float(np.percentile(rand_sharpes, 95))
    med_rand = float(np.median(rand_sharpes))

    # 5. Evaluate D1-D7
    years_not_worse = sum(1 for y in TARGET_YEARS if t1_1x["target_years_pct"][y] >= base_1x["target_years_pct"][y] - 1e-6)
    comb_diff = round(t1_1x["combined_4yr_pct"] - base_1x["combined_4yr_pct"], 2)

    checks = {
        "D1_Sharpe": {"passed": bool(t1_1x["sharpe_ratio"] >= base_1x["sharpe_ratio"] + 0.10), "val": f"{t1_1x['sharpe_ratio']:.4f} vs {base_1x['sharpe_ratio'] + 0.10:.4f}"},
        "D2_Weak_Years": {"passed": bool(comb_diff >= 3.0 and years_not_worse >= 3), "val": f"comb_diff={comb_diff:+.2f}pp, years_not_worse={years_not_worse}/4"},
        "D3_Max_Drawdown": {"passed": bool(t1_1x["max_drawdown_pct"] >= base_1x["max_drawdown_pct"]), "val": f"{t1_1x['max_drawdown_pct']}% vs {base_1x['max_drawdown_pct']}%"},
        "D4_2x_Costs": {"passed": bool(t1_2x["sharpe_ratio"] >= base_2x["sharpe_ratio"] + 0.05), "val": f"{t1_2x['sharpe_ratio']:.4f} vs {base_2x['sharpe_ratio'] + 0.05:.4f}"},
        "D5_Top5_Removed": {"passed": bool(t1_no5["sharpe_ratio"] > base_no5["sharpe_ratio"]), "val": f"{t1_no5['sharpe_ratio']:.4f} vs {base_no5['sharpe_ratio']:.4f}"},
        "D6_Block_And_Valid_Share": {"passed": bool(0.15 <= t1_1x["block_share"] <= 0.70 and t1_1x["valid_signal_share"] >= 0.95), "val": f"block={t1_1x['block_share']*100:.1f}%, valid={t1_1x['valid_signal_share']*100:.1f}%"},
        "D7_Random_Control": {"passed": bool(t1_1x["sharpe_ratio"] > p95_rand), "val": f"{t1_1x['sharpe_ratio']:.4f} > p95={p95_rand:.4f}"},
    }
    all_passed = all(c["passed"] for c in checks.values())

    # Cumulative trial count at run time (+2 trials: T1, T2)
    trial_df = pd.read_csv(p5.TRIAL_LOG_PATH)
    n_cum = len(trial_df) + 2  # honest cumulative count
    dsr_t1 = GateEvaluator.compute_deflated_sharpe(
        sharpe=t1_1x["sharpe_ratio"], num_trials=n_cum, num_observations=t1_1x["n_obs"],
        skewness=t1_1x["skewness"], kurtosis=t1_1x["kurtosis"], var_sharpe=0.15, annualized=True,
    )

    commit_hash = p5.get_git_commit_hash()[:7]
    def strip_heavy(d):
        return {k: v for k, v in d.items() if k not in ("trade_log", "equity_curve")}

    out = {
        "code_commit": commit_hash,
        "protocol_sha256": seals["protocol_sha256"],
        "delivery_panel_sha256": seals["delivery_sha256"],
        "price_panel_sha256": seals["panel_sha256"],
        "cumulative_n": n_cum,
        "t1_dsr": round(dsr_t1, 4),
        "period_2009_2022": {
            "baseline_1x": strip_heavy(base_1x),
            "t1_dtq100_1x": strip_heavy(t1_1x),
            "t2_dtq110_1x": strip_heavy(t2_1x),
            "baseline_2x": strip_heavy(base_2x),
            "t1_dtq100_2x": strip_heavy(t1_2x),
            "baseline_top5_removed": strip_heavy(base_no5),
            "t1_top5_removed": strip_heavy(t1_no5),
            "random_control_500": {"median_sharpe": round(med_rand, 4), "p95_sharpe": round(p95_rand, 4)},
        },
        "period_2013_2022": {
            "baseline_1x": strip_heavy(rep_13_22),
            "t1_dtq100_1x": strip_heavy(t1_13_22),
            "t2_dtq110_1x": strip_heavy(t2_13_22),
        },
        "checks_d1_d7": checks,
        "all_d1_d7_passed": all_passed,
    }
    with open(RESULTS_JSON, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2)

    # Log T1 and T2 to trial_log.csv
    log_trial(
        commit_hash=commit_hash, script="run_nse_dtq_test.py", universe="NSE_PANEL_V2_DTQ1",
        kelly_fraction=0.08, lookback_days=90, cagr_pct=t1_1x["cagr_pct"],
        max_drawdown_pct=t1_1x["max_drawdown_pct"], sharpe_ratio=round(t1_1x["sharpe_ratio"], 2),
        is_holdout_opened=False,
        notes=f"DTQ1 T1 (DTQ>=1.00, 2009-2022, N={n_cum-1}, DSR={dsr_t1:.4f}, ProtoSHA={seals['protocol_sha256'][:12]})",
    )
    log_trial(
        commit_hash=commit_hash, script="run_nse_dtq_test.py", universe="NSE_PANEL_V2_DTQ1",
        kelly_fraction=0.08, lookback_days=90, cagr_pct=t2_1x["cagr_pct"],
        max_drawdown_pct=t2_1x["max_drawdown_pct"], sharpe_ratio=round(t2_1x["sharpe_ratio"], 2),
        is_holdout_opened=False,
        notes=f"DTQ1 T2 Sensitivity (DTQ>=1.10, 2009-2022, N={n_cum}, ProtoSHA={seals['protocol_sha256'][:12]})",
    )

    print("\n--- DTQ1 CHECKS (D1-D7) ---")
    for k, v in checks.items():
        print(f"  {k:26s}: {'PASS' if v['passed'] else 'FAIL'} ({v['val']})")
    print(f"  VERDICT: {'PASS (Start Zero-Capital Shadow)' if all_passed else 'FAIL (Archive DTQ)'}")


if __name__ == "__main__":
    main()
