"""Unit tests for Stage 2 Step 1: Versioned Signal Registry & Evaluation Harness."""

import numpy as np
import pandas as pd
import pytest

from trading_system.app.research.signal_registry import (
    SignalRecord,
    SignalRegistry,
    compute_incremental_oos_contribution,
    compute_signal_correlation_matrix,
    detect_signal_decay,
    evaluate_regime_conditioned_ic,
    evaluate_signal_ic,
    find_redundant_signal_pairs,
)


def _sample_record(stage: str = "discovered", version: str = "1.0.0", formula: str = "close/close.shift(20)-1") -> SignalRecord:
    return SignalRecord(
        signal_id="SIG-MOM-20",
        version=version,
        name="20d Momentum",
        hypothesis="Short-term momentum persists over 5d horizon",
        formula=formula,
        params={"lookback": 20},
        asset_class="EQUITY_ETF",
        horizon_bars=5,
        data_vintage_hash="v2026-12-01",
        stage=stage,
    )


def test_signal_registry_immutability_and_lifecycle(tmp_path):
    reg = SignalRegistry(str(tmp_path / "signals.db"))
    rec = _sample_record()
    fp1 = reg.register(rec, actor="researcher")
    assert reg.register(rec, actor="researcher") == fp1

    # Conflicting formula under same (signal_id, version) fails closed
    with pytest.raises(ValueError, match="different immutable fingerprint"):
        reg.register(_sample_record(formula="close/close.shift(60)-1"), actor="researcher")

    # Cannot register directly into privileged stage
    with pytest.raises(ValueError, match="privileged stage"):
        reg.register(SignalRecord(**{**rec.__dict__, "signal_id": "SIG-BAD", "stage": "approved"}))

    # Cannot skip stages
    with pytest.raises(ValueError, match="Invalid lifecycle transition"):
        reg.transition_stage("SIG-MOM-20", "1.0.0", "paper", actor="rain2002", authorized_approvers=["rain2002"])

    # Walk valid non-privileged transitions
    reg.transition_stage("SIG-MOM-20", "1.0.0", "registered", actor="researcher")
    reg.transition_stage("SIG-MOM-20", "1.0.0", "research", actor="researcher")

    # Privileged transition requires authorized human approver & validation metrics
    with pytest.raises(PermissionError, match="Unauthorized actor"):
        reg.transition_stage(
            "SIG-MOM-20", "1.0.0", "validated", actor="intruder",
            authorized_approvers=["rain2002"], validation_metrics={"rank_ic": 0.05},
        )
    with pytest.raises(ValueError, match="validation_metrics"):
        reg.transition_stage(
            "SIG-MOM-20", "1.0.0", "validated", actor="rain2002",
            authorized_approvers=["rain2002"], validation_metrics=None,
        )

    reg.transition_stage(
        "SIG-MOM-20", "1.0.0", "validated", actor="rain2002",
        authorized_approvers=["rain2002"], validation_metrics={"rank_ic": 0.05},
    )
    reg.transition_stage(
        "SIG-MOM-20", "1.0.0", "paper", actor="rain2002",
        authorized_approvers=["rain2002"], validation_metrics={"rank_ic": 0.05},
    )
    reg.transition_stage(
        "SIG-MOM-20", "1.0.0", "approved", actor="rain2002",
        authorized_approvers=["rain2002"], validation_metrics={"net_sharpe": 1.1},
    )
    reg.transition_stage("SIG-MOM-20", "1.0.0", "monitored", actor="researcher")
    reg.transition_stage("SIG-MOM-20", "1.0.0", "degraded", actor="researcher")
    reg.transition_stage("SIG-MOM-20", "1.0.0", "retired", actor="rain2002", authorized_approvers=["rain2002"])

    # Retired is terminal
    with pytest.raises(ValueError, match="Invalid lifecycle transition"):
        reg.transition_stage("SIG-MOM-20", "1.0.0", "monitored", actor="rain2002", authorized_approvers=["rain2002"])

    history = reg.get_lifecycle_history("SIG-MOM-20", "1.0.0")
    assert len(history) == 9
    assert history[-1]["to_stage"] == "retired"


def test_signal_evaluation_holdout_guard_ic_corr_regime_and_decay(tmp_path):
    reg = SignalRegistry(str(tmp_path / "signals.db"))
    reg.register(_sample_record())
    holdout = pd.Timestamp("2025-01-01")

    # Recording evaluation touching holdout fails closed
    with pytest.raises(RuntimeError, match="locked holdout"):
        reg.record_evaluation("SIG-MOM-20", "1.0.0", {"rank_ic": 0.04}, holdout, pd.Timestamp("2025-01-01"))
    reg.record_evaluation("SIG-MOM-20", "1.0.0", {"rank_ic": 0.04}, holdout, pd.Timestamp("2024-12-31"))

    rng = np.random.default_rng(42)
    dates = pd.bdate_range("2023-01-02", periods=200)
    sig = pd.Series(rng.normal(0.0, 1.0, size=len(dates)), index=dates)
    fwd = pd.Series(0.002 * sig.to_numpy() + rng.normal(0.0, 0.008, size=len(dates)), index=dates)

    ic_rep = evaluate_signal_ic(sig, fwd, holdout_start=holdout, cost_bps_one_way=10.0)
    assert ic_rep["pearson_ic"] > 0.05
    assert ic_rep["rank_ic"] > 0.05
    assert ic_rep["gross_ann_return"] > ic_rep["net_ann_return"]

    # Holdout date in series fails closed
    holdout_dates = pd.bdate_range("2024-12-20", periods=20)
    with pytest.raises(RuntimeError, match="locked holdout"):
        evaluate_signal_ic(
            pd.Series(rng.normal(size=20), index=holdout_dates),
            pd.Series(rng.normal(size=20), index=holdout_dates),
            holdout_start=holdout,
        )

    # Redundancy / correlation matrix
    sig_dup = sig * 0.95 + pd.Series(rng.normal(0.0, 0.05, size=len(dates)), index=dates)
    sig_orth = pd.Series(rng.normal(0.0, 1.0, size=len(dates)), index=dates)
    corr = compute_signal_correlation_matrix({"A": sig, "B": sig_dup, "C": sig_orth}, holdout_start=holdout)
    pairs = find_redundant_signal_pairs(corr, threshold=0.70)
    assert any(p[0] == "A" and p[1] == "B" for p in pairs)
    assert not any("C" in (p[0], p[1]) for p in pairs)

    # Incremental OOS contribution
    base_ret = pd.Series(rng.normal(0.0002, 0.01, size=len(dates)), index=dates)
    cand_ret = pd.Series(0.0012 + rng.normal(0.0, 0.006, size=len(dates)), index=dates)
    contrib = compute_incremental_oos_contribution(base_ret, cand_ret, holdout_start=holdout, blend_weight=0.3)
    assert contrib["marginal_sharpe"] > 0.0

    # Regime-conditioned IC
    regimes = pd.Series(["BULL" if i < 100 else "BEAR" for i in range(len(dates))], index=dates)
    reg_ic = evaluate_regime_conditioned_ic(sig, fwd, regimes, holdout_start=holdout)
    assert set(reg_ic.keys()) == {"BULL", "BEAR"}
    assert reg_ic["BULL"]["observations"] == 100

    # Decay detection: flip relationship in final 60 bars -> DEGRADED
    fwd_decay = fwd.copy()
    fwd_decay.iloc[-60:] = -0.002 * sig.iloc[-60:].to_numpy() + rng.normal(0.0, 0.008, size=60)
    decay = detect_signal_decay(sig, fwd_decay, holdout_start=holdout, rolling_window=60)
    assert decay["status"] == "DEGRADED"
    assert decay["recent_ic"] < 0.0
