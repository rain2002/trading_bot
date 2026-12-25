"""External identity boundary, adversarial auth, and migration rollback tests."""

import hashlib
import hmac
import json
import secrets
import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from trading_system.app.research.signal_registry import (
    CURRENT_SCHEMA_VERSION,
    AuthenticatedIdentity,
    ExternalIdentityVerifier,
    SignalApprovalIssuer,
    SignalAuthorizationPolicy,
    SignalRecord,
    SignalRegistry,
    _identity_signing_payload,
    compute_signal_fingerprint,
    evaluate_signal_ic,
    resolve_annualization_factor,
)


def _external_idp_issue_test_only(
    key: bytes,
    subject_id: str,
    issuer: str = "corp-oidc-idp",
    audience: str = "trading-bot-signal-registry",
    auth_method: str = "oidc_mfa",
    ttl_seconds: int = 900,
) -> AuthenticatedIdentity:
    """Test-only helper simulating an external OIDC IdP assertion."""
    now = datetime.now(timezone.utc)
    exp = now + timedelta(seconds=ttl_seconds)
    auth_iso, exp_iso = now.isoformat(), exp.isoformat()
    sig = hmac.new(
        key,
        _identity_signing_payload(subject_id, issuer, audience, auth_method, auth_iso, exp_iso),
        hashlib.sha256,
    ).hexdigest()
    return AuthenticatedIdentity(
        subject_id=subject_id,
        issuer=issuer,
        audience=audience,
        auth_method=auth_method,
        authenticated_at=auth_iso,
        expires_at=exp_iso,
        signature=sig,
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


def test_verify_only_external_idp_and_adversarial_matrix(tmp_path):
    # Public authenticate() must NOT exist on ExternalIdentityVerifier
    assert not hasattr(ExternalIdentityVerifier, "authenticate")

    idp_key = secrets.token_bytes(32)
    tok_key = secrets.token_bytes(32)
    idp = ExternalIdentityVerifier(
        trusted_idp_issuer="corp-oidc-idp",
        expected_audience="trading-bot-signal-registry",
        verification_key=idp_key,
    )
    issuer = SignalApprovalIssuer("rain-approval-svc", tok_key, identity_verifier=idp)
    policy = SignalAuthorizationPolicy(
        trusted_issuer="rain-approval-svc",
        secret_key=tok_key,
        approvers={"rain2002": {"validated", "paper", "approved", "retired"}},
    )

    # Missing IdP config fails closed for privileged transitions
    reg_no_idp = SignalRegistry(str(tmp_path / "no_idp.db"))
    reg_no_idp.register(_rec())
    reg_no_idp.transition_stage("SIG-MOM-20", "1.0.0", "registered", requested_by="researcher")
    reg_no_idp.transition_stage("SIG-MOM-20", "1.0.0", "research", requested_by="researcher")
    with pytest.raises(PermissionError, match="Trusted SignalAuthorizationPolicy and IdentityVerifier required"):
        reg_no_idp.transition_stage("SIG-MOM-20", "1.0.0", "validated", requested_by="researcher")

    reg = SignalRegistry(str(tmp_path / "signals.db"), authorization_policy=policy, identity_verifier=idp)
    reg.register(_rec())
    reg.transition_stage("SIG-MOM-20", "1.0.0", "registered", requested_by="researcher")
    reg.transition_stage("SIG-MOM-20", "1.0.0", "research", requested_by="researcher")

    # Adversarial IdP assertions
    bad_issuer = _external_idp_issue_test_only(idp_key, "rain2002", issuer="evil-idp")
    with pytest.raises(PermissionError, match="Untrusted IdP issuer"):
        issuer.issue(bad_issuer, "researcher", "SIG-MOM-20", "1.0.0", "validated")

    bad_aud = _external_idp_issue_test_only(idp_key, "rain2002", audience="wrong-app")
    with pytest.raises(PermissionError, match="Invalid IdP audience"):
        issuer.issue(bad_aud, "researcher", "SIG-MOM-20", "1.0.0", "validated")

    no_mfa = _external_idp_issue_test_only(idp_key, "rain2002", auth_method="password_only")
    with pytest.raises(PermissionError, match="MFA required"):
        issuer.issue(no_mfa, "researcher", "SIG-MOM-20", "1.0.0", "validated")

    expired_id = _external_idp_issue_test_only(idp_key, "rain2002", ttl_seconds=-10)
    with pytest.raises(ValueError, match="expires_at") if False else pytest.raises(PermissionError, match="expired"):
        issuer.issue(expired_id, "researcher", "SIG-MOM-20", "1.0.0", "validated")

    forged_id = replace(_external_idp_issue_test_only(idp_key, "researcher"), subject_id="rain2002")
    with pytest.raises(PermissionError, match="Forged or tampered AuthenticatedIdentity"):
        issuer.issue(forged_id, "researcher", "SIG-MOM-20", "1.0.0", "validated")

    # Valid external assertions
    approver_id = _external_idp_issue_test_only(idp_key, "rain2002")
    researcher_id = _external_idp_issue_test_only(idp_key, "researcher")
    unauth_id = _external_idp_issue_test_only(idp_key, "unauth_approver")

    # Unauthorized approver
    unauth_tok = issuer.issue(unauth_id, "researcher", "SIG-MOM-20", "1.0.0", "validated")
    with pytest.raises(PermissionError, match="Unknown or untrusted approver"):
        reg.transition_stage(
            "SIG-MOM-20", "1.0.0", "validated",
            requester_identity=researcher_id, approval_token=unauth_tok, validation_metrics={"rank_ic": 0.05},
        )

    # Self-approval
    self_tok = issuer.issue(approver_id, "rain2002", "SIG-MOM-20", "1.0.0", "validated")
    with pytest.raises(PermissionError, match="Self-approval"):
        reg.transition_stage(
            "SIG-MOM-20", "1.0.0", "validated",
            requester_identity=approver_id, approval_token=self_tok, validation_metrics={"rank_ic": 0.05},
        )

    # Wrong scope
    wrong_scope = issuer.issue(approver_id, "researcher", "SIG-MOM-20", "1.0.0", "approved")
    with pytest.raises(PermissionError, match="Invalid approval scope"):
        reg.transition_stage(
            "SIG-MOM-20", "1.0.0", "validated",
            requester_identity=researcher_id, approval_token=wrong_scope, validation_metrics={"rank_ic": 0.05},
        )

    # Tampered requester identity
    tampered_req = replace(researcher_id, signature="00" * 32)
    valid_tok = issuer.issue(approver_id, "researcher", "SIG-MOM-20", "1.0.0", "validated")
    with pytest.raises(PermissionError, match="Forged or tampered AuthenticatedIdentity"):
        reg.transition_stage(
            "SIG-MOM-20", "1.0.0", "validated",
            requester_identity=tampered_req, approval_token=valid_tok, validation_metrics={"rank_ic": 0.05},
        )

    # Valid transition succeeds & replay fails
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


def test_migration_rollback_on_failure_and_recovery(tmp_path):
    db_path = tmp_path / "rollback_v1.db"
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
        "CREATE TABLE schema_meta (id INTEGER PRIMARY KEY CHECK (id = 1), version INTEGER NOT NULL, migrated_at TEXT NOT NULL);"
    )
    conn.execute("INSERT INTO schema_meta VALUES (1, 1, '2026-01-01');")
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
    # Trigger forces failure AFTER ALTER TABLE operations inside the migration transaction
    conn.execute(
        """
        CREATE TRIGGER fail_meta_update BEFORE UPDATE ON schema_meta
        BEGIN SELECT RAISE(ABORT, 'SIMULATED_MIGRATION_FAILURE'); END;
        """
    )
    conn.commit()
    conn.close()

    with pytest.raises(sqlite3.IntegrityError, match="SIMULATED_MIGRATION_FAILURE"):
        SignalRegistry(str(db_path))

    # Verify complete rollback: original columns, rows, fingerprint, and schema version 1 untouched
    c = sqlite3.connect(str(db_path))
    sig_cols = {r[1] for r in c.execute("PRAGMA table_info(signals)").fetchall()}
    assert "timeframe" not in sig_cols
    assert c.execute("SELECT version FROM schema_meta WHERE id = 1").fetchone()[0] == 1
    assert c.execute("SELECT fingerprint FROM signals WHERE signal_id='S1'").fetchone()[0] == "fp-legacy"
    assert c.execute("SELECT COUNT(*) FROM signal_lifecycle_events").fetchone()[0] == 1
    assert c.execute("SELECT COUNT(*) FROM signal_evaluations").fetchone()[0] == 1
    c.execute("DROP TRIGGER fail_meta_update;")
    c.commit()
    c.close()

    # Subsequent valid migration succeeds and preserves all historical data
    reg = SignalRegistry(str(db_path))
    assert reg.get_schema_version() == CURRENT_SCHEMA_VERSION
    assert reg.get("S1", "1.0")["fingerprint"] == "fp-legacy"
    assert reg.get("S1", "1.0")["timeframe"] == "LEGACY_UNSPECIFIED"

    # Unsupported future schema version fails closed
    c = sqlite3.connect(str(db_path))
    c.execute("UPDATE schema_meta SET version = 999 WHERE id = 1")
    c.commit()
    c.close()
    with pytest.raises(RuntimeError, match="Unsupported future SignalRegistry schema version"):
        SignalRegistry(str(db_path))


def test_positional_label_rejection_and_exact_holdout_boundary():
    rng = np.random.default_rng(11)
    holdout = pd.Timestamp("2025-01-01T00:00:00Z")
    dates = pd.bdate_range("2024-11-01", periods=30, tz="UTC")
    sig = pd.Series(rng.normal(size=30), index=dates)
    fwd = pd.Series(0.002 * sig.to_numpy() + rng.normal(0.0, 0.005, size=30), index=dates)
    lbl_ok = pd.Series(dates + pd.Timedelta(hours=6), index=dates)

    with pytest.raises(ValueError, match="Positional DatetimeIndex is rejected"):
        evaluate_signal_ic(sig, fwd, dates + pd.Timedelta(hours=6), holdout, "daily")  # type: ignore[arg-type]
    assert evaluate_signal_ic(sig, fwd, lbl_ok, holdout, "daily")["observations"] == 30
    lbl_exact = lbl_ok.copy()
    lbl_exact.iloc[-1] = holdout
    with pytest.raises(RuntimeError, match="crossed into locked holdout"):
        evaluate_signal_ic(sig, fwd, lbl_exact, holdout, "daily")


def test_fingerprint_and_frequency_sanity():
    r0 = _rec()
    assert compute_signal_fingerprint(_rec(asset_universe=("GOLDBEES.NS", "NIFTYBEES.NS"))) == compute_signal_fingerprint(r0)
    assert compute_signal_fingerprint(_rec(asset_universe=("NIFTYBEES.NS",))) != compute_signal_fingerprint(r0)
    with pytest.raises(ValueError, match="Unsupported or ambiguous"):
        resolve_annualization_factor("1m")
    assert resolve_annualization_factor("monthly") == 12.0
    assert resolve_annualization_factor("1h", market_session_hours=6.25) == pytest.approx(252.0 * 6.25)
