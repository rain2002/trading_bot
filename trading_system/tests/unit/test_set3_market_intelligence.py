"""Unit tests for Set 3: Market Intelligence & Multi-Strategy Portfolio (Tasks 13-18)."""

import numpy as np
import pandas as pd
import pytest

from trading_system.app.portfolio.market_intelligence import (
    ProbabilisticRegimeEngine,
    REGIMES,
    RegimeTransitionController,
    allocate_multi_strategy_portfolio,
    apply_portfolio_risk_and_liquidity_overlay,
    map_regimes_to_strategy_budgets,
)


def test_task13_probabilistic_regime_engine_distributions():
    engine = ProbabilisticRegimeEngine()
    # Bull trend series
    bull_px = pd.Series(100.0 * np.cumprod(1.0 + np.full(80, 0.003)))
    probs_bull = engine.estimate_probabilities(bull_px)
    assert set(probs_bull.keys()) == set(REGIMES)
    assert sum(probs_bull.values()) == pytest.approx(1.0, abs=1e-4)
    assert probs_bull["BULL_TREND"] > probs_bull["CRISIS"]

    # Crisis drawdown + high vol series
    rng = np.random.default_rng(1)
    crash_rets = np.concatenate([np.zeros(40), np.full(20, -0.02) + rng.normal(0, 0.03, 20)])
    crash_px = pd.Series(100.0 * np.cumprod(1.0 + crash_rets))
    probs_crisis = engine.estimate_probabilities(crash_px)
    assert sum(probs_crisis.values()) == pytest.approx(1.0, abs=1e-4)
    assert probs_crisis["CRISIS"] + probs_crisis["BEAR_TREND"] + probs_crisis["HIGH_VOL"] > 0.5


def test_task14_and_task15_smoothing_hysteresis_and_strategy_mapping():
    ctrl = RegimeTransitionController(ema_alpha=0.25, switch_margin=0.10)
    p1 = {r: (0.7 if r == "BULL_TREND" else 0.06) for r in REGIMES}
    _, dom1 = ctrl.update(p1)
    assert dom1 == "BULL_TREND"

    # Small noisy spike in SIDEWAYS shouldn't immediately flip dominant regime
    p2 = {r: (0.40 if r == "SIDEWAYS" else (0.35 if r == "BULL_TREND" else 0.0625)) for r in REGIMES}
    smoothed, dom2 = ctrl.update(p2)
    assert dom2 == "BULL_TREND"

    budgets = map_regimes_to_strategy_budgets(smoothed, eligible_families=["trend_momentum", "mean_reversion", "macro_asset_allocation"])
    assert sum(budgets.values()) == pytest.approx(1.0, abs=1e-4)
    assert "breakout" not in budgets


def test_task16_and_task17_risk_budgeted_allocator_and_correlation_penalty():
    rng = np.random.default_rng(11)
    base = rng.normal(0.0005, 0.01, size=120)
    # s1 and s2 are ~0.98 correlated; s3 is uncorrelated
    df_rets = pd.DataFrame({
        "trend_momentum": base,
        "breakout": base * 0.95 + rng.normal(0, 0.001, size=120),
        "macro_asset_allocation": rng.normal(0.0004, 0.01, size=120),
    })
    budgets = {"trend_momentum": 0.34, "breakout": 0.33, "macro_asset_allocation": 0.33}
    weights = allocate_multi_strategy_portfolio(budgets, df_rets, max_strategy_weight=0.50, max_pair_corr=0.75)
    assert sum(weights.values()) == pytest.approx(1.0, abs=1e-3)
    # Uncorrelated strategy should receive more weight than either correlated momentum/breakout twin
    assert weights["macro_asset_allocation"] > weights["trend_momentum"]


def test_task18_portfolio_drawdown_and_liquidity_overlay():
    target = {"NIFTYBEES.NS": 0.60, "ILLIQUID.NS": 0.40}
    adv = {"NIFTYBEES.NS": 1_000_000_000.0, "ILLIQUID.NS": 100_000.0}
    # With NAV=100,000 and max_adv_participation=0.05, ILLIQUID.NS is capped at (100_000*0.05)/100_000 = 0.05
    out = apply_portfolio_risk_and_liquidity_overlay(target, adv, portfolio_nav=100_000.0, cro_exposure_scale=0.5)
    assert out["NIFTYBEES.NS"] == pytest.approx(0.30)
    assert out["ILLIQUID.NS"] == pytest.approx(0.05)

    # Halted CRO (scale=0.0) zeroes all weights
    halted = apply_portfolio_risk_and_liquidity_overlay(target, adv, portfolio_nav=100_000.0, cro_exposure_scale=0.0)
    assert halted == {}

    # Missing or NaN ADV must fail closed (zero weight, never uncapped)
    missing_adv = apply_portfolio_risk_and_liquidity_overlay(
        {"NIFTYBEES.NS": 0.5, "MISSING_ADV.NS": 0.5},
        {"NIFTYBEES.NS": 1_000_000_000.0},
        portfolio_nav=100_000.0,
    )
    assert "MISSING_ADV.NS" not in missing_adv


def test_set3_hardening_dwell_short_fallback_and_brier():
    ctrl = RegimeTransitionController(ema_alpha=0.5, switch_margin=0.05, min_dwell_bars=3)
    p_bull = {r: (0.8 if r == "BULL_TREND" else 0.04) for r in REGIMES}
    p_bear = {r: (0.8 if r == "BEAR_TREND" else 0.04) for r in REGIMES}
    _, d1 = ctrl.update(p_bull)
    _, d2 = ctrl.update(p_bear)
    assert d1 == "BULL_TREND" and d2 == "BULL_TREND"  # Blocked by min_dwell_bars=3
    _, d3 = ctrl.update(p_bear)
    assert d3 == "BULL_TREND"  # Still bar 2->3 check
    _, d4 = ctrl.update(p_bear)
    assert d4 == "BEAR_TREND"  # Allowed after dwell >= 3

    # Short-history fallback (< 20 bars) still enforces max_strategy_weight and gross_cap
    short_df = pd.DataFrame({"A": [0.01] * 5, "B": [0.01] * 5})
    w_short = allocate_multi_strategy_portfolio({"A": 0.90, "B": 0.10}, short_df, max_strategy_weight=0.60, gross_cap=0.80)
    assert w_short["A"] <= 0.60 + 1e-6
    assert sum(w_short.values()) <= 0.80 + 1e-6

    brier = ProbabilisticRegimeEngine.compute_brier_score([p_bull], ["BULL_TREND"])
    assert 0.0 <= brier < 0.1

    # Invalid probabilities and invalid bounds must fail closed
    with pytest.raises(ValueError, match="must sum to 1.0"):
        ProbabilisticRegimeEngine.compute_brier_score([{"BULL_TREND": 0.5}], ["BULL_TREND"])
    with pytest.raises(ValueError, match="max_pair_corr"):
        allocate_multi_strategy_portfolio({"A": 1.0}, short_df, max_pair_corr=1.5)
    with pytest.raises(ValueError, match="max_adv_participation"):
        apply_portfolio_risk_and_liquidity_overlay({"A": 1.0}, {"A": 1000.0}, 100.0, max_adv_participation=1.5)

    # RegimeTransitionController state persistence across restarts
    import tempfile
    import os
    tf = tempfile.NamedTemporaryFile(suffix=".json", delete=False)
    tf.close()
    try:
        c1 = RegimeTransitionController(state_file=tf.name, min_dwell_bars=3)
        c1.update(p_bull)
        c2 = RegimeTransitionController(state_file=tf.name, min_dwell_bars=3)
        assert c2.dominant_regime == "BULL_TREND"
        assert c2.bars_in_regime == 1
    finally:
        os.unlink(tf.name)


def test_set3_regime_controller_rejects_invalid_probs_and_corrupt_state(tmp_path):
    ctrl = RegimeTransitionController()
    bad_probs = {r: 0.5 for r in REGIMES}  # sums to 2.5
    with pytest.raises(ValueError, match="must sum to 1.0"):
        ctrl.update(bad_probs)

    corrupt_path = tmp_path / "corrupt_regime.json"
    corrupt_path.write_text('{"dominant_regime": "INVALID_REGIME", "bars_in_regime": 0}', encoding="utf-8")
    with pytest.raises(ValueError, match="FAIL_CLOSED"):
        RegimeTransitionController(state_file=str(corrupt_path))

    # Truncated/partially written JSON state file must fail closed
    truncated_path = tmp_path / "truncated_regime.json"
    truncated_path.write_text('{"dominant_regime": "BULL_TREND", "bars_in', encoding="utf-8")
    with pytest.raises(Exception):
        RegimeTransitionController(state_file=str(truncated_path))


def _regime_worker(state_file: str, regime_name: str, steps: int) -> None:
    from trading_system.app.portfolio.market_intelligence import REGIMES, RegimeTransitionController

    ctrl = RegimeTransitionController(state_file=state_file, min_dwell_bars=1)
    probs = {r: (0.8 if r == regime_name else 0.04) for r in REGIMES}
    for _ in range(steps):
        ctrl.update(probs)


def test_set3_regime_controller_multiprocess_concurrency(tmp_path):
    import multiprocessing as mp

    state_file = str(tmp_path / "mp_regime.json")
    ctx = mp.get_context("spawn")
    p1 = ctx.Process(target=_regime_worker, args=(state_file, "BULL_TREND", 5))
    p2 = ctx.Process(target=_regime_worker, args=(state_file, "BEAR_TREND", 5))
    p1.start()
    p2.start()
    p1.join(timeout=30)
    p2.join(timeout=30)
    assert p1.exitcode == 0
    assert p2.exitcode == 0

    reloaded = RegimeTransitionController(state_file=state_file, min_dwell_bars=1)
    assert reloaded.dominant_regime in REGIMES
    assert reloaded.bars_in_regime >= 0
    assert reloaded.update_count == 10

    # Orphaned .tmp file from an interrupted write does not corrupt persisted state
    with open(f"{state_file}.tmp", "w", encoding="utf-8") as tf:
        tf.write("{partial")
    reloaded2 = RegimeTransitionController(state_file=state_file, min_dwell_bars=1)
    assert reloaded2.update_count == 10


def _abrupt_lock_holder(state_file: str) -> None:
    import time
    from trading_system.app.bots.recovery_integrity import _file_lock

    with _file_lock(state_file, timeout_s=2.0, stale_after_s=0.2):
        time.sleep(5.0)


def test_set3_regime_controller_forced_termination_lock_recovery(tmp_path):
    import multiprocessing as mp
    import time

    state_file = str(tmp_path / "killed_regime.json")
    c_init = RegimeTransitionController(state_file=state_file, min_dwell_bars=1)
    c_init.update({r: (0.8 if r == "BULL_TREND" else 0.04) for r in REGIMES})

    ctx = mp.get_context("spawn")
    holder = ctx.Process(target=_abrupt_lock_holder, args=(state_file,))
    holder.start()
    time.sleep(0.4)
    holder.kill()
    holder.join(timeout=5)

    # Wait past stale_after_s and verify controller recovers & increments update_count cleanly
    time.sleep(0.3)
    from trading_system.app.bots.recovery_integrity import _file_lock
    with _file_lock(state_file, timeout_s=2.0, stale_after_s=0.2):
        pass
    c_after = RegimeTransitionController(state_file=state_file, min_dwell_bars=1)
    c_after.update({r: (0.8 if r == "BEAR_TREND" else 0.04) for r in REGIMES})
    assert c_after.update_count == 2

    # Repeated orphaned .tmp writes across consecutive updates never corrupt state
    for i in range(3):
        with open(f"{state_file}.tmp", "w", encoding="utf-8") as tf:
            tf.write(f"{{corrupt_{i}")
        c_after.update({r: (0.8 if r == "BULL_TREND" else 0.04) for r in REGIMES})
    assert RegimeTransitionController(state_file=state_file, min_dwell_bars=1).update_count == 5




