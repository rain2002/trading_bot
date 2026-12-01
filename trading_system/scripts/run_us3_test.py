"""
Protocol US3: Trend-Only US ETF Sleeve (No Vol-Cut Flip)
========================================================
Verifies US3_PROTOCOL.sha256 and us_etf_panel_v1.sha256.
Runs B0 and U3_TREND (200-SMA only, force_vol_low=True) at 1x and 2x costs,
evaluates P1-P8, writes us3_results.json, and logs U3_TREND to trial_log.csv.
"""

import os
import sys
import json
import hashlib
from typing import Dict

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
    MAX_ALLOWED_DATE,
    PANEL_PARQUET,
    PANEL_SHA_PATH,
    TRIAL_LOG_PATH,
    sha256_file,
    simulate_us_etf,
)

DOCS_DIR = os.path.join(PROJECT_ROOT, "trading_system", "docs")
DATA_DIR = os.path.join(PROJECT_ROOT, "trading_system", "data")
PROTOCOL_PATH = os.path.join(DOCS_DIR, "US3_PROTOCOL.md")
PROTOCOL_SHA_PATH = os.path.join(DOCS_DIR, "US3_PROTOCOL.sha256")
RESULTS_JSON = os.path.join(DATA_DIR, "us3_results.json")

EXPECTED_PROTOCOL_SHA = "dd20477cb1ff341226c6a0bbad78c6ab10e2a1035cdf6a5d1a9b3fdd7eb82c8d"
EXPECTED_PANEL_SHA = "5216672c19b3a3c695aa8509322466998f3bc613748d493d1ff39e23a5b43296"


def verify_seals() -> Dict[str, str]:
    raw = open(PROTOCOL_PATH, "rb").read().replace(b"\r\n", b"\n")
    p_sha = hashlib.sha256(raw).hexdigest()
    p_seal = open(PROTOCOL_SHA_PATH, "r", encoding="utf-8").read().strip()
    if p_sha != EXPECTED_PROTOCOL_SHA or p_sha != p_seal:
        raise ValueError(f"US3 Protocol SHA mismatch: {p_sha} != {EXPECTED_PROTOCOL_SHA}")

    d_sha = sha256_file(PANEL_PARQUET)
    d_seal = open(PANEL_SHA_PATH, "r", encoding="utf-8").readline().strip().split()[0]
    if d_sha != EXPECTED_PANEL_SHA or d_sha != d_seal:
        raise ValueError(f"US ETF Panel SHA mismatch: {d_sha} != {EXPECTED_PANEL_SHA}")

    return {"protocol_sha256": p_sha, "us_etf_panel_sha256": d_sha}


def main():
    print("=" * 80)
    print("PROTOCOL US3: TREND-ONLY US ETF SLEEVE (NO VOL-CUT FLIP)")
    print("=" * 80)
    seals = verify_seals()
    panel = pd.read_parquet(PANEL_PARQUET)

    b0_1x = simulate_us_etf(panel, mode="B0", cost_bps_per_side=10.0)
    b0_2x = simulate_us_etf(panel, mode="B0", cost_bps_per_side=20.0)
    u3_1x = simulate_us_etf(panel, mode="U1", sma_window=200, cost_bps_per_side=10.0, force_vol_low=True)
    u3_2x = simulate_us_etf(panel, mode="U1", sma_window=200, cost_bps_per_side=20.0, force_vol_low=True)

    # P8: correlation with clean India Core C0 (2007-09-26..2022-12-31)
    india_df = load_in_sample_dataset().loc["2007-09-26":MAX_ALLOWED_DATE]
    _, _, c0_eq = run_static_equal_weight_baseline(india_df)
    u3_m = u3_1x["equity_curve"].resample("ME").last().pct_change().dropna()
    c0_m = c0_eq.resample("ME").last().pct_change().dropna()
    common_m = u3_m.index.intersection(c0_m.index)
    corr_india = round(float(u3_m.loc[common_m].corr(c0_m.loc[common_m])), 4)

    checks = {
        "P1_Sharpe_vs_B0": {"passed": bool(u3_1x["sharpe_ratio"] >= b0_1x["sharpe_ratio"] + 0.10), "val": f"{u3_1x['sharpe_ratio']:.4f} vs {b0_1x['sharpe_ratio'] + 0.10:.4f}"},
        "P2_CAGR_USD": {"passed": bool(u3_1x["cagr_pct"] >= 6.0), "val": f"{u3_1x['cagr_pct']}%"},
        "P3_Max_Drawdown": {"passed": bool(u3_1x["max_drawdown_pct"] >= -20.0), "val": f"{u3_1x['max_drawdown_pct']}%"},
        "P4_Crisis_DDs": {"passed": bool(u3_1x["dd_2008_pct"] >= -15.0 and u3_1x["dd_2020_pct"] >= -15.0 and u3_1x["dd_2022_pct"] >= -15.0), "val": f"2008={u3_1x['dd_2008_pct']}%, 2020={u3_1x['dd_2020_pct']}%, 2022={u3_1x['dd_2022_pct']}%"},
        "P5_2x_Costs": {"passed": bool(u3_2x["sharpe_ratio"] >= b0_2x["sharpe_ratio"] + 0.10 and u3_2x["cagr_pct"] >= 6.0), "val": f"Sh={u3_2x['sharpe_ratio']:.4f} vs {b0_2x['sharpe_ratio']+0.10:.4f}, CAGR={u3_2x['cagr_pct']}%"},
        "P6_Turnover": {"passed": bool(u3_1x["annual_turnover_pct"] <= 400.0 and u3_1x["switches_per_year"] <= 12.0), "val": f"TO={u3_1x['annual_turnover_pct']}%/yr, sw={u3_1x['switches_per_year']}/yr"},
        "P7_Stability_Halves": {"passed": bool(u3_1x["half1_2007_2014"]["sharpe"] > 0 and u3_1x["half1_2007_2014"]["max_dd_pct"] >= -20.0 and u3_1x["half2_2015_2022"]["sharpe"] > 0 and u3_1x["half2_2015_2022"]["max_dd_pct"] >= -20.0), "val": f"H1={u3_1x['half1_2007_2014']}, H2={u3_1x['half2_2015_2022']}"},
        "P8_India_Corr": {"passed": bool(corr_india < 0.60), "val": corr_india},
    }
    all_passed = all(c["passed"] for c in checks.values())

    n_cum = len(pd.read_csv(TRIAL_LOG_PATH)) + 1
    dsr_u3 = GateEvaluator.compute_deflated_sharpe(
        sharpe=u3_1x["sharpe_ratio"], num_trials=n_cum, num_observations=u3_1x["n_obs"],
        skewness=u3_1x["skewness"], kurtosis=u3_1x["kurtosis"], var_sharpe=0.15, annualized=True,
    )
    commit_hash = get_git_commit_hash()[:7]
    strip = lambda d: {k: v for k, v in d.items() if k != "equity_curve"}

    out = {
        "code_commit": commit_hash,
        "protocol_sha256": seals["protocol_sha256"],
        "us_etf_panel_sha256": seals["us_etf_panel_sha256"],
        "cumulative_n": n_cum,
        "u3_dsr": round(float(dsr_u3), 4),
        "runs_1x": {"B0": strip(b0_1x), "U3_TREND": strip(u3_1x)},
        "runs_2x": {"B0": strip(b0_2x), "U3_TREND": strip(u3_2x)},
        "checks_p1_p8": checks,
        "all_p1_p8_passed": all_passed,
    }
    with open(RESULTS_JSON, "w", encoding="utf-8") as f:
        json.dump(out, f, indent=2)

    log_trial(commit_hash=commit_hash, script="run_us3_test.py", universe="US_ETF_5", kelly_fraction=0.25, lookback_days=200, cagr_pct=u3_1x["cagr_pct"], max_drawdown_pct=u3_1x["max_drawdown_pct"], sharpe_ratio=round(u3_1x["sharpe_ratio"], 2), is_holdout_opened=False, notes=f"US3 U3_TREND (200d SMA only, 2007-2022, N={n_cum}, DSR={dsr_u3:.4f}, ProtoSHA={seals['protocol_sha256'][:12]})")

    print("\n--- US3 CHECKS (P1-P8) ---")
    for k, v in checks.items():
        print(f"  {k:22s}: {'PASS' if v['passed'] else 'FAIL'} ({v['val']})")
    print(f"  VERDICT: {'PASS (Graduates to Alpaca Paper Shadow)' if all_passed else 'FAIL'}")


if __name__ == "__main__":
    main()
