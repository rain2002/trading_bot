import numpy as np
import pandas as pd

from trading_system.scripts.run_us_qc_long6_alpaca import (
    compute_qc_long6_rankings,
    compute_rebalance_orders,
    evaluate_spy_regime,
    select_with_buffer,
)


def test_evaluate_spy_regime_risk_off_and_recovery():
    # 210 days uptrend -> Risk-ON (False)
    up = pd.Series(np.linspace(100.0, 150.0, 220))
    assert evaluate_spy_regime(up) is False

    # Sharp 10-day drop below 200-SMA -> Risk-OFF (True)
    down = pd.Series(list(np.linspace(100.0, 150.0, 210)) + [115.0, 114.0, 113.0, 112.0])
    assert evaluate_spy_regime(down) is True


def test_compute_qc_long6_rankings_and_buffer():
    rng = np.random.default_rng(42)
    dates = pd.bdate_range("2025-01-01", periods=260)
    close_data = {}
    vol_data = {}
    quality_meta = {}
    for i in range(25):
        sym = f"STK{i:02d}"
        drift = 0.0002 + i * 0.00015
        rets = rng.normal(drift, 0.012, size=len(dates))
        close_data[sym] = 50.0 * np.cumprod(1.0 + rets)
        vol_data[sym] = np.full(len(dates), 1_000_000.0)
        quality_meta[sym] = {"roe": 0.18, "gm": 0.45, "de": 0.5, "mcap": 20_000_000_000.0}

    close_df = pd.DataFrame(close_data, index=dates)
    vol_df = pd.DataFrame(vol_data, index=dates)

    mom_ranked, lowvol_ranked, _ = compute_qc_long6_rankings(close_df, vol_df, quality_meta=quality_meta)
    assert len(mom_ranked) == 20
    assert len(lowvol_ranked) == 20

    # STK00 held and inside top-20 buffer should be retained when selecting top 10
    held = [mom_ranked[15]]
    selected = select_with_buffer(mom_ranked, held, top_n=10, buffer_n=20)
    assert len(selected) == 10
    assert mom_ranked[15] in selected


def test_compute_rebalance_orders_sells_first_then_cash_capped_buys():
    selected = [f"S{i}" for i in range(10)]
    prices = {f"S{i}": 100.0 for i in range(10)}
    prices["OLD"] = 100.0

    # When an exited stock is held, only sells are returned first
    sells, buys = compute_rebalance_orders(
        selected=selected,
        positions={"OLD": 50.0},
        prices=prices,
        equity=100_000.0,
        settled_cash=95_000.0,
    )
    assert len(sells) == 1 and sells[0]["symbol"] == "OLD" and sells[0]["quantity"] == 50
    assert buys == []

    # Once exited stocks are gone, buys stay within 94% gross / 5.5% cash buffer
    sells2, buys2 = compute_rebalance_orders(
        selected=selected,
        positions={},
        prices=prices,
        equity=100_000.0,
        settled_cash=100_000.0,
    )
    assert sells2 == []
    assert len(buys2) == 10
    total_spend = sum(o["quantity"] * o["price_hint"] for o in buys2)
    assert total_spend <= 94_500.0
