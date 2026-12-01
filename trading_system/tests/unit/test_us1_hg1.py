import numpy as np
import pandas as pd
import pytest

from trading_system.scripts.run_us1_test import ALL_ASSETS, simulate_us_etf
from trading_system.scripts.run_hg1_test import simulate_india_core_hg1


def _make_us_panel(dates, drift=0.0005):
    data = {}
    for idx, s in enumerate(ALL_ASSETS):
        px = [100.0 * ((1.0 + drift + idx * 0.0001) ** i) for i in range(len(dates))]
        data[f"{s}_open"] = px
        data[f"{s}_close"] = px
    return pd.DataFrame(data, index=dates)


def _make_india_df(dates, drift=0.0004):
    return pd.DataFrame(
        {
            "NIFTY": [100.0 * ((1.0 + drift) ** i) for i in range(len(dates))],
            "MIDCAP": [100.0 * ((1.0 + drift * 1.1) ** i) for i in range(len(dates))],
            "MON100": [100.0 * ((1.0 + drift * 1.2) ** i) for i in range(len(dates))],
            "GOLD": [100.0 * ((1.0 + drift * 0.5) ** i) for i in range(len(dates))],
            "GILT": [100.0 * ((1.0 + 0.0002) ** i) for i in range(len(dates))],
        },
        index=dates,
    )


def test_us1_forced_trend_and_low_vol_equals_b0():
    dates = pd.bdate_range("2018-01-01", periods=600)
    panel = _make_us_panel(dates)
    b0 = simulate_us_etf(panel, sim_start="2019-06-01", sim_end="2020-04-01", mode="B0", cost_bps_per_side=10.0)
    u1 = simulate_us_etf(
        panel, sim_start="2019-06-01", sim_end="2020-04-01", mode="U1", cost_bps_per_side=10.0,
        force_all_trend_on=True, force_vol_low=True,
    )
    assert u1["cagr_pct"] == b0["cagr_pct"]
    assert u1["sharpe_ratio"] == b0["sharpe_ratio"]
    assert u1["max_drawdown_pct"] == b0["max_drawdown_pct"]


def test_us1_nan_raises_holdout_raises_and_2x_costs_worse():
    dates = pd.bdate_range("2018-01-01", periods=600)
    panel = _make_us_panel(dates)

    # 2x cost strictly worse (use B0 with monthly rebal or force a mid-window dip so trades occur)
    panel_dip = panel.copy()
    panel_dip.iloc[420:460, panel_dip.columns.get_loc("QQQ_close")] *= 0.70
    panel_dip.iloc[420:460, panel_dip.columns.get_loc("QQQ_open")] *= 0.70
    r1 = simulate_us_etf(panel_dip, sim_start="2019-06-01", sim_end="2020-04-01", mode="U1", cost_bps_per_side=10.0)
    r2 = simulate_us_etf(panel_dip, sim_start="2019-06-01", sim_end="2020-04-01", mode="U1", cost_bps_per_side=20.0)
    assert r2["cagr_pct"] < r1["cagr_pct"]

    # NaN price raises
    bad_panel = panel.copy()
    bad_panel.loc["2020-01-15", "SPY_close"] = np.nan
    with pytest.raises(ValueError, match="NaN"):
        simulate_us_etf(bad_panel, sim_start="2019-06-01", sim_end="2020-04-01", mode="U1")

    # Holdout date raises
    with pytest.raises(ValueError, match="HOLDOUT"):
        simulate_us_etf(panel, sim_start="2019-06-01", sim_end="2023-01-15", mode="U1")


def test_hg1_stress_off_equals_c0_and_2x_costs_worse():
    dates = pd.bdate_range("2018-01-01", periods=600)
    df = _make_india_df(dates)
    c0 = simulate_india_core_hg1(df, stress_cut_frac=0.0, cost_mult=1.0)
    h1_off = simulate_india_core_hg1(df, stress_cut_frac=0.50, cost_mult=1.0, force_stress_off=True)
    assert h1_off["cagr_pct"] == c0["cagr_pct"]
    assert h1_off["sharpe_ratio"] == c0["sharpe_ratio"]

    c0_2x = simulate_india_core_hg1(df, stress_cut_frac=0.0, cost_mult=2.0)
    assert c0_2x["cagr_pct"] < c0["cagr_pct"]

    df_bad = df.copy()
    df_bad.iloc[-5, 0] = np.nan
    with pytest.raises(ValueError, match="NaN"):
        simulate_india_core_hg1(df_bad, stress_cut_frac=0.50)
