import pandas as pd

from trading_system.scripts.run_us1_test import ALL_ASSETS, simulate_us_etf
from trading_system.scripts.run_us2_test import simulate_us2_drift_band


def _make_us_panel(dates):
    data = {}
    for idx, s in enumerate(ALL_ASSETS):
        px = [100.0 * ((1.0 + 0.0005 + idx * 0.0001) ** i) for i in range(len(dates))]
        data[f"{s}_open"] = px
        data[f"{s}_close"] = px
    return pd.DataFrame(data, index=dates)


def test_us2_zero_drift_band_matches_us1_and_reduces_turnover():
    dates = pd.bdate_range("2018-01-01", periods=600)
    panel = _make_us_panel(dates)
    u1 = simulate_us_etf(panel, sim_start="2019-06-01", sim_end="2020-04-01", mode="U1", cost_bps_per_side=10.0)
    u2_zero = simulate_us2_drift_band(panel, sim_start="2019-06-01", sim_end="2020-04-01", drift_band=0.0, cost_bps_per_side=10.0)
    assert u2_zero["cagr_pct"] == u1["cagr_pct"]
    assert u2_zero["sharpe_ratio"] == u1["sharpe_ratio"]

    u2_band = simulate_us2_drift_band(panel, sim_start="2019-06-01", sim_end="2020-04-01", drift_band=0.10, cost_bps_per_side=10.0)
    assert u2_band["annual_turnover_pct"] <= u1["annual_turnover_pct"]
