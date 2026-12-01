import pandas as pd

from trading_system.scripts.run_us1_test import ALL_ASSETS, simulate_us_etf


def test_us3_trend_only_reduces_turnover_on_vol_spike():
    dates = pd.bdate_range("2018-01-01", periods=600)
    data = {}
    for idx, s in enumerate(ALL_ASSETS):
        px = [100.0 * ((1.0 + 0.0005 + idx * 0.0001) ** i) for i in range(len(dates))]
        data[f"{s}_open"] = px
        data[f"{s}_close"] = px
    panel = pd.DataFrame(data, index=dates)
    # Inject brief SPY vol spike without breaking 200-SMA
    panel.iloc[450:465, panel.columns.get_loc("SPY_close")] *= 0.94
    panel.iloc[450:465, panel.columns.get_loc("SPY_open")] *= 0.94

    u1 = simulate_us_etf(panel, sim_start="2019-06-01", sim_end="2020-04-01", mode="U1", force_vol_low=False)
    u3 = simulate_us_etf(panel, sim_start="2019-06-01", sim_end="2020-04-01", mode="U1", force_vol_low=True)
    assert u3["annual_turnover_pct"] <= u1["annual_turnover_pct"]
