"""
Protocol US1: US ETF Trend and Volatility Sleeve Runner
======================================================
Verifies US1_HG1_PROTOCOL.sha256 and us_etf_panel_v1.sha256 before running.
Strictly never reads > 2022-12-31. Executes B0, B1, U1, U2 (1x and 2x costs),
evaluates P1-P8, writes us1_results.json, and logs U1/U2 to trial_log.csv.
"""

import os
import sys
import json
import math
import hashlib
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from trading_system.app.validation.gate_evaluator import GateEvaluator
from trading_system.app.validation.trial_logger import log_trial
from trading_system.scripts.run_phase1_etf_gate_a import (
    load_in_sample_dataset,
    run_static_equal_weight_baseline,
)
from trading_system.scripts.run_phase5_nse_whole_market_gate_a import get_git_commit_hash

DATA_DIR = os.path.join(PROJECT_ROOT, "trading_system", "data")
DOCS_DIR = os.path.join(PROJECT_ROOT, "trading_system", "docs")

PROTOCOL_PATH = os.path.join(DOCS_DIR, "US1_HG1_PROTOCOL.md")
PROTOCOL_SHA_PATH = os.path.join(DOCS_DIR, "US1_HG1_PROTOCOL.sha256")
PANEL_PARQUET = os.path.join(DATA_DIR, "us_etf_panel_v1.parquet")
PANEL_SHA_PATH = os.path.join(DATA_DIR, "us_etf_panel_v1.sha256")
TRIAL_LOG_PATH = os.path.join(DATA_DIR, "trial_log.csv")
RESULTS_JSON = os.path.join(DATA_DIR, "us1_results.json")

EXPECTED_PROTOCOL_SHA = "490e39329caf6abf00d4951fc236dcbaad952d3824ab3f63f3168b133a2c7c2d"
EXPECTED_PANEL_SHA = "5216672c19b3a3c695aa8509322466998f3bc613748d493d1ff39e23a5b43296"

RISK_ASSETS = ["SPY", "QQQ", "TLT", "GLD"]
CASH_ASSET = "SHY"
ALL_ASSETS = RISK_ASSETS + [CASH_ASSET]
MAX_ALLOWED_DATE = "2022-12-31"


def sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_seals() -> Dict[str, str]:
    raw = open(PROTOCOL_PATH, "rb").read().replace(b"\r\n", b"\n")
    p_sha = hashlib.sha256(raw).hexdigest()
    p_seal = open(PROTOCOL_SHA_PATH, "r", encoding="utf-8").read().strip()
    if p_sha != EXPECTED_PROTOCOL_SHA or p_sha != p_seal:
        raise ValueError(f"Protocol SHA mismatch: {p_sha} != {EXPECTED_PROTOCOL_SHA}")

    d_sha = sha256_file(PANEL_PARQUET)
    d_seal = open(PANEL_SHA_PATH, "r", encoding="utf-8").readline().strip().split()[0]
    if d_sha != EXPECTED_PANEL_SHA or d_sha != d_seal:
        raise ValueError(f"US ETF Panel SHA mismatch: {d_sha} != {EXPECTED_PANEL_SHA}")

    return {"protocol_sha256": p_sha, "us_etf_panel_sha256": d_sha}


def simulate_us_etf(
    panel: pd.DataFrame,
    sim_start: str = "2007-01-01",
    sim_end: str = "2022-12-31",
    mode: str = "U1",
    sma_window: int = 200,
    cost_bps_per_side: float = 10.0,
    initial_capital: float = 100000.0,
    force_all_trend_on: bool = False,
    force_vol_low: bool = False,
) -> Dict[str, Any]:
    """
    Causal simulation of US1 (U1/U2/B0/B1).
    Signal evaluated at month-end close t -> trades executed at t+1 open.
    Raises ValueError on any date > 2022-12-31 or NaN price in window.
    """
    if sim_end > MAX_ALLOWED_DATE or str(panel.index.max().date()) > MAX_ALLOWED_DATE:
        raise ValueError(f"HOLDOUT VIOLATION: date exceeds {MAX_ALLOWED_DATE}")

    close_df = pd.DataFrame({s: panel[f"{s}_close"] for s in ALL_ASSETS}, index=panel.index)
    open_df = pd.DataFrame({s: panel[f"{s}_open"] for s in ALL_ASSETS}, index=panel.index)

    sim_dates = close_df.loc[sim_start:sim_end].index
    if close_df.loc[sim_start:sim_end].isna().any().any() or open_df.loc[sim_start:sim_end].isna().any().any():
        raise ValueError("NaN price detected in US ETF simulation window")

    sma_df = close_df.rolling(sma_window, min_periods=sma_window).mean()
    spy_ret = close_df["SPY"].pct_change()
    spy_vol20 = spy_ret.rolling(20, min_periods=20).std() * math.sqrt(252.0)
    spy_vol250_med = spy_vol20.rolling(250, min_periods=200).median()

    df_d = pd.DataFrame({"date": sim_dates}, index=sim_dates)
    df_d["ym"] = df_d["date"].dt.to_period("M")
    month_ends = set(df_d.groupby("ym")["date"].max().values)

    shares = {s: 0.0 for s in ALL_ASSETS}
    cash = float(initial_capital)
    pending_target_weights: Optional[Dict[str, float]] = None

    # Initial entry at sim_dates[0] open using signal from prior trading day if U1/U2
    first_idx = close_df.index.get_loc(sim_dates[0])
    sig_dt = close_df.index[first_idx - 1] if first_idx > 0 else sim_dates[0]

    def compute_weights(dt_sig: pd.Timestamp) -> Tuple[Dict[str, float], bool]:
        if mode == "B1":
            return {s: (1.0 if s == "SPY" else 0.0) for s in ALL_ASSETS}, False
        if mode == "B0":
            return {s: (0.25 if s in RISK_ASSETS else 0.0) for s in ALL_ASSETS}, False

        # U1 / U2
        v20 = float(spy_vol20.loc[dt_sig])
        vmed = float(spy_vol250_med.loc[dt_sig])
        vol_high = False if force_vol_low else (not math.isnan(v20) and not math.isnan(vmed) and v20 > 1.5 * vmed)
        scale = 0.5 if vol_high else 1.0

        w = {s: 0.0 for s in ALL_ASSETS}
        for s in RISK_ASSETS:
            c_val = float(close_df.loc[dt_sig, s])
            s_val = float(sma_df.loc[dt_sig, s])
            trend_ok = True if force_all_trend_on else (not math.isnan(s_val) and c_val > s_val)
            if trend_ok:
                w[s] = 0.25 * scale
        w[CASH_ASSET] = round(1.0 - sum(w[s] for s in RISK_ASSETS), 10)
        if abs(sum(w.values()) - 1.0) > 1e-6:
            raise AssertionError(f"Weights do not sum to 1.0: {w}")
        return w, vol_high

    pending_target_weights, _ = compute_weights(sig_dt)
    eq_curve: List[float] = []
    annual_turnover_sum = 0.0
    full_switches = 0
    prev_weights = {s: 0.0 for s in ALL_ASSETS}
    cost_rate = cost_bps_per_side / 10000.0

    for i, dt in enumerate(sim_dates):
        if pending_target_weights is not None:
            o_px = open_df.loc[dt]
            port_val = cash + sum(shares[s] * float(o_px[s]) for s in ALL_ASSETS)
            curr_w = {s: (shares[s] * float(o_px[s]) / port_val if port_val > 0 else 0.0) for s in ALL_ASSETS}

            # Turnover & switches (skip initial deployment on day 0 from switch/turnover or count post-day-0)
            one_way_to = sum(abs(pending_target_weights[s] - curr_w[s]) for s in ALL_ASSETS) / 2.0
            if i > 0:
                annual_turnover_sum += one_way_to
                if one_way_to > 0.01:
                    full_switches += 1

            # Sells first, then buys at open with cost_rate per side
            for s in ALL_ASSETS:
                tgt_val = port_val * pending_target_weights[s]
                cur_val = shares[s] * float(o_px[s])
                diff = tgt_val - cur_val
                if diff < -1e-6 and shares[s] > 0:
                    sh_sell = min(shares[s], abs(diff) / float(o_px[s]))
                    cash += sh_sell * float(o_px[s]) * (1.0 - cost_rate)
                    shares[s] -= sh_sell
            for s in ALL_ASSETS:
                tgt_val = port_val * pending_target_weights[s]
                cur_val = shares[s] * float(o_px[s])
                diff = tgt_val - cur_val
                if diff > 1e-6 and cash > 0:
                    spend = min(diff, cash)
                    # shares bought net of buy cost
                    sh_buy = spend / (float(o_px[s]) * (1.0 + cost_rate))
                    shares[s] += sh_buy
                    cash -= spend

            prev_weights = pending_target_weights
            pending_target_weights = None

        c_px = close_df.loc[dt]
        tot_eq = cash + sum(shares[s] * float(c_px[s]) for s in ALL_ASSETS)
        eq_curve.append(tot_eq)

        if dt in month_ends and i < len(sim_dates) - 1:
            pending_target_weights, _ = compute_weights(dt)

    eq_s = pd.Series(eq_curve, index=sim_dates)
    years = max((sim_dates[-1] - sim_dates[0]).days / 365.25, 0.1)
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

    def half_stats(s_dt: str, e_dt: str) -> Dict[str, float]:
        sub = eq_s.loc[s_dt:e_dt]
        dr = sub.pct_change().dropna()
        sh = (dr.mean() / dr.std() * math.sqrt(252.0)) if dr.std() > 1e-8 else 0.0
        cm = sub.cummax()
        mdd = float(((sub - cm) / cm).min() * 100.0)
        return {"sharpe": round(float(sh), 4), "max_dd_pct": round(mdd, 2)}

    return {
        "cagr_pct": round(float(cagr * 100.0), 2),
        "sharpe_ratio": round(float(sharpe), 4),
        "max_drawdown_pct": round(float(max_dd * 100.0), 2),
        "skewness": round(float(d_ret.skew()), 2),
        "kurtosis": round(float(d_ret.kurtosis() + 3.0), 2),
        "n_obs": int(len(d_ret)),
        "annual_turnover_pct": round(float(annual_turnover_sum / years * 100.0), 2),
        "switches_per_year": round(float(full_switches / years), 2),
        "dd_2008_pct": year_dd(2008),
        "dd_2020_pct": year_dd(2020),
        "dd_2022_pct": year_dd(2022),
        "half1_2007_2014": half_stats("2007-01-01", "2014-12-31"),
        "half2_2015_2022": half_stats("2015-01-01", "2022-12-31"),
        "equity_curve": eq_s,
    }


def main():
    print("=" * 80)
    print("PROTOCOL US1: US ETF TREND & VOLATILITY SLEEVE")
    print("=" * 80)
    seals = verify_seals()
    panel = pd.read_parquet(PANEL_PARQUET)
    if str(panel.index.max().date()) > MAX_ALLOWED_DATE:
        raise ValueError("HOLDOUT VIOLATION in panel")

    b0_1x = simulate_us_etf(panel, mode="B0", cost_bps_per_side=10.0)
    b1_1x = simulate_us_etf(panel, mode="B1", cost_bps_per_side=10.0)
    u1_1x = simulate_us_etf(panel, mode="U1", sma_window=200, cost_bps_per_side=10.0)
    u2_1x = simulate_us_etf(panel, mode="U2", sma_window=210, cost_bps_per_side=10.0)

    b0_2x = simulate_us_etf(panel, mode="B0", cost_bps_per_side=20.0)
    u1_2x = simulate_us_etf(panel, mode="U1", sma_window=200, cost_bps_per_side=20.0)

    # P8: Monthly correlation with India Core (C0)
    india_df = load_in_sample_dataset().loc[:MAX_ALLOWED_DATE]
    _, _, c0_eq = run_static_equal_weight_baseline(india_df)
    u1_m = u1_1x["equity_curve"].resample("ME").last().pct_change().dropna()
    c0_m = c0_eq.resample("ME").last().pct_change().dropna()
    common_m = u1_m.index.intersection(c0_m.index)
    corr_india = round(float(u1_m.loc[common_m].corr(c0_m.loc[common_m])), 4)

    # INR side table
    usdinr_path = os.path.join(DATA_DIR, "multi_asset_cache", "USDINR.parquet")
    inr_side = {}
    if os.path.exists(usdinr_path):
        fx = pd.read_parquet(usdinr_path)["close"].reindex(u1_1x["equity_curve"].index).ffill()
        u1_inr = u1_1x["equity_curve"] * fx
        yrs = (u1_inr.index[-1] - u1_inr.index[0]).days / 365.25
        inr_side = {"u1_inr_cagr_pct": round(float(((u1_inr.iloc[-1] / u1_inr.iloc[0]) ** (1.0 / yrs) - 1.0) * 100.0), 2)}

    checks = {
        "P1_Sharpe_vs_B0": {"passed": bool(u1_1x["sharpe_ratio"] >= b0_1x["sharpe_ratio"] + 0.10), "val": f"{u1_1x['sharpe_ratio']:.4f} vs {b0_1x['sharpe_ratio'] + 0.10:.4f}"},
        "P2_CAGR_USD": {"passed": bool(u1_1x["cagr_pct"] >= 6.0), "val": f"{u1_1x['cagr_pct']}%"},
        "P3_Max_Drawdown": {"passed": bool(u1_1x["max_drawdown_pct"] >= -20.0), "val": f"{u1_1x['max_drawdown_pct']}%"},
        "P4_Crisis_DDs": {
            "passed": bool(u1_1x["dd_2008_pct"] >= -15.0 and u1_1x["dd_2020_pct"] >= -15.0 and u1_1x["dd_2022_pct"] >= -15.0),
            "val": f"2008={u1_1x['dd_2008_pct']}%, 2020={u1_1x['dd_2020_pct']}%, 2022={u1_1x['dd_2022_pct']}%",
        },
        "P5_2x_Costs": {"passed": bool(u1_2x["sharpe_ratio"] >= b0_2x["sharpe_ratio"] + 0.10 and u1_2x["cagr_pct"] >= 6.0), "val": f"Sh={u1_2x['sharpe_ratio']:.4f} vs {b0_2x['sharpe_ratio']+0.10:.4f}, CAGR={u1_2x['cagr_pct']}%"},
        "P6_Turnover": {"passed": bool(u1_1x["annual_turnover_pct"] <= 400.0 and u1_1x["switches_per_year"] <= 12.0), "val": f"TO={u1_1x['annual_turnover_pct']}%/yr, sw={u1_1x['switches_per_year']}/yr"},
        "P7_Stability_Halves": {
            "passed": bool(
                u1_1x["half1_2007_2014"]["sharpe"] > 0 and u1_1x["half1_2007_2014"]["max_dd_pct"] >= -20.0
                and u1_1x["half2_2015_2022"]["sharpe"] > 0 and u1_1x["half2_2015_2022"]["max_dd_pct"] >= -20.0
            ),
            "val": f"H1={u1_1x['half1_2007_2014']}, H2={u1_1x['half2_2015_2022']}",
        },
        "P8_India_Corr": {"passed": bool(corr_india < 0.60), "val": corr_india},
    }
    all_passed = all(c["passed"] for c in checks.values())

    n_cum = len(pd.read_csv(TRIAL_LOG_PATH)) + 2
    dsr_u1 = GateEvaluator.compute_deflated_sharpe(
        sharpe=u1_1x["sharpe_ratio"], num_trials=n_cum, num_observations=u1_1x["n_obs"],
        skewness=u1_1x["skewness"], kurtosis=u1_1x["kurtosis"], var_sharpe=0.15, annualized=True,
    )
    commit_hash = get_git_commit_hash()[:7]
    strip = lambda d: {k: v for k, v in d.items() if k != "equity_curve"}

    out = {
        "code_commit": commit_hash,
        "protocol_sha256": seals["protocol_sha256"],
        "us_etf_panel_sha256": seals["us_etf_panel_sha256"],
        "cumulative_n": n_cum,
        "u1_dsr": round(float(dsr_u1), 4),
        "runs_1x": {"B0": strip(b0_1x), "B1_SPY": strip(b1_1x), "U1": strip(u1_1x), "U2": strip(u2_1x)},
        "runs_2x": {"B0": strip(b0_2x), "U1": strip(u1_2x)},
        "inr_side_table": inr_side,
        "checks_p1_p8": checks,
        "all_p1_p8_passed": all_passed,
    }
    with open(RESULTS_JSON, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2)

    log_trial(commit_hash=commit_hash, script="run_us1_test.py", universe="US_ETF_5", kelly_fraction=0.25, lookback_days=200, cagr_pct=u1_1x["cagr_pct"], max_drawdown_pct=u1_1x["max_drawdown_pct"], sharpe_ratio=round(u1_1x["sharpe_ratio"], 2), is_holdout_opened=False, notes=f"US1 U1 (200d SMA + Vol, 2007-2022, N={n_cum-1}, DSR={dsr_u1:.4f}, ProtoSHA={seals['protocol_sha256'][:12]})")
    log_trial(commit_hash=commit_hash, script="run_us1_test.py", universe="US_ETF_5", kelly_fraction=0.25, lookback_days=210, cagr_pct=u2_1x["cagr_pct"], max_drawdown_pct=u2_1x["max_drawdown_pct"], sharpe_ratio=round(u2_1x["sharpe_ratio"], 2), is_holdout_opened=False, notes=f"US1 U2 Sensitivity (210d SMA, 2007-2022, N={n_cum}, ProtoSHA={seals['protocol_sha256'][:12]})")

    print("\n--- US1 CHECKS (P1-P8) ---")
    for k, v in checks.items():
        print(f"  {k:22s}: {'PASS' if v['passed'] else 'FAIL'} ({v['val']})")
    print(f"  VERDICT: {'PASS' if all_passed else 'FAIL'}")


if __name__ == "__main__":
    main()
