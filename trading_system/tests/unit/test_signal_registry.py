"""Final security, holdout-alignment, and migration regression tests for Signal Registry."""

import secrets
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from trading_system.app.research.signal_registry import (
    CURRENT_SCHEMA_VERSION,
    ApprovalToken,
    AuthenticatedIdentity,
    IdentityVerifier,
    SignalApprovalIssuer,
    SignalAuthorizationPolicy,
    SignalRecord,
    SignalRegistry,
    compute_incremental_oos_contribution,
    compute_signal_fingerprint,
    detect_signal_decay,
    evaluate_signal_ic,
    resolve_annualization_factor,
)


def _rec(**overrides) -> SignalRecord:
    base = dict(
        signal_id="SIG-MOM-20",
        version="1.0.0",
        name="20d Momentum",
        hypothesis="Short-term momentum persists over 5d horizon",
        formula="close/close.shift(20)-1",
        params={"lookback": 20, "nested": {"b": 2, "a": 1}},
        asset_class="EQUITY_ETF",
        asset_universe=("NIFTYBEES.NS", "GOLDBEES.NS"),
        timeframe="EOD",
        observation_frequency="daily",
        horizon_bars=5,
        required_data=("close", "volume"),
        data_vintage_hash="v2026-12-01",
        stage="discovered",
    )
    base.update(overrides)
    return SignalRecord(**base)


def test_adversarial_identity_separation_and_hmac_tokens(tmp_path):
    idp_key = secrets.token_bytes(32)
    tok_key = secrets.token_bytes(32)
    idp = IdentityVerifier("rain-oidc-idp", idp_key)
    issuer = SignalApprovalIssuer("rain-approval-svc", tok_key, identity_verifier=idp)
    policy = SignalAuthorizationPolicy(
        trusted_issuer="rain-approval-svc",
        secret_key=tok_key,
        approvers={"rain2002": {"validated", "paper", "approved", "retired"}},
    )

    # Missing external authorization/identity verifier fails closed
    reg_open = SignalRegistry(str(tmp_path / "open.db"))
    reg_open.register(_rec())
    reg_open.transition_stage("SIG-MOM-20", "1.0.0", "registered", requested_by="researcher")
    reg_open.transition_stage("SIG-MOM-20", "1.0.0", "research", requested_by="researcher")
    with pytest.raises(PermissionError, match="Trusted SignalAuthorizationPolicy and IdentityVerifier required"):
        reg_open.transition_stage("SIG-MOM-20", "1.0.0", "validated", requested_by="researcher")

    reg = SignalRegistry(str(tmp_path / "signals.db"), authorization_policy=policy, identity_verifier=idp)
    reg.register(_rec())
    reg.transition_stage("SIG-MOM-20", "1.0.0", "registered", requested_by="researcher")
    reg.transition_stage("SIG-MOM-20", "1.0.0", "research", requested_by="researcher")

    now = datetime.now(timezone.utc)
    # 1. Cannot issue approval by forging an approver identity
    fake_approver = AuthenticatedIdentity(
        subject_id="rain2002",
        issuer="rain-oidc-idp",
        auth_method="oidc_mfa",
        authenticated_at=now.isoformat(),
        expires_at=(now + timedelta(hours=1)).isoformat(),
        signature="forged",
    )
    with pytest.raises(PermissionError, match="Forged or tampered AuthenticatedIdentity"):
        issuer.issue(fake_approver, "researcher", "SIG-MOM-20", "1.0.0", "validated")

    # Authentic identities from IdP
    approver_id = idp.authenticate("rain2002")
    researcher_id = idp.authenticate("researcher")
    other_id = idp.authenticate("other_user")

    valid_tok = issuer.issue(approver_id, "researcher", "SIG-MOM-20", "1.0.0", "validated")

    # 2. Cannot impersonate requester (caller passes other_user identity with token issued for researcher)
    with pytest.raises(PermissionError, match="requester_id does not match"):
        reg.transition_stage(
            "SIG-MOM-20", "1.0.0", "validated",
            requester_identity=other_id, approval_token=valid_tok, validation_metrics={"rank_ic": 0.05},
        )

    # 3. Cannot forge requester_identity dataclass
    fake_req = replace(researcher_id, signature="deadbeef")
    with pytest.raises(PermissionError, match="Forged or tampered AuthenticatedIdentity"):
        reg.transition_stage(
            "SIG-MOM-20", "1.0.0", "validated",
            requester_identity=fake_req, approval_token=valid_tok, validation_metrics={"rank_ic": 0.05},
        )

    # 4. Valid authenticated approval succeeds and consumes token (replay rejected)
    out = reg.transition_stage(
        "SIG-MOM-20", "1.0.0", "validated",
        requester_identity=researcher_id, approval_token=valid_tok, validation_metrics={"rank_ic": 0.05},
    )
    assert out["stage"] == "validated"
    reg.transition_stage("SIG-MOM-20", "1.0.0", "research", requested_by="researcher")
    with pytest.raises(PermissionError, match="already used"):
        reg.transition_stage(
            "SIG-MOM-20", "1.0.0", "validated",
            requester_identity=researcher_id, approval_token=valid_tok, validation_metrics={"rank_ic": 0.05},
        )


def test_positional_label_rejection_and_exact_holdout_boundaries():
    rng = np.random.default_rng(11)
    holdout = pd.Timestamp("2025-01-01T00:00:00Z")
    dates = pd.bdate_range("2024-11-01", periods=30, tz="UTC")
    sig = pd.Series(rng.normal(size=30), index=dates)
    fwd = pd.Series(0.002 * sig.to_numpy() + rng.normal(0.0, 0.005, size=30), index=dates)
    lbl_ok = pd.Series(dates + pd.Timedelta(hours=6), index=dates)

    # 1. Bare positional DatetimeIndex is strictly rejected
    with pytest.raises(ValueError, match="Positional DatetimeIndex is rejected"):
        evaluate_signal_ic(sig, fwd, dates + pd.Timedelta(hours=6), holdout, "daily")  # type: ignore[arg-type]

    # 2. Explicitly indexed Series strictly before holdout passes
    ic = evaluate_signal_ic(sig, fwd, lbl_ok, holdout, "daily")
    assert ic["observations"] == 30

    # 3. Reordered, duplicate, and missing label Series rejected
    with pytest.raises(ValueError, match="strictly chronologically ordered"):
        evaluate_signal_ic(sig, fwd, lbl_ok.iloc[::-1], holdout, "daily")
    dup_lbl = pd.concat([lbl_ok.iloc[:1], lbl_ok])
    with pytest.raises(ValueError, match="duplicate timestamps"):
        evaluate_signal_ic(sig, fwd, dup_lbl, holdout, "daily")
    with pytest.raises(ValueError, match="index must match"):
        evaluate_signal_ic(sig, fwd, lbl_ok.iloc[:-1], holdout, "daily")

    # 4. Exact holdout boundary (label_end == holdout_start) rejected
    lbl_exact = lbl_ok.copy()
    lbl_exact.iloc[-1] = holdout
    with pytest.raises(RuntimeError, match="crossed into locked holdout"):
        evaluate_signal_ic(sig, fwd, lbl_exact, holdout, "daily")

    # 5. Just past holdout boundary (label_end > holdout_start) rejected
    lbl_past = lbl_ok.copy()
    lbl_past.iloc[-1] = holdout + pd.Timedelta(seconds=1)
    with pytest.raises(RuntimeError, match="crossed into locked holdout"):
        evaluate_signal_ic(sig, fwd, lbl_past, holdout, "daily")


def test_realistic_v1_migration_rollback_and_future_schema_guard(tmp_path):
    db_path = tmp_path / "realistic_v1.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE signals (
            signal_id TEXT NOT NULL, version TEXT NOT NULL, name TEXT NOT NULL,
            hypothesis TEXT NOT NULL, formula TEXT NOT NULL, params_json TEXT NOT NULL,
            asset_class TEXT NOT NULL, horizon_bars INTEGER NOT NULL,
            data_vintage_hash TEXT NOT NULL, fingerprint TEXT NOT NULL,
            stage TEXT NOT NULL, notes TEXT NOT NULL DEFAULT '',
            metadata_json TEXT NOT NULL DEFAULT '{}',
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            PRIMARY KEY (signal_id, version)
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE signal_lifecycle_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, signal_id TEXT NOT NULL,
            version TEXT NOT NULL, from_stage TEXT, to_stage TEXT NOT NULL,
            actor TEXT NOT NULL, reason TEXT NOT NULL, metrics_json TEXT, timestamp TEXT NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE signal_evaluations (
            id INTEGER PRIMARY KEY AUTOINCREMENT, signal_id TEXT NOT NULL,
            version TEXT NOT NULL, eval_end TEXT NOT NULL, holdout_start TEXT NOT NULL,
            metrics_json TEXT NOT NULL, recorded_at TEXT NOT NULL
        );
        """
    )
    conn.execute(
        "INSERT INTO signals VALUES ('S1','1.0','Legacy','H','F','{}','EQUITY',5,'v1','fp-legacy','research','','{}','2026-01-01','2026-01-01')"
    )
    conn.execute(
        "INSERT INTO signal_lifecycle_events (signal_id,version,from_stage,to_stage,actor,reason,metrics_json,timestamp) "
        "VALUES ('S1','1.0',NULL,'research','r1','INIT',NULL,'2026-01-01')"
    )
    conn.execute(
        "INSERT INTO signal_evaluations (signal_id,version,eval_end,holdout_start,metrics_json,recorded_at) "
        "VALUES ('S1','1.0','2024-12-31','2025-01-01','{\"rank_ic\": 0.04}','2026-01-02')"
    )
    conn.commit()
    conn.close()

    # Migrate and verify every historical table & fingerprint survives
    reg1 = SignalRegistry(str(db_path))
    assert reg1.get_schema_version() == CURRENT_SCHEMA_VERSION
    assert reg1.get("S1", "1.0")["fingerprint"] == "fp-legacy"
    assert reg1.get("S1", "1.0")["timeframe"] == "LEGACY_UNSPECIFIED"
    assert len(reg1.get_lifecycle_history("S1", "1.0")) == 1
    c = sqlite3.connect(str(db_path))
    assert c.execute("SELECT COUNT(*) FROM signal_evaluations").fetchone()[0] == 1
    c.close()

    # Reopen is idempotent
    reg2 = SignalRegistry(str(db_path))
    assert reg2.get_schema_version() == CURRENT_SCHEMA_VERSION

    # Unsupported future schema version fails closed
    c = sqlite3.connect(str(db_path))
    c.execute("UPDATE schema_meta SET version = 999 WHERE id = 1")
    c.commit()
    c.close()
    with pytest.raises(RuntimeError, match="Unsupported future SignalRegistry schema version"):
        SignalRegistry(str(db_path))


def test_fingerprint_and_frequency_regressions():
    r0 = _rec()
    fp0 = compute_signal_fingerprint(r0)
    assert compute_signal_fingerprint(_rec(asset_universe=("GOLDBEES.NS", "NIFTYBEES.NS"))) == fp0
    assert compute_signal_fingerprint(_rec(asset_universe=("NIFTYBEES.NS",))) != fp0
    with pytest.raises(ValueError, match="Unsupported or ambiguous"):
        resolve_annualization_factor("1m")
    assert resolve_annualization_factor("monthly") == 12.0
    assert resolve_annualization_factor("1h", market_session_hours=6.25) == pytest.approx(252.0 * 6.25)
