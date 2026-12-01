"""
Protocol HG1: Fund-Level Hedge Overlay Runner
=============================================
Verifies US1_HG1_PROTOCOL.sha256 before running. Strictly never reads > 2022-12-31.
Tests 50% (H1) and 75% (H2) equity ETF cuts during Nifty stress (Nifty < 200-SMA
AND 20d vol > 1.5x 250d median; clears after 5 consecutive non-stress sessions)
against static India Core C0. Evaluates G1-G7, writes hg1_results.json, logs H1/H2.
"""

import os
import sys
import json
import math
import hashlib
from typing import Any, Dict, List

import numpy as np
import pandas as pd

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from trading_system.app.validation.gate_evaluator import GateEvaluator
from trading_system.app.validation.trial_logger import log_trial
from trading_system.scripts.run_phase1_etf_gate_a import (
    CASH_YIELD_ANNUAL,
    EXCH_TURNOVER_FEE,
    FLAT_DP_FEE,
    INITIAL_CAPITAL,
    SLIPPAGE_BPS,
    STAMP_DUTY_BUY,
    STT_EQUITY_SELL,
    TER_ANNUAL,
    load_in_sample_dataset,
)
from trading_system.scripts.run_phase5_nse_whole_market_gate_a import get_git_commit_hash

DATA_DIR = os.path.join(PROJECT_ROOT, "trading_system", "data")
DOCS_DIR = os.path.join(PROJECT_ROOT, "trading_system", "docs")

PROTOCOL_PATH = os.path.join(DOCS_DIR, "US1_HG1_PROTOCOL.md")
PROTOCOL_SHA_PATH = os.path.join(DOCS_DIR, "US1_HG1_PROTOCOL.sha256")
TRIAL_LOG_PATH = os.path.join(DATA_DIR, "trial_log.csv")
RESULTS_JSON = os.path.join(DATA_DIR, "hg1_results.json")

EXPECTED_PROTOCOL_SHA = "490e39329caf6abf00d4951fc236dcbaad952d3824ab3f63f3168b133a2c7c2d"
MAX_ALLOWED_DATE = "2022-12-31"
EQUITY_SLEEVES = ["NIFTY", "MIDCAP", "MON100"]


def verify_seal() -> str:
    raw = open(PROTOCOL_PATH, "rb").read().replace(b"\r\n", b"\n")
    p_sha = hashlib.sha256(raw).hexdigest()
    p_seal = open(PROTOCOL_SHA_PATH, "r", encoding="utf-8").read().strip()
    if p_sha != EXPECTED_PROTOCOL_SHA or p_sha != p_seal:
        raise ValueError(f"Protocol SHA mismatch: {p_sha} != {EXPECTED_PROTOCOL_SHA}")
    return p_sha


def compute_stress_series(nifty_close: pd.Series) -> pd.Series:
    """
    Stress ON when Nifty < 200-SMA AND 20d vol > 1.5x 250d median vol.
    Stress OFF when either condition clears for 5 consecutive sessions.
    """
    sma200 = nifty_close.rolling(200, min_periods=200).mean()
    vol20 = nifty_close.pct_change().rolling(20, min_periods=20).std() * math.sqrt(252.0)
    vol250_med = vol20.rolling(250, min_periods=200).median()

    raw_stress = (nifty_close < sma200) & (vol20 > 1.5 * vol250_med)
    state = pd.Series(False, index=nifty_close.index)
    in_stress = False
    clear_streak = 0

    for i, dt in enumerate(nifty_close.index):
        cond = bool(raw_stress.iloc[i])
        if not in_stress:
            if cond:
                in_stress = True
                clear_streak = 0
        else:
            if not cond:
                clear_streak += 1
                if clear_streak >= 5:
                    in_stress = False
                    clear_streak = 0
            else:
                clear_streak = 0
        state.iloc[i] = in_stress
    return state


def simulate_india_core_hg1(
    df: pd.DataFrame,
    stress_cut_frac: float = 0.0,
    cost_mult: float = 1.0,
    force_stress_off: bool = False,
    initial_capital: float = INITIAL_CAPITAL,
) -> Dict[str, Any]:
    """
    Simulates static India Core C0 (stress_cut_frac=0.0) or HG1 overlay (0.50 / 0.75).
    Signal at day t close executes rebalance at t+1. Strictly enforces <= 2022-12-31.
    """
    if str(df.index.max().date()) > MAX_ALLOWED_DATE:
        raise ValueError(f"HOLDOUT VIOLATION: date exceeds {MAX_ALLOWED_DATE}")
    if df.isna().any().any():
        raise ValueError("NaN price detected in India Core dataset")

    base_weights = {"GOLD": 0.25, "MON100": 0.25, "NIFTY": 0.15, "MIDCAP": 0.15, "GILT": 0.20}
    stress_series = pd.Series(False, index=df.index) if force_stress_off else compute_stress_series(df["NIFTY"])

    net_df = df.copy()
    for col, ter in TER_ANNUAL.items():
        if col in net_df.columns:
            net_df[col] = net_df[col] * ((1.0 - (ter / 252.0)) ** np.arange(len(net_df)))

    dates = net_df.index
    rebal_dates = set(net_df.resample("YE").last().index)

    cash = float(initial_capital)
    holdings = {k: 0.0 for k in base_weights}
    entry_prices = {k: 0.0 for k in base_weights}
    entry_dates = {}
    eq_curve: List[float] = []
    stress_entries = 0
    prev_stress = False
    pending_rebal = False
    active_weights = dict(base_weights)

    for i, dt in enumerate(dates):
        if cash > 0:
            cash += cash * (CASH_YIELD_ANNUAL / 252.0)

        prices = net_df.loc[dt]
        port_val = cash + sum(holdings[k] * float(prices[k]) for k in holdings)

        if i == 0 or dt in rebal_dates or pending_rebal:
            if abs(sum(active_weights.values()) - 1.0) > 1e-6:
                raise AssertionError(f"Weights do not sum to 1.0: {active_weights}")
            for k, wt in active_weights.items():
                tgt_val = port_val * wt
                cur_val = holdings[k] * float(prices[k])
                diff = tgt_val - cur_val
                slip = SLIPPAGE_BPS[k] * cost_mult
                if diff < -100 and holdings[k] > 0:
                    sh_sell = min(holdings[k], abs(diff) / float(prices[k]))
                    stt = STT_EQUITY_SELL if k in ("NIFTY", "MIDCAP") else 0.0
                    proceeds = sh_sell * float(prices[k]) * (1.0 - (slip + stt)) - (FLAT_DP_FEE * cost_mult)
                    gain = proceeds - (sh_sell * entry_prices[k])
                    if gain > 0:
                        h_days = (dt - entry_dates.get(k, dt)).days
                        proceeds -= gain * (0.125 if h_days >= 365 else 0.15)
                    cash += proceeds
                    holdings[k] -= sh_sell

            for k, wt in active_weights.items():
                tgt_val = port_val * wt
                cur_val = holdings[k] * float(prices[k])
                diff = tgt_val - cur_val
                slip = SLIPPAGE_BPS[k] * cost_mult
                if diff > 100 and cash > 200:
                    alloc = min(diff, cash * 0.98)
                    sh_buy = alloc / (float(prices[k]) * (1.0 + slip + (STAMP_DUTY_BUY + EXCH_TURNOVER_FEE) * cost_mult))
                    holdings[k] += sh_buy
                    entry_prices[k] = float(prices[k])
                    entry_dates[k] = dt
                    cash -= alloc

            pending_rebal = False

        tot_val = cash + sum(holdings[k] * float(prices[k]) for k in holdings)
        eq_curve.append(tot_val)

        # Signal evaluated at close t -> applied at t+1
        cur_stress = bool(stress_series.iloc[i]) if stress_cut_frac > 0.0 else False
        if cur_stress != prev_stress:
            if cur_stress:
                stress_entries += 1
            new_w = dict(base_weights)
            if cur_stress:
                cut_total = 0.0
                for eq_k in EQUITY_SLEEVES:
                    cut = base_weights[eq_k] * stress_cut_frac
                    new_w[eq_k] = base_weights[eq_k] - cut
                    cut_total += cut
                new_w["GILT"] = base_weights["GILT"] + cut_total
            active_weights = new_w
            pending_rebal = True
            prev_stress = cur_stress

    eq_s = pd.Series(eq_curve, index=dates)
    years = max((dates[-1] - dates[0]).days / 365.25, 0.1)
    cagr = (eq_s.iloc[-1] / eq_s.iloc[0]) ** (1.0 / years) - 1.0
    d_ret = eq_s.pct_change().dropna()
    sharpe = (d_ret.mean() / d_ret.std() * math.sqrt(252.0)) if d_ret.std() > 1e-8 else 0.0
    cummax = eq_s.cummax()
    max_dd = float(((eq_s - cummax) / cummax).min())

    def year_dd(yr: int) -> float:
        sub = eq_s[eq_s.index.year == yr]
        if len(sub) < 2:
            return 0.0
        cm = sub.cummax()
        return round(float(((sub - cm) / cm).min() * 100.0), 2)

    return {
        "cagr_pct": round(float(cagr * 100.0), 2),
        "sharpe_ratio": round(float(sharpe), 4),
        "max_drawdown_pct": round(float(max_dd * 100.0), 2),
        "skewness": round(float(d_ret.skew()), 2),
        "kurtosis": round(float(d_ret.kurtosis() + 3.0), 2),
        "n_obs": int(len(d_ret)),
        "stress_days_pct": round(float(stress_series.mean() * 100.0), 2) if stress_cut_frac > 0 else 0.0,
        "stress_entries_per_year": round(float(stress_entries / years), 2),
        "dd_2008_pct": year_dd(2008),
        "dd_2020_pct": year_dd(2020),
        "dd_2022_pct": year_dd(2022),
    }


def main():
    print("=" * 80)
    print("PROTOCOL HG1: FUND-LEVEL HEDGE OVERLAY (INDIA CORE)")
    print("=" * 80)
    p_sha = verify_seal()
    df = load_in_sample_dataset().loc[:MAX_ALLOWED_DATE]
    first_dt = str(df.index[0].date())
    testable_2008 = df.index[0].year <= 2008
    print(f"  India Core C0 start date: {first_dt} (2008 testable={testable_2008})")

    c0_1x = simulate_india_core_hg1(df, stress_cut_frac=0.0, cost_mult=1.0)
    h1_1x = simulate_india_core_hg1(df, stress_cut_frac=0.50, cost_mult=1.0)
    h2_1x = simulate_india_core_hg1(df, stress_cut_frac=0.75, cost_mult=1.0)

    c0_2x = simulate_india_core_hg1(df, stress_cut_frac=0.0, cost_mult=2.0)
    h1_2x = simulate_india_core_hg1(df, stress_cut_frac=0.50, cost_mult=2.0)

    g1 = h1_1x["max_drawdown_pct"] >= c0_1x["max_drawdown_pct"] + 5.0
    g2 = h1_1x["cagr_pct"] >= c0_1x["cagr_pct"] - 1.0
    g3 = h1_1x["sharpe_ratio"] >= c0_1x["sharpe_ratio"] + 0.05
    g4 = (
        (not testable_2008 or h1_1x["dd_2008_pct"] >= c0_1x["dd_2008_pct"])
        and h1_1x["dd_2020_pct"] >= c0_1x["dd_2020_pct"]
        and h1_1x["dd_2022_pct"] >= c0_1x["dd_2022_pct"]
    )
    g5 = 8.0 <= h1_1x["stress_days_pct"] <= 30.0
    g6 = (
        h1_2x["max_drawdown_pct"] >= c0_2x["max_drawdown_pct"] + 5.0
        and h1_2x["cagr_pct"] >= c0_2x["cagr_pct"] - 1.0
        and h1_2x["sharpe_ratio"] >= c0_2x["sharpe_ratio"] + 0.05
    )
    g7 = h1_1x["stress_entries_per_year"] <= 6.0

    checks = {
        "G1_Max_Drawdown": {"passed": bool(g1), "val": f"{h1_1x['max_drawdown_pct']}% vs {c0_1x['max_drawdown_pct']}% (+5pp req)"},
        "G2_CAGR": {"passed": bool(g2), "val": f"{h1_1x['cagr_pct']}% vs {c0_1x['cagr_pct']}% (-1pp max)"},
        "G3_Sharpe": {"passed": bool(g3), "val": f"{h1_1x['sharpe_ratio']:.4f} vs {c0_1x['sharpe_ratio']+0.05:.4f}"},
        "G4_Crisis_DDs": {"passed": bool(g4), "val": f"2008:{h1_1x['dd_2008_pct']}/{c0_1x['dd_2008_pct']}, 2020:{h1_1x['dd_2020_pct']}/{c0_1x['dd_2020_pct']}, 2022:{h1_1x['dd_2022_pct']}/{c0_1x['dd_2022_pct']}"},
        "G5_Stress_Share": {"passed": bool(g5), "val": f"{h1_1x['stress_days_pct']}%"},
        "G6_2x_Costs": {"passed": bool(g6), "val": f"H1_2x: CAGR={h1_2x['cagr_pct']}%, Sh={h1_2x['sharpe_ratio']:.4f}, DD={h1_2x['max_drawdown_pct']}%"},
        "G7_Switches": {"passed": bool(g7), "val": f"{h1_1x['stress_entries_per_year']}/yr"},
    }
    all_passed = all(c["passed"] for c in checks.values())

    n_cum = len(pd.read_csv(TRIAL_LOG_PATH)) + 2
    dsr_h1 = GateEvaluator.compute_deflated_sharpe(
        sharpe=h1_1x["sharpe_ratio"], num_trials=n_cum, num_observations=h1_1x["n_obs"],
        skewness=h1_1x["skewness"], kurtosis=h1_1x["kurtosis"], var_sharpe=0.15, annualized=True,
    )
    commit_hash = get_git_commit_hash()[:7]

    out = {
        "code_commit": commit_hash,
        "protocol_sha256": p_sha,
        "c0_start_date": first_dt,
        "testable_2008": testable_2008,
        "cumulative_n": n_cum,
        "h1_dsr": round(float(dsr_h1), 4),
        "runs_1x": {"C0": c0_1x, "H1_50pct": h1_1x, "H2_75pct": h2_1x},
        "runs_2x": {"C0": c0_2x, "H1_50pct": h1_2x},
        "checks_g1_g7": checks,
        "all_g1_g7_passed": all_passed,
    }
    with open(RESULTS_JSON, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2)

    log_trial(commit_hash=commit_hash, script="run_hg1_test.py", universe="INDIA_CORE_5", kelly_fraction=0.50, lookback_days=200, cagr_pct=h1_1x["cagr_pct"], max_drawdown_pct=h1_1x["max_drawdown_pct"], sharpe_ratio=round(h1_1x["sharpe_ratio"], 2), is_holdout_opened=False, notes=f"HG1 H1 (50% Stress Cut, {first_dt}..2022, N={n_cum-1}, DSR={dsr_h1:.4f}, ProtoSHA={p_sha[:12]})")
    log_trial(commit_hash=commit_hash, script="run_hg1_test.py", universe="INDIA_CORE_5", kelly_fraction=0.75, lookback_days=200, cagr_pct=h2_1x["cagr_pct"], max_drawdown_pct=h2_1x["max_drawdown_pct"], sharpe_ratio=round(h2_1x["sharpe_ratio"], 2), is_holdout_opened=False, notes=f"HG1 H2 Sensitivity (75% Stress Cut, {first_dt}..2022, N={n_cum}, ProtoSHA={p_sha[:12]})")

    print("\n--- HG1 CHECKS (G1-G7) ---")
    for k, v in checks.items():
        print(f"  {k:20s}: {'PASS' if v['passed'] else 'FAIL'} ({v['val']})")
    print(f"  VERDICT: {'PASS' if all_passed else 'FAIL'}")


if __name__ == "__main__":
    main()
