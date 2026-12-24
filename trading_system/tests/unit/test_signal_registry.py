"""Security, migration, and compatibility tests for Stage 2 Signal Registry."""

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


def test_adversarial_hmac_approval_tokens_and_replay_protection(tmp_path):
    key = secrets.token_bytes(32)
    wrong_key = secrets.token_bytes(32)
    issuer = SignalApprovalIssuer("rain-auth-svc", key)
    forger_issuer = SignalApprovalIssuer("rain-auth-svc", wrong_key)
    policy = SignalAuthorizationPolicy(
        trusted_issuer="rain-auth-svc",
        secret_key=key,
        approvers={"rain2002": {"validated", "paper", "approved", "retired"}},
    )
    reg = SignalRegistry(str(tmp_path / "signals.db"), authorization_policy=policy)
    reg.register(_rec())
    reg.transition_stage("SIG-MOM-20", "1.0.0", "registered", requested_by="researcher")
    reg.transition_stage("SIG-MOM-20", "1.0.0", "research", requested_by="researcher")

    # 1. Forged dataclass token knowing the authorized approver's ID
    now = datetime.now(timezone.utc)
    forged = ApprovalToken(
        token_id="fake-1",
        issuer="rain-auth-svc",
        approver_id="rain2002",
        requester_id="researcher",
        scope="SIG-MOM-20@1.0.0:validated",
        issued_at=now.isoformat(),
        expires_at=(now + timedelta(hours=1)).isoformat(),
        signature="deadbeef",
    )
    with pytest.raises(PermissionError, match="forged token signature"):
        reg.transition_stage(
            "SIG-MOM-20", "1.0.0", "validated", requested_by="researcher",
            approval_token=forged, validation_metrics={"rank_ic": 0.05},
        )

    # 2. Signed with wrong secret key
    bad_sig_tok = forger_issuer.issue("rain2002", "researcher", "SIG-MOM-20", "1.0.0", "validated")
    with pytest.raises(PermissionError, match="forged token signature"):
        reg.transition_stage(
            "SIG-MOM-20", "1.0.0", "validated", requested_by="researcher",
            approval_token=bad_sig_tok, validation_metrics={"rank_ic": 0.05},
        )

    # 3. Valid token tampered with after issuance (scope changed)
    valid_tok = issuer.issue("rain2002", "researcher", "SIG-MOM-20", "1.0.0", "validated")
    tampered = replace(valid_tok, scope="SIG-MOM-20@1.0.0:approved")
    with pytest.raises(PermissionError, match="forged token signature"):
        reg.transition_stage(
            "SIG-MOM-20", "1.0.0", "validated", requested_by="researcher",
            approval_token=tampered, validation_metrics={"rank_ic": 0.05},
        )

    # 4. Self-approval rejected even with valid signature
    self_tok = issuer.issue("rain2002", "rain2002", "SIG-MOM-20", "1.0.0", "validated")
    with pytest.raises(PermissionError, match="Self-approval"):
        reg.transition_stage(
            "SIG-MOM-20", "1.0.0", "validated", requested_by="rain2002",
            approval_token=self_tok, validation_metrics={"rank_ic": 0.05},
        )

    # 5. Valid token succeeds and cannot be replayed
    out = reg.transition_stage(
        "SIG-MOM-20", "1.0.0", "validated", requested_by="researcher",
        approval_token=valid_tok, validation_metrics={"rank_ic": 0.05},
    )
    assert out["stage"] == "validated"
    reg.transition_stage("SIG-MOM-20", "1.0.0", "research", requested_by="researcher")
    with pytest.raises(PermissionError, match="already used"):
        reg.transition_stage(
            "SIG-MOM-20", "1.0.0", "validated", requested_by="researcher",
            approval_token=valid_tok, validation_metrics={"rank_ic": 0.05},
        )


def test_legacy_v1_schema_migration_preserves_all_records_idempotently(tmp_path):
    db_path = tmp_path / "legacy_v1.db"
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
        "INSERT INTO signals VALUES ('S1','1.0','Legacy','H','F','{}','EQUITY',5,'v1','fp-legacy','research','','{}','2026-01-01','2026-01-01')"
    )
    conn.execute(
        "INSERT INTO signal_lifecycle_events (signal_id,version,from_stage,to_stage,actor,reason,metrics_json,timestamp) "
        "VALUES ('S1','1.0',NULL,'research','r1','INIT',NULL,'2026-01-01')"
    )
    conn.commit()
    conn.close()

    # First migration
    reg1 = SignalRegistry(str(db_path))
    assert reg1.get_schema_version() == CURRENT_SCHEMA_VERSION
    rec = reg1.get("S1", "1.0")
    assert rec is not None and rec["fingerprint"] == "fp-legacy"
    assert rec["timeframe"] == "LEGACY_UNSPECIFIED"
    assert rec["asset_universe"] == []
    assert len(reg1.get_lifecycle_history("S1", "1.0")) == 1

    # Idempotent second open preserves everything
    reg2 = SignalRegistry(str(db_path))
    assert reg2.get_schema_version() == CURRENT_SCHEMA_VERSION
    assert reg2.get("S1", "1.0")["fingerprint"] == "fp-legacy"


def test_fingerprint_coverage_and_unambiguous_frequencies():
    r0 = _rec()
    fp0 = compute_signal_fingerprint(r0)
    # Nested dict & tuple ordering independence
    r_same = _rec(
        params={"nested": {"a": 1, "b": 2}, "lookback": 20},
        asset_universe=("GOLDBEES.NS", "NIFTYBEES.NS"),
        required_data=("volume", "close"),
        notes="mutable note change does not alter fingerprint",
    )
    assert compute_signal_fingerprint(r_same) == fp0
    # Universe change alters fingerprint
    assert compute_signal_fingerprint(_rec(asset_universe=("NIFTYBEES.NS",))) != fp0

    # Ambiguous '1m' removed; explicit intraday requires market_session_hours
    with pytest.raises(ValueError, match="Unsupported or ambiguous"):
        resolve_annualization_factor("1m")
    with pytest.raises(ValueError, match="market_session_hours"):
        resolve_annualization_factor("1h")
    assert resolve_annualization_factor("monthly") == 12.0
    assert resolve_annualization_factor("daily") == 252.0
    assert resolve_annualization_factor("weekly") == 52.0
    assert resolve_annualization_factor("1h", market_session_hours=6.25) == pytest.approx(252.0 * 6.25)
    assert resolve_annualization_factor("1min", market_session_hours=6.5) == pytest.approx(252.0 * 6.5 * 60.0)


def test_label_mapping_alignment_and_statistical_caveats():
    rng = np.random.default_rng(11)
    holdout = pd.Timestamp("2025-01-01T00:00:00Z")
    dates = pd.bdate_range("2024-01-02", periods=100, tz="UTC")
    sig = pd.Series(rng.normal(size=100), index=dates)
    fwd = pd.Series(0.002 * sig.to_numpy() + rng.normal(0.0, 0.005, size=100), index=dates)
    lbl_series = pd.Series(dates + pd.Timedelta(days=1), index=dates)

    # Exact aligned Series passes
    ic = evaluate_signal_ic(sig, fwd, lbl_series, holdout, "daily")
    assert ic["statistical_caveat"] == "PRELIMINARY_EFFECTIVE_N_APPROXIMATION_NOT_GLOBAL_PROOF"

    # Reordered label Series index fails closed
    with pytest.raises(ValueError, match="strictly chronologically ordered"):
        evaluate_signal_ic(sig, fwd, lbl_series.iloc[::-1], holdout, "daily")
    # Missing/mismatched label Series index fails closed
    with pytest.raises(ValueError, match="index must match"):
        evaluate_signal_ic(sig, fwd, lbl_series.iloc[:-1], holdout, "daily")

    # Incremental contribution & decay carry explicit caveats
    inc = compute_incremental_oos_contribution(fwd, fwd * 0.5, holdout, "daily")
    assert inc["statistical_caveat"] == "PRELIMINARY_DIAGNOSTIC_NOT_INDEPENDENT_OOS_PROOF"
    dec = detect_signal_decay(sig.iloc[:20], fwd.iloc[:20], lbl_series.iloc[:20], holdout, rolling_window=60)
    assert dec["status"] == "INSUFFICIENT_EVIDENCE"
