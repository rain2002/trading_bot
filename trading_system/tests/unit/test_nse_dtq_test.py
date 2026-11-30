import numpy as np
import pandas as pd
import pytest

from trading_system.scripts.run_nse_dtq_test import (
    compute_dtq_signal,
    simulate_s2_dtq,
)


def test_dtq_nan_rules_and_no_fill():
    dates = pd.bdate_range("2020-01-01", periods=260)
    df = pd.DataFrame({"AAA": [50.0] * 260, "BBB": [50.0] * 260, "CCC": [50.0] * 260}, index=dates)

    # BBB has 1 NaN inside the last 20 days -> must produce NaN at the end
    df.loc[dates[-5], "BBB"] = np.nan
    # CCC has only 190 valid values in last 250 days -> must produce NaN at the end
    df.loc[dates[:70], "CCC"] = np.nan

    dtq = compute_dtq_signal(df)
    assert pytest.approx(dtq.loc[dates[-1], "AAA"], rel=1e-6) == 1.0
    assert np.isnan(dtq.loc[dates[-1], "BBB"])
    assert np.isnan(dtq.loc[dates[-1], "CCC"])


def test_holdout_date_guard_aborts():
    dates = pd.bdate_range("2022-01-01", periods=30)
    empty = pd.DataFrame({"AAA": [100.0] * 30}, index=dates)
    bench = pd.DataFrame({"close": [100.0] * 30, "sma200": [90.0] * 30}, index=dates)
    with pytest.raises(ValueError, match="HOLDOUT VIOLATION"):
        simulate_s2_dtq(
            empty, empty, empty, bench, empty, empty, empty, empty, empty,
            None, "2022-01-01", "2023-01-15",
        )


def test_threshold_zero_matches_baseline_and_2x_costs_worse():
    dates = pd.bdate_range("2018-01-01", periods=500)
    # Create an uptrending stock so S2 enters and trades
    px = pd.Series([100.0 * (1.0015 ** i) for i in range(500)], index=dates)
    close_df = pd.DataFrame({"AAA": px}, index=dates)
    open_df = close_df.copy()
    turnover_df = pd.DataFrame({"AAA": [50_000_000.0] * 500}, index=dates)
    bench_df = pd.DataFrame({"close": [10000.0] * 500, "sma200": [9000.0] * 500}, index=dates)
    mult_df = pd.DataFrame({"AAA": [1.0] * 500}, index=dates)
    med_to = turnover_df.rolling(60, min_periods=5).median()
    seas = pd.DataFrame({"AAA": np.arange(1, 501)}, index=dates)
    sma150 = close_df.rolling(150, min_periods=112).mean()
    dtq_df = pd.DataFrame({"AAA": [1.05] * 500}, index=dates)

    base = simulate_s2_dtq(
        close_df, open_df, turnover_df, bench_df, mult_df, close_df, med_to, seas, sma150,
        dtq_df, str(dates[260].date()), str(dates[-1].date()), dtq_threshold=None,
    )
    t0 = simulate_s2_dtq(
        close_df, open_df, turnover_df, bench_df, mult_df, close_df, med_to, seas, sma150,
        dtq_df, str(dates[260].date()), str(dates[-1].date()), dtq_threshold=0.0,
    )
    assert base["cagr_pct"] == t0["cagr_pct"]
    assert base["sharpe_ratio"] == t0["sharpe_ratio"]
    assert t0["blocked_candidates"] == 0

    cost2x = simulate_s2_dtq(
        close_df, open_df, turnover_df, bench_df, mult_df, close_df, med_to, seas, sma150,
        dtq_df, str(dates[260].date()), str(dates[-1].date()), dtq_threshold=0.0,
        buy_friction_bps=54.0, sell_friction_bps=51.0, dp_fee_rupees=31.86,
    )
    assert cost2x["cagr_pct"] < t0["cagr_pct"]


def test_random_control_blocks_target_share():
    dates = pd.bdate_range("2018-01-01", periods=500)
    # 40 uptrending stocks so > 50 candidates appear before slots fill
    cols = {f"S{i:02d}": [100.0 * (1.0015 ** d) for d in range(500)] for i in range(40)}
    close_df = pd.DataFrame(cols, index=dates)
    open_df = close_df.copy()
    turnover_df = pd.DataFrame({k: [50_000_000.0] * 500 for k in cols}, index=dates)
    bench_df = pd.DataFrame({"close": [10000.0] * 500, "sma200": [9000.0] * 500}, index=dates)
    mult_df = pd.DataFrame({k: [1.0] * 500 for k in cols}, index=dates)
    med_to = turnover_df.rolling(60, min_periods=5).median()
    seas = pd.DataFrame({k: np.arange(1, 501) for k in cols}, index=dates)
    sma150 = close_df.rolling(150, min_periods=112).mean()

    rng = np.random.default_rng(20261129)
    res = simulate_s2_dtq(
        close_df, open_df, turnover_df, bench_df, mult_df, close_df, med_to, seas, sma150,
        None, str(dates[260].date()), str(dates[-1].date()),
        random_block_prob=0.40, rng=rng,
    )
    assert res["total_candidates"] >= 30
    assert abs(res["block_share"] - 0.40) < 0.12
