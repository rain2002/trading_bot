"""
Protocol US2: Lower-Turnover US ETF Trend & Volatility Sleeve Runner
====================================================================
Adds a 10% rebalance drift band (skip trades when max_i |w_target - w_curr| < 0.10)
to US1 rules on us_etf_panel_v1.parquet (2007-2022, holdout >= 2023-01-01 sealed).
"""

import os
import sys
import json
import math
import hashlib
from typing import Any, Dict, List, Optional, Tuple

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
from trading_system.scripts.run_us1_test import (
    ALL_ASSETS,
    CASH_ASSET,
    MAX_ALLOWED_DATE,
    PANEL_PARQUET,
    PANEL_SHA_PATH,
    RISK_ASSETS,
    TRIAL_LOG_PATH,
    sha256_file,
    simulate_us_etf,
)

DOCS_DIR = os.path.join(PROJECT_ROOT, "trading_system", "docs")
DATA_DIR = os.path.join(PROJECT_ROOT, "trading_system", "data")
PROTOCOL_PATH = os.path.join(DOCS_DIR, "US2_PROTOCOL.md")
PROTOCOL_SHA_PATH = os.path.join(DOCS_DIR, "US2_PROTOCOL.sha256")
RESULTS_JSON = os.path.join(DATA_DIR, "us2_results.json")

EXPECTED_PROTOCOL_SHA = "55186a59f07c9e2f0443518aec900a435b646c580ffa3e58c6daebbd34b8d218"
EXPECTED_PANEL_SHA = "5216672c19b3a3c695aa8509322466998f3bc613748d493d1ff39e23a5b43296"


def verify_seals() -> Dict[str, str]:
    raw = open(PROTOCOL_PATH, "rb").read().replace(b"\r\n", b"\n")
    p_sha = hashlib.sha256(raw).hexdigest()
    p_seal = open(PROTOCOL_SHA_PATH, "r", encoding="utf-8").read().strip()
    if p_sha != EXPECTED_PROTOCOL_SHA or p_sha != p_seal:
        raise ValueError(f"US2 Protocol SHA mismatch: {p_sha} != {EXPECTED_PROTOCOL_SHA}")

    d_sha = sha256_file(PANEL_PARQUET)
    d_seal = open(PANEL_SHA_PATH, "r", encoding="utf-8").readline().strip().split()[0]
    if d_sha != EXPECTED_PANEL_SHA or d_sha != d_seal:
        raise ValueError(f"US ETF Panel SHA mismatch: {d_sha} != {EXPECTED_PANEL_SHA}")

    return {"protocol_sha256": p_sha, "us_etf_panel_sha256": d_sha}


def simulate_us2_drift_band(
    panel: pd.DataFrame,
    sim_start: str = "2007-01-01",
    sim_end: str = "2022-12-31",
    drift_band: float = 0.10,
    cost_bps_per_side: float = 10.0,
    initial_capital: float = 100000.0,
) -> Dict[str, Any]:
    if sim_end > MAX_ALLOWED_DATE or str(panel.index.max().date()) > MAX_ALLOWED_DATE:
        raise ValueError(f"HOLDOUT VIOLATION: date exceeds {MAX_ALLOWED_DATE}")

    close_df = pd.DataFrame({s: panel[f"{s}_close"] for s in ALL_ASSETS}, index=panel.index)
    open_df = pd.DataFrame({s: panel[f"{s}_open"] for s in ALL_ASSETS}, index=panel.index)

    sim_dates = close_df.loc[sim_start:sim_end].index
    if close_df.loc[sim_start:sim_end].isna().any().any() or open_df.loc[sim_start:sim_end].isna().any().any():
        raise ValueError("NaN price detected in US ETF simulation window")

    sma_df = close_df.rolling(200, min_periods=200).mean()
    spy_ret = close_df["SPY"].pct_change()
    spy_vol20 = spy_ret.rolling(20, min_periods=20).std() * math.sqrt(252.0)
    spy_vol250_med = spy_vol20.rolling(250, min_periods=200).median()

    df_d = pd.DataFrame({"date": sim_dates}, index=sim_dates)
    df_d["ym"] = df_d["date"].dt.to_period("M")
    month_ends = set(df_d.groupby("ym")["date"].max().values)

    shares = {s: 0.0 for s in ALL_ASSETS}
    cash = float(initial_capital)

    first_idx = close_df.index.get_loc(sim_dates[0])
    sig_dt = close_df.index[first_idx - 1] if first_idx > 0 else sim_dates[0]

    def compute_weights(dt_sig: pd.Timestamp) -> Dict[str, float]:
        v20 = float(spy_vol20.loc[dt_sig])
        vmed = float(spy_vol250_med.loc[dt_sig])
        vol_high = (not math.isnan(v20) and not math.isnan(vmed) and v20 > 1.5 * vmed)
        scale = 0.5 if vol_high else 1.0
        w = {s: 0.0 for s in ALL_ASSETS}
        for s in RISK_ASSETS:
            c_val = float(close_df.loc[dt_sig, s])
            s_val = float(sma_df.loc[dt_sig, s])
            if not math.isnan(s_val) and c_val > s_val:
                w[s] = 0.25 * scale
        w[CASH_ASSET] = round(1.0 - sum(w[s] for s in RISK_ASSETS), 10)
        return w

    pending_target: Optional[Dict[str, float]] = compute_weights(sig_dt)
    eq_curve: List[float] = []
    annual_turnover_sum = 0.0
    full_switches = 0
    cost_rate = cost_bps_per_side / 10000.0

    for i, dt in enumerate(sim_dates):
        if pending_target is not None:
            o_px = open_df.loc[dt]
            port_val = cash + sum(shares[s] * float(o_px[s]) for s in ALL_ASSETS)
            curr_w = {s: (shares[s] * float(o_px[s]) / port_val if port_val > 0 else 0.0) for s in ALL_ASSETS}
            max_diff = max(abs(pending_target[s] - curr_w[s]) for s in ALL_ASSETS)

            if i == 0 or max_diff >= drift_band:
                one_way_to = sum(abs(pending_target[s] - curr_w[s]) for s in ALL_ASSETS) / 2.0
                if i > 0:
                    annual_turnover_sum += one_way_to
                    if one_way_to > 0.01:
                        full_switches += 1

                for s in ALL_ASSETS:
                    tgt_val = port_val * pending_target[s]
                    cur_val = shares[s] * float(o_px[s])
                    diff = tgt_val - cur_val
                    if diff < -1e-6 and shares[s] > 0:
                        sh_sell = min(shares[s], abs(diff) / float(o_px[s]))
                        cash += sh_sell * float(o_px[s]) * (1.0 - cost_rate)
                        shares[s] -= sh_sell
                for s in ALL_ASSETS:
                    tgt_val = port_val * pending_target[s]
                    cur_val = shares[s] * float(o_px[s])
                    diff = tgt_val - cur_val
                    if diff > 1e-6 and cash > 0:
                        spend = min(diff, cash)
                        shares[s] += spend / (float(o_px[s]) * (1.0 + cost_rate))
                        cash -= spend
            pending_target = None

        c_px = close_df.loc[dt]
        eq_curve.append(cash + sum(shares[s] * float(c_px[s]) for s in ALL_ASSETS))

        if dt in month_ends and i < len(sim_dates) - 1:
            pending_target = compute_weights(dt)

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
        return {"sharpe": round(float(sh), 4), "max_dd_pct": round(float(((sub - cm) / cm).min() * 100.0), 2)}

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
    print("PROTOCOL US2: LOWER-TURNOVER US ETF TREND & VOLATILITY SLEEVE (10% DRIFT BAND)")
    print("=" * 80)
    seals = verify_seals()
    panel = pd.read_parquet(PANEL_PARQUET)

    b0_1x = simulate_us_etf(panel, mode="B0", cost_bps_per_side=10.0)
    b0_2x = simulate_us_etf(panel, mode="B0", cost_bps_per_side=20.0)
    u2_1x = simulate_us2_drift_band(panel, drift_band=0.10, cost_bps_per_side=10.0)
    u2_2x = simulate_us2_drift_band(panel, drift_band=0.10, cost_bps_per_side=20.0)

    # P8: correlation with clean India Core C0 (2007-09-26..2022-12-31, excluding 2007-09-25 MIDCAP bad print)
    india_df = load_in_sample_dataset().loc["2007-09-26":MAX_ALLOWED_DATE]
    _, _, c0_eq = run_static_equal_weight_baseline(india_df)
    u2_m = u2_1x["equity_curve"].resample("ME").last().pct_change().dropna()
    c0_m = c0_eq.resample("ME").last().pct_change().dropna()
    common_m = u2_m.index.intersection(c0_m.index)
    corr_india = round(float(u2_m.loc[common_m].corr(c0_m.loc[common_m])), 4)

    checks = {
        "P1_Sharpe_vs_B0": {"passed": bool(u2_1x["sharpe_ratio"] >= b0_1x["sharpe_ratio"] + 0.10), "val": f"{u2_1x['sharpe_ratio']:.4f} vs {b0_1x['sharpe_ratio'] + 0.10:.4f}"},
        "P2_CAGR_USD": {"passed": bool(u2_1x["cagr_pct"] >= 6.0), "val": f"{u2_1x['cagr_pct']}%"},
        "P3_Max_Drawdown": {"passed": bool(u2_1x["max_drawdown_pct"] >= -20.0), "val": f"{u2_1x['max_drawdown_pct']}%"},
        "P4_Crisis_DDs": {"passed": bool(u2_1x["dd_2008_pct"] >= -15.0 and u2_1x["dd_2020_pct"] >= -15.0 and u2_1x["dd_2022_pct"] >= -15.0), "val": f"2008={u2_1x['dd_2008_pct']}%, 2020={u2_1x['dd_2020_pct']}%, 2022={u2_1x['dd_2022_pct']}%"},
        "P5_2x_Costs": {"passed": bool(u2_2x["sharpe_ratio"] >= b0_2x["sharpe_ratio"] + 0.10 and u2_2x["cagr_pct"] >= 6.0), "val": f"Sh={u2_2x['sharpe_ratio']:.4f} vs {b0_2x['sharpe_ratio']+0.10:.4f}, CAGR={u2_2x['cagr_pct']}%"},
        "P6_Turnover": {"passed": bool(u2_1x["annual_turnover_pct"] <= 400.0 and u2_1x["switches_per_year"] <= 12.0), "val": f"TO={u2_1x['annual_turnover_pct']}%/yr, sw={u2_1x['switches_per_year']}/yr"},
        "P7_Stability_Halves": {"passed": bool(u2_1x["half1_2007_2014"]["sharpe"] > 0 and u2_1x["half1_2007_2014"]["max_dd_pct"] >= -20.0 and u2_1x["half2_2015_2022"]["sharpe"] > 0 and u2_1x["half2_2015_2022"]["max_dd_pct"] >= -20.0), "val": f"H1={u2_1x['half1_2007_2014']}, H2={u2_1x['half2_2015_2022']}"},
        "P8_India_Corr": {"passed": bool(corr_india < 0.60), "val": corr_india},
    }
    all_passed = all(c["passed"] for c in checks.values())

    n_cum = len(pd.read_csv(TRIAL_LOG_PATH)) + 1
    dsr_u2 = GateEvaluator.compute_deflated_sharpe(
        sharpe=u2_1x["sharpe_ratio"], num_trials=n_cum, num_observations=u2_1x["n_obs"],
        skewness=u2_1x["skewness"], kurtosis=u2_1x["kurtosis"], var_sharpe=0.15, annualized=True,
    )
    commit_hash = get_git_commit_hash()[:7]
    strip = lambda d: {k: v for k, v in d.items() if k != "equity_curve"}

    out = {
        "code_commit": commit_hash,
        "protocol_sha256": seals["protocol_sha256"],
        "us_etf_panel_sha256": seals["us_etf_panel_sha256"],
        "cumulative_n": n_cum,
        "u2_dsr": round(float(dsr_u2), 4),
        "runs_1x": {"B0": strip(b0_1x), "U2_BAND": strip(u2_1x)},
        "runs_2x": {"B0": strip(b0_2x), "U2_BAND": strip(u2_2x)},
        "checks_p1_p8": checks,
        "all_p1_p8_passed": all_passed,
    }
    with open(RESULTS_JSON, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2)

    log_trial(commit_hash=commit_hash, script="run_us2_test.py", universe="US_ETF_5", kelly_fraction=0.25, lookback_days=200, cagr_pct=u2_1x["cagr_pct"], max_drawdown_pct=u2_1x["max_drawdown_pct"], sharpe_ratio=round(u2_1x["sharpe_ratio"], 2), is_holdout_opened=False, notes=f"US2 U2_BAND (10% drift band, 2007-2022, N={n_cum}, DSR={dsr_u2:.4f}, ProtoSHA={seals['protocol_sha256'][:12]})")

    print("\n--- US2 CHECKS (P1-P8) ---")
    for k, v in checks.items():
        print(f"  {k:22s}: {'PASS' if v['passed'] else 'FAIL'} ({v['val']})")
    print(f"  VERDICT: {'PASS (Graduates to Alpaca Paper Shadow)' if all_passed else 'FAIL'}")


if __name__ == "__main__":
    main()
