"""Hardened regression tests for Stage 2 Step 1: Signal Registry Integrity."""

from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from trading_system.app.research.signal_registry import (
    ApprovalToken,
    SignalAuthorizationPolicy,
    SignalRecord,
    SignalRegistry,
    compute_incremental_oos_contribution,
    compute_signal_correlation_matrix,
    compute_signal_fingerprint,
    detect_signal_decay,
    evaluate_regime_conditioned_ic,
    evaluate_signal_ic,
    find_redundant_signal_pairs,
    resolve_annualization_factor,
)


def _rec(**overrides) -> SignalRecord:
    base = dict(
        signal_id="SIG-MOM-20",
        version="1.0.0",
        name="20d Momentum",
        hypothesis="Short-term momentum persists over 5d horizon",
        formula="close/close.shift(20)-1",
        params={"lookback": 20, "clip": 3.0},
        asset_class="EQUITY_ETF",
        timeframe="EOD",
        observation_frequency="daily",
        horizon_bars=5,
        required_data=("close", "volume"),
        data_vintage_hash="v2026-12-01",
        stage="discovered",
    )
    base.update(overrides)
    return SignalRecord(**base)


def _token(signal_id: str, version: str, stage: str, approver: str = "rain2002", tid: str = "tok-1", expired: bool = False) -> ApprovalToken:
    now = datetime.now(timezone.utc)
    return ApprovalToken(
        token_id=tid,
        approver_id=approver,
        scope=f"{signal_id}@{version}:{stage}",
        issued_at=now - timedelta(hours=2 if expired else 0, minutes=1),
        expires_at=now - timedelta(hours=1) if expired else now + timedelta(hours=1),
    )


def test_signal_fingerprint_covers_all_immutable_fields():
    r0 = _rec()
    fp0 = compute_signal_fingerprint(r0)
    # Canonical ordering independence
    r_reorder = _rec(params={"clip": 3.0, "lookback": 20}, required_data=("volume", "close"))
    assert compute_signal_fingerprint(r_reorder) == fp0

    # Changing any meaning-affecting field changes fingerprint
    for field_override in [
        {"signal_id": "SIG-OTHER"},
        {"version": "1.0.1"},
        {"hypothesis": "Different hypothesis"},
        {"formula": "close/close.shift(10)-1"},
        {"params": {"lookback": 10, "clip": 3.0}},
        {"asset_class": "BOND_ETF"},
        {"timeframe": "1H"},
        {"observation_frequency": "hourly"},
        {"horizon_bars": 10},
        {"required_data": ("close",)},
        {"data_vintage_hash": "v2026-12-15"},
    ]:
        assert compute_signal_fingerprint(_rec(**field_override)) != fp0


def test_trusted_authorization_boundary_and_replay_protection(tmp_path):
    # Registry WITHOUT trusted policy blocks privileged transitions
    reg_no_policy = SignalRegistry(str(tmp_path / "no_pol.db"))
    reg_no_policy.register(_rec(), requested_by="r1") if False else reg_no_policy.register(_rec())
    reg_no_policy.transition_stage("SIG-MOM-20", "1.0.0", "registered", requested_by="researcher")
    reg_no_policy.transition_stage("SIG-MOM-20", "1.0.0", "research", requested_by="researcher")
    with pytest.raises(PermissionError, match="No trusted SignalAuthorizationPolicy"):
        reg_no_policy.transition_stage(
            "SIG-MOM-20", "1.0.0", "validated", requested_by="researcher",
            approval_token=_token("SIG-MOM-20", "1.0.0", "validated"),
            validation_metrics={"rank_ic": 0.05},
        )

    policy = SignalAuthorizationPolicy({"rain2002": {"validated", "paper", "approved", "retired"}})
    reg = SignalRegistry(str(tmp_path / "signals.db"), authorization_policy=policy)
    reg.register(_rec())
    reg.transition_stage("SIG-MOM-20", "1.0.0", "registered", requested_by="researcher")
    reg.transition_stage("SIG-MOM-20", "1.0.0", "research", requested_by="researcher")

    # Missing token
    with pytest.raises(PermissionError, match="Valid ApprovalToken required"):
        reg.transition_stage("SIG-MOM-20", "1.0.0", "validated", requested_by="researcher", validation_metrics={"rank_ic": 0.05})
    # Unknown approver
    with pytest.raises(PermissionError, match="Unknown or untrusted approver"):
        reg.transition_stage(
            "SIG-MOM-20", "1.0.0", "validated", requested_by="researcher",
            approval_token=_token("SIG-MOM-20", "1.0.0", "validated", approver="hacker", tid="t-h"),
            validation_metrics={"rank_ic": 0.05},
        )
    # Self-approval prohibited
    with pytest.raises(PermissionError, match="Self-approval"):
        reg.transition_stage(
            "SIG-MOM-20", "1.0.0", "validated", requested_by="rain2002",
            approval_token=_token("SIG-MOM-20", "1.0.0", "validated", approver="rain2002", tid="t-self"),
            validation_metrics={"rank_ic": 0.05},
        )
    # Invalid scope
    with pytest.raises(PermissionError, match="Invalid approval scope"):
        reg.transition_stage(
            "SIG-MOM-20", "1.0.0", "validated", requested_by="researcher",
            approval_token=_token("SIG-MOM-20", "1.0.0", "approved", tid="t-scope"),
            validation_metrics={"rank_ic": 0.05},
        )
    # Expired token
    with pytest.raises(PermissionError, match="expired"):
        reg.transition_stage(
            "SIG-MOM-20", "1.0.0", "validated", requested_by="researcher",
            approval_token=_token("SIG-MOM-20", "1.0.0", "validated", tid="t-exp", expired=True),
            validation_metrics={"rank_ic": 0.05},
        )

    # Valid transition succeeds and consumes token
    tok_valid = _token("SIG-MOM-20", "1.0.0", "validated", tid="t-ok-1")
    out = reg.transition_stage(
        "SIG-MOM-20", "1.0.0", "validated", requested_by="researcher",
        approval_token=tok_valid, validation_metrics={"rank_ic": 0.05},
    )
    assert out["stage"] == "validated"

    # Replaying same token fails closed
    reg.transition_stage("SIG-MOM-20", "1.0.0", "research", requested_by="researcher")
    with pytest.raises(PermissionError, match="already used"):
        reg.transition_stage(
            "SIG-MOM-20", "1.0.0", "validated", requested_by="researcher",
            approval_token=tok_valid, validation_metrics={"rank_ic": 0.05},
        )


def test_forward_return_holdout_leakage_and_timezone_boundaries():
    rng = np.random.default_rng(7)
    holdout = pd.Timestamp("2025-01-01T00:00:00Z")
    dates = pd.bdate_range("2024-11-01", periods=30, tz="UTC")
    sig = pd.Series(rng.normal(size=len(dates)), index=dates)
    fwd = pd.Series(0.002 * sig.to_numpy() + rng.normal(0.0, 0.005, size=len(dates)), index=dates)
    labels_ok = dates + pd.Timedelta(days=1)

    # Signal & label end strictly before holdout -> accepted
    res = evaluate_signal_ic(sig, fwd, label_end_timestamps=labels_ok, holdout_start=holdout, observation_frequency="daily")
    assert res["observations"] == 30

    # Timezone conversion equivalence (EST/America/New_York -> UTC)
    sig_ny = pd.Series(sig.to_numpy(), index=dates.tz_convert("America/New_York"))
    fwd_ny = pd.Series(fwd.to_numpy(), index=dates.tz_convert("America/New_York"))
    lbl_ny = labels_ok.tz_convert("America/New_York")
    res_ny = evaluate_signal_ic(sig_ny, fwd_ny, label_end_timestamps=lbl_ny, holdout_start=holdout, observation_frequency="daily")
    assert res_ny["pearson_ic"] == pytest.approx(res["pearson_ic"])

    # Signal before holdout, label crossing INTO holdout -> rejected
    labels_cross = labels_ok.copy()
    labels_cross = labels_cross[:-1].append(pd.DatetimeIndex([pd.Timestamp("2025-01-02T00:00:00Z")]))
    with pytest.raises(RuntimeError, match="crossed into locked holdout"):
        evaluate_signal_ic(sig, fwd, label_end_timestamps=labels_cross, holdout_start=holdout, observation_frequency="daily")

    # Missing label_end_timestamps -> rejected
    with pytest.raises(ValueError, match="Missing label_end_timestamps"):
        evaluate_signal_ic(sig, fwd, label_end_timestamps=None, holdout_start=holdout, observation_frequency="daily")  # type: ignore[arg-type]

    # Unsupported observation frequency -> rejected
    with pytest.raises(ValueError, match="Unsupported or ambiguous observation_frequency"):
        resolve_annualization_factor("tick_maybe")


def test_incremental_contribution_and_statistically_aware_decay():
    rng = np.random.default_rng(99)
    holdout = pd.Timestamp("2025-01-01T00:00:00Z")
    dates = pd.bdate_range("2023-01-02", periods=200, tz="UTC")
    sig = pd.Series(rng.normal(size=len(dates)), index=dates)
    fwd = pd.Series(0.003 * sig.to_numpy() + rng.normal(0.0, 0.005, size=len(dates)), index=dates)
    lbl = dates + pd.Timedelta(days=1)

    # Insufficient sample size returns INSUFFICIENT_EVIDENCE (never auto-retire)
    insuff = detect_signal_decay(sig.iloc[:40], fwd.iloc[:40], lbl[:40], holdout_start=holdout, rolling_window=60)
    assert insuff["status"] == "INSUFFICIENT_EVIDENCE"

    # Strong flip in final 60 bars -> statistically significant DEGRADED
    fwd_bad = fwd.copy()
    fwd_bad.iloc[-60:] = -0.004 * sig.iloc[-60:].to_numpy() + rng.normal(0.0, 0.004, size=60)
    deg = detect_signal_decay(sig, fwd_bad, lbl, holdout_start=holdout, rolling_window=60, multiple_testing_trials=2)
    assert deg["status"] == "DEGRADED"
    assert deg["z_score"] < -2.0

    # Incremental contribution rejects insufficient sample
    base_ret = pd.Series(rng.normal(0.0002, 0.01, size=len(dates)), index=dates)
    cand_ret = pd.Series(0.001 + rng.normal(0.0, 0.006, size=len(dates)), index=dates)
    with pytest.raises(ValueError, match="Insufficient aligned observations"):
        compute_incremental_oos_contribution(base_ret.iloc[:20], cand_ret.iloc[:20], holdout, "daily", min_observations=60)
    contrib = compute_incremental_oos_contribution(base_ret, cand_ret, holdout, "daily", candidate_cost_bps=2.0)
    assert contrib["observations"] == 200
    assert "blended_ann_vol" in contrib
    assert "marginal_sharpe" in contrib

    # Correlation redundancy & regime-conditioned IC
    corr = compute_signal_correlation_matrix({"A": sig, "B": sig * 0.99}, holdout)
    assert find_redundant_signal_pairs(corr, threshold=0.70)[0][0] == "A"
    regimes = pd.Series(["BULL" if i < 100 else "BEAR" for i in range(len(dates))], index=dates)
    reg_ic = evaluate_regime_conditioned_ic(sig, fwd, lbl, regimes, holdout)
    assert set(reg_ic.keys()) == {"BULL", "BEAR"}
