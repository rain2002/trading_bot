"""Failure-injection, concurrency, recovery, and evidence-schema tests for the durable promotion protocol."""

import base64
import json
import sqlite3
import threading
from datetime import datetime, timedelta, timezone

import jwt
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature
from jwt.algorithms import ECAlgorithm

from trading_system.app.research.research_lab import (
    PROMOTION_EVIDENCE_SCHEMA_VERSION,
    ExperimentRecord,
    ExperimentRegistry,
    RobustnessReport,
    build_promotion_evidence,
    promote_candidate_to_paper_shadow,
    reconcile_promotion,
)
from trading_system.app.research.signal_registry import (
    ApprovalSigningProvider,
    AsymmetricApprovalSignatureVerifier,
    CachingJWKSProvider,
    OIDCJWTVerifier,
    SignalApprovalIssuer,
    SignalAuthorizationPolicy,
    SignalRecord,
    SignalRegistry,
    compute_evidence_hash,
)


def _setup_env(tmp_path):
    idp_priv = ec.generate_private_key(ec.SECP256R1())
    idp_jwk = json.loads(ECAlgorithm.to_jwk(idp_priv.public_key()))
    idp_jwk.update({"kid": "idp-1", "use": "sig", "alg": "ES256"})
    kms_priv = ec.generate_private_key(ec.SECP256R1())
    kms_jwk = json.loads(ECAlgorithm.to_jwk(kms_priv.public_key()))
    kms_jwk.update({"kid": "kms-1", "use": "sig", "alg": "ES256"})

    class _Signer(ApprovalSigningProvider):
        algorithm = "ES256"
        key_id = "kms-1"

        def sign(self, payload: bytes) -> str:
            r, s = decode_dss_signature(kms_priv.sign(payload, ec.ECDSA(hashes.SHA256())))
            return base64.urlsafe_b64encode(r.to_bytes(32, "big") + s.to_bytes(32, "big")).rstrip(b"=").decode("ascii")

    t0 = datetime.now(timezone.utc)
    idp_v = OIDCJWTVerifier("https://idp.example.test", "signal-registry", CachingJWKSProvider(lambda: {"keys": [idp_jwk]}), ("ES256",))
    pol = SignalAuthorizationPolicy(
        "rain-approval-svc",
        {"rain2002": {"validated", "paper"}},
        signature_verifier=AsymmetricApprovalSignatureVerifier(CachingJWKSProvider(lambda: {"keys": [kms_jwk]})),
    )
    issuer = SignalApprovalIssuer("rain-approval-svc", identity_verifier=idp_v, signing_provider=_Signer())
    exp_reg = ExperimentRegistry(str(tmp_path / "exp.db"))
    sig_reg = SignalRegistry(str(tmp_path / "sig.db"), authorization_policy=pol, identity_verifier=idp_v)

    def _mint_jwt(sub: str) -> str:
        return jwt.encode(
            {
                "iss": "https://idp.example.test",
                "aud": "signal-registry",
                "sub": sub,
                "iat": int(t0.timestamp()),
                "nbf": int(t0.timestamp()),
                "exp": int((t0 + timedelta(seconds=900)).timestamp()),
                "amr": ["pwd", "mfa"],
            },
            idp_priv,
            algorithm="ES256",
            headers={"kid": "idp-1"},
        )

    rep = RobustnessReport(
        net_cagr=0.22,
        net_sharpe=1.45,
        net_sortino=2.10,
        max_drawdown=-0.10,
        stressed_cagr=0.14,
        mc_5th_pct_dd=-0.18,
        deflated_sharpe=0.92,
        passed=True,
        reasons=[],
        mc_block_sensitivity={5: -0.15, 10: -0.18},
        is_authoritative_dsr=True,
    )
    return exp_reg, sig_reg, issuer, _mint_jwt, rep, t0


def _seed_pair(exp_reg, sig_reg, issuer, mint_jwt, rep, t0, exp_id="EXP-1", sig_id="SIG-1"):
    exp_reg.record(
        ExperimentRecord(
            experiment_id=exp_id,
            hypothesis="Durable protocol test",
            strategy_family="macro_asset_allocation",
            params={"lookback": 20},
            seed=42,
            data_vintage_hash="v2026-12-01",
            train_start="2020-01-01",
            train_end="2023-12-31",
            oos_start="2024-01-01",
            oos_end="2024-12-20",
            net_cagr=rep.net_cagr,
            net_sharpe=rep.net_sharpe,
            max_drawdown=rep.max_drawdown,
            deflated_sharpe=rep.deflated_sharpe,
            status="PASSED_WFA",
            commit_hash="abc1234",
        )
    )
    fp = sig_reg.register(
        SignalRecord(
            signal_id=sig_id,
            version="1.0.0",
            name="Durable Sig",
            hypothesis="Durable protocol test",
            formula="close/close.shift(20)-1",
            params={"lookback": 20},
            asset_class="EQUITY_ETF",
            timeframe="EOD",
            observation_frequency="daily",
            horizon_bars=1,
            required_data=("close",),
            data_vintage_hash="v2026-12-01",
        )
    )
    sig_reg.transition_stage(sig_id, "1.0.0", "registered", requested_by="researcher", as_of=t0)
    sig_reg.transition_stage(sig_id, "1.0.0", "research", requested_by="researcher", as_of=t0)
    app_jwt, res_jwt = mint_jwt("rain2002"), mint_jwt("researcher")
    ev = build_promotion_evidence(exp_reg.get(exp_id), rep, "ETF_AND_GOLD")
    ev_hash = compute_evidence_hash(ev)
    val_tok = issuer.issue(
        app_jwt, "researcher", sig_id, "1.0.0", "validated",
        as_of=t0, signal_fingerprint=fp, experiment_id=exp_id, evidence_hash=ev_hash,
    )
    sig_reg.transition_stage(
        sig_id, "1.0.0", "validated",
        requester_identity=res_jwt, approval_token=val_tok,
        validation_metrics=ev, experiment_id=exp_id, require_evidence_binding=True, as_of=t0,
    )
    paper_tok = issuer.issue(
        app_jwt, "researcher", sig_id, "1.0.0", "paper",
        as_of=t0, signal_fingerprint=fp, experiment_id=exp_id, evidence_hash=ev_hash,
    )
    return fp, ev, ev_hash, app_jwt, res_jwt, paper_tok


def test_signal_succeeds_experiment_update_fails_then_reconciles(tmp_path):
    exp_reg, sig_reg, issuer, mint_jwt, rep, t0 = _setup_env(tmp_path)
    _, _, _, _, res_jwt, paper_tok = _seed_pair(exp_reg, sig_reg, issuer, mint_jwt, rep, t0)

    # Inject DB failure on experiments UPDATE
    c = sqlite3.connect(exp_reg.db_path)
    c.execute(
        """
        CREATE TRIGGER fail_exp_promote BEFORE UPDATE ON experiments
        BEGIN SELECT RAISE(ABORT, 'SIMULATED_EXP_UPDATE_FAILURE'); END;
        """
    )
    c.commit()
    c.close()

    ok, msg = promote_candidate_to_paper_shadow(
        exp_reg, "EXP-1", rep, "ETF_AND_GOLD",
        signal_registry=sig_reg, signal_id="SIG-1", version="1.0.0",
        requester_identity=res_jwt, approval_token=paper_tok, as_of=t0,
    )
    assert ok is False and "SIMULATED_EXP_UPDATE_FAILURE" in msg
    prom = exp_reg.get_promotion_by_token(paper_tok.token_id)
    assert prom is not None and prom["state"] == "FAILED_RECOVERABLE"
    assert sig_reg.get("SIG-1", "1.0.0")["stage"] == "paper"
    assert exp_reg.get("EXP-1")["status"] == "PASSED_WFA"

    # Remove fault and reconcile WITHOUT needing a second approval token
    c = sqlite3.connect(exp_reg.db_path)
    c.execute("DROP TRIGGER fail_exp_promote;")
    c.commit()
    c.close()

    ok_rec, rec_msg = reconcile_promotion(exp_reg, sig_reg, prom["promotion_id"])
    assert ok_rec is True and "RECONCILED" in rec_msg
    assert exp_reg.get_promotion(prom["promotion_id"])["state"] == "COMPLETED"
    assert exp_reg.get("EXP-1")["status"] == "PAPER_SHADOW"
    assert exp_reg.get("EXP-1")["approved_by"] == "rain2002"

    # Duplicate retry after completion is idempotent
    ok_idem, idem_msg = promote_candidate_to_paper_shadow(
        exp_reg, "EXP-1", rep, "ETF_AND_GOLD",
        signal_registry=sig_reg, signal_id="SIG-1", version="1.0.0",
        requester_identity=res_jwt, approval_token=paper_tok, as_of=t0,
    )
    assert ok_idem is True and "IDEMPOTENT_ALREADY_COMPLETED" in idem_msg


def test_experiment_succeeds_finalization_fails_then_recovers(tmp_path):
    exp_reg, sig_reg, issuer, mint_jwt, rep, t0 = _setup_env(tmp_path)
    _, _, _, _, res_jwt, paper_tok = _seed_pair(exp_reg, sig_reg, issuer, mint_jwt, rep, t0)

    c = sqlite3.connect(exp_reg.db_path)
    c.execute(
        """
        CREATE TRIGGER fail_finalize BEFORE UPDATE OF state ON promotions
        WHEN NEW.state = 'COMPLETED'
        BEGIN SELECT RAISE(ABORT, 'SIMULATED_FINALIZE_CRASH'); END;
        """
    )
    c.commit()
    c.close()

    ok, msg = promote_candidate_to_paper_shadow(
        exp_reg, "EXP-1", rep, "ETF_AND_GOLD",
        signal_registry=sig_reg, signal_id="SIG-1", version="1.0.0",
        requester_identity=res_jwt, approval_token=paper_tok, as_of=t0,
    )
    assert ok is False and "SIMULATED_FINALIZE_CRASH" in msg
    assert exp_reg.get("EXP-1")["status"] == "PAPER_SHADOW"
    prom = exp_reg.get_promotion_by_token(paper_tok.token_id)
    assert prom["state"] == "EXPERIMENT_PROMOTED"

    # Remove trigger and retry promotion -> converges cleanly to COMPLETED
    c = sqlite3.connect(exp_reg.db_path)
    c.execute("DROP TRIGGER fail_finalize;")
    c.commit()
    c.close()

    ok_retry, retry_msg = promote_candidate_to_paper_shadow(
        exp_reg, "EXP-1", rep, "ETF_AND_GOLD",
        signal_registry=sig_reg, signal_id="SIG-1", version="1.0.0",
        requester_identity=res_jwt, approval_token=paper_tok, as_of=t0,
    )
    assert ok_retry is True and "RECONCILED" in retry_msg
    assert exp_reg.get_promotion(prom["promotion_id"])["state"] == "COMPLETED"


def test_crash_after_signal_commit_before_state_update_recovers(tmp_path):
    exp_reg, sig_reg, issuer, mint_jwt, rep, t0 = _setup_env(tmp_path)
    fp, ev, ev_hash, _, res_jwt, paper_tok = _seed_pair(exp_reg, sig_reg, issuer, mint_jwt, rep, t0)

    # Simulate persisted PENDING intent + SignalRegistry committed + crash before promotions updated
    now_iso = t0.isoformat()
    c = sqlite3.connect(exp_reg.db_path)
    c.execute(
        """
        INSERT INTO promotions (
            promotion_id, experiment_id, signal_id, signal_version, signal_fingerprint,
            evidence_hash, token_id, approver_id, requester_id, benchmark_name,
            state, last_error, created_at, updated_at
        ) VALUES ('prom-crash-1', 'EXP-1', 'SIG-1', '1.0.0', ?, ?, ?, 'rain2002', 'researcher', 'ETF_AND_GOLD', 'PENDING', NULL, ?, ?)
        """,
        (fp, ev_hash, paper_tok.token_id, now_iso, now_iso),
    )
    c.commit()
    c.close()

    sig_reg.transition_stage(
        "SIG-1", "1.0.0", "paper",
        requester_identity=res_jwt, approval_token=paper_tok,
        validation_metrics=ev, experiment_id="EXP-1", require_evidence_binding=True, as_of=t0,
    )
    assert exp_reg.get("EXP-1")["status"] == "PASSED_WFA"

    ok_rec, _ = reconcile_promotion(exp_reg, sig_reg, "prom-crash-1")
    assert ok_rec is True
    assert exp_reg.get_promotion("prom-crash-1")["state"] == "COMPLETED"
    assert exp_reg.get("EXP-1")["status"] == "PAPER_SHADOW"


def test_missing_entities_replay_and_versioned_evidence_binding(tmp_path):
    exp_reg, sig_reg, issuer, mint_jwt, rep, t0 = _setup_env(tmp_path)
    fp, ev, ev_hash, app_jwt, res_jwt, paper_tok = _seed_pair(exp_reg, sig_reg, issuer, mint_jwt, rep, t0)

    # Versioned canonical evidence schema v1 binds provenance & all robustness metrics
    assert ev["schema_version"] == PROMOTION_EVIDENCE_SCHEMA_VERSION
    for key in ("experiment_fingerprint", "strategy_family", "seed", "data_vintage_hash", "commit_hash",
                "benchmark_baseline_sharpe", "net_sortino", "mc_block_sensitivity"):
        assert key in ev

    # Altering any material field changes evidence_hash
    tampered = dict(ev, net_sortino=ev["net_sortino"] + 0.01)
    assert compute_evidence_hash(tampered) != ev_hash
    tampered_commit = dict(ev, commit_hash="deadbeef")
    assert compute_evidence_hash(tampered_commit) != ev_hash

    # Missing experiment or missing signal fail closed without consuming token
    ok_miss_exp, _ = promote_candidate_to_paper_shadow(
        exp_reg, "MISSING-EXP", rep, "ETF_AND_GOLD",
        signal_registry=sig_reg, signal_id="SIG-1", version="1.0.0",
        requester_identity=res_jwt, approval_token=paper_tok, as_of=t0,
    )
    assert ok_miss_exp is False
    assert sig_reg.get_consumed_token(paper_tok.token_id) is None

    ok_miss_sig, _ = promote_candidate_to_paper_shadow(
        exp_reg, "EXP-1", rep, "ETF_AND_GOLD",
        signal_registry=sig_reg, signal_id="MISSING-SIG", version="1.0.0",
        requester_identity=res_jwt, approval_token=paper_tok, as_of=t0,
    )
    assert ok_miss_sig is False
    assert sig_reg.get_consumed_token(paper_tok.token_id) is None

    # Complete valid promotion, then verify token replay against different scope/evidence fails closed
    ok_valid, _ = promote_candidate_to_paper_shadow(
        exp_reg, "EXP-1", rep, "ETF_AND_GOLD",
        signal_registry=sig_reg, signal_id="SIG-1", version="1.0.0",
        requester_identity=res_jwt, approval_token=paper_tok, as_of=t0,
    )
    assert ok_valid is True

    # Altered evidence cannot reuse consumed token
    altered_rep = RobustnessReport(**{**rep.__dict__, "net_sortino": rep.net_sortino + 0.5})
    ok_altered, _ = promote_candidate_to_paper_shadow(
        exp_reg, "EXP-1", altered_rep, "ETF_AND_GOLD",
        signal_registry=sig_reg, signal_id="SIG-1", version="1.0.0",
        requester_identity=res_jwt, approval_token=paper_tok, as_of=t0,
    )
    assert ok_altered is False

    # Reconciling an unconsumed token fails closed
    unused_tok = issuer.issue(
        app_jwt, "researcher", "SIG-1", "1.0.0", "paper",
        as_of=t0, signal_fingerprint=fp, experiment_id="EXP-1", evidence_hash=ev_hash,
    )
    c = sqlite3.connect(exp_reg.db_path)
    c.execute(
        """
        INSERT INTO promotions (
            promotion_id, experiment_id, signal_id, signal_version, signal_fingerprint,
            evidence_hash, token_id, approver_id, requester_id, benchmark_name,
            state, last_error, created_at, updated_at
        ) VALUES ('prom-unconsumed', 'EXP-1', 'SIG-1', '1.0.0', ?, ?, ?, 'rain2002', 'researcher', 'ETF_AND_GOLD', 'PENDING', NULL, ?, ?)
        """,
        (fp, ev_hash, unused_tok.token_id, t0.isoformat(), t0.isoformat()),
    )
    c.commit()
    c.close()
    ok_unc, _ = reconcile_promotion(exp_reg, sig_reg, "prom-unconsumed")
    assert ok_unc is False
    assert exp_reg.get_promotion("prom-unconsumed")["state"] == "FAILED_RECOVERABLE"


def test_concurrent_promotion_attempts_only_one_wins(tmp_path):
    exp_reg, sig_reg, issuer, mint_jwt, rep, t0 = _setup_env(tmp_path)
    fp, _, ev_hash, app_jwt, res_jwt, tok1 = _seed_pair(exp_reg, sig_reg, issuer, mint_jwt, rep, t0)
    tok2 = issuer.issue(
        app_jwt, "researcher", "SIG-1", "1.0.0", "paper",
        as_of=t0, signal_fingerprint=fp, experiment_id="EXP-1", evidence_hash=ev_hash,
    )

    results = []
    barrier = threading.Barrier(2)

    def _run(tok):
        barrier.wait()
        ok, msg = promote_candidate_to_paper_shadow(
            exp_reg, "EXP-1", rep, "ETF_AND_GOLD",
            signal_registry=sig_reg, signal_id="SIG-1", version="1.0.0",
            requester_identity=res_jwt, approval_token=tok, as_of=t0,
        )
        results.append((ok, msg))

    t1 = threading.Thread(target=_run, args=(tok1,))
    t2 = threading.Thread(target=_run, args=(tok2,))
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    # Exactly one distinct token succeeds; both registries remain consistent
    assert sum(1 for ok, _ in results if ok) == 1
    assert sum(1 for ok, _ in results if not ok) == 1
    assert exp_reg.get("EXP-1")["status"] == "PAPER_SHADOW"
    assert sig_reg.get("SIG-1", "1.0.0")["stage"] == "paper"


def test_crash_after_pending_intent_retry_completes_with_same_token(tmp_path):
    exp_reg, sig_reg, issuer, mint_jwt, rep, t0 = _setup_env(tmp_path)
    fp, _, ev_hash, _, res_jwt, paper_tok = _seed_pair(exp_reg, sig_reg, issuer, mint_jwt, rep, t0)

    # Simulate crash immediately after PENDING intent persisted, before SignalRegistry consumed token
    now_iso = t0.isoformat()
    c = sqlite3.connect(exp_reg.db_path)
    c.execute(
        """
        INSERT INTO promotions (
            promotion_id, experiment_id, signal_id, signal_version, signal_fingerprint,
            evidence_hash, token_id, approver_id, requester_id, benchmark_name,
            state, last_error, created_at, updated_at
        ) VALUES ('prom-pending-1', 'EXP-1', 'SIG-1', '1.0.0', ?, ?, ?, 'rain2002', 'researcher', 'ETF_AND_GOLD', 'PENDING', NULL, ?, ?)
        """,
        (fp, ev_hash, paper_tok.token_id, now_iso, now_iso),
    )
    c.commit()
    c.close()
    assert sig_reg.get_consumed_token(paper_tok.token_id) is None
    assert sig_reg.get("SIG-1", "1.0.0")["stage"] == "validated"
    assert exp_reg.get("EXP-1")["status"] == "PASSED_WFA"

    # Retry with the exact same still-valid token -> resumes & completes without a second token
    ok, msg = promote_candidate_to_paper_shadow(
        exp_reg, "EXP-1", rep, "ETF_AND_GOLD",
        signal_registry=sig_reg, signal_id="SIG-1", version="1.0.0",
        requester_identity=res_jwt, approval_token=paper_tok, as_of=t0,
    )
    assert ok is True and "RECOVERED_PRE_TRANSITION" in msg
    assert exp_reg.get_promotion("prom-pending-1")["state"] == "COMPLETED"
    assert exp_reg.get("EXP-1")["status"] == "PAPER_SHADOW"
    assert exp_reg.get("EXP-1")["approved_by"] == "rain2002"
    assert sig_reg.get("SIG-1", "1.0.0")["stage"] == "paper"
    consumed = sig_reg.get_consumed_token(paper_tok.token_id)
    assert consumed is not None and consumed["approver_id"] == "rain2002"


def test_signal_transient_db_failure_then_retry_succeeds(tmp_path):
    exp_reg, sig_reg, issuer, mint_jwt, rep, t0 = _setup_env(tmp_path)
    _, _, _, _, res_jwt, paper_tok = _seed_pair(exp_reg, sig_reg, issuer, mint_jwt, rep, t0)

    # Inject transient failure in SignalRegistry when inserting into used_approval_tokens
    c = sqlite3.connect(sig_reg.db_path)
    c.execute(
        """
        CREATE TRIGGER fail_token_consume BEFORE INSERT ON used_approval_tokens
        BEGIN SELECT RAISE(ABORT, 'TRANSIENT_SIGNAL_DB_ERROR'); END;
        """
    )
    c.commit()
    c.close()

    ok1, msg1 = promote_candidate_to_paper_shadow(
        exp_reg, "EXP-1", rep, "ETF_AND_GOLD",
        signal_registry=sig_reg, signal_id="SIG-1", version="1.0.0",
        requester_identity=res_jwt, approval_token=paper_tok, as_of=t0,
    )
    assert ok1 is False and "TRANSIENT_SIGNAL_DB_ERROR" in msg1
    prom = exp_reg.get_promotion_by_token(paper_tok.token_id)
    assert prom["state"] == "FAILED_RECOVERABLE"
    assert sig_reg.get_consumed_token(paper_tok.token_id) is None
    assert sig_reg.get("SIG-1", "1.0.0")["stage"] == "validated"
    assert exp_reg.get("EXP-1")["status"] == "PASSED_WFA"

    # Clear transient fault and retry with the same token -> succeeds cleanly
    c = sqlite3.connect(sig_reg.db_path)
    c.execute("DROP TRIGGER fail_token_consume;")
    c.commit()
    c.close()

    ok2, msg2 = promote_candidate_to_paper_shadow(
        exp_reg, "EXP-1", rep, "ETF_AND_GOLD",
        signal_registry=sig_reg, signal_id="SIG-1", version="1.0.0",
        requester_identity=res_jwt, approval_token=paper_tok, as_of=t0,
    )
    assert ok2 is True and "RECOVERED_PRE_TRANSITION" in msg2
    assert exp_reg.get_promotion(prom["promotion_id"])["state"] == "COMPLETED"
    assert sig_reg.get_consumed_token(paper_tok.token_id) is not None
    assert sig_reg.get("SIG-1", "1.0.0")["stage"] == "paper"
    assert exp_reg.get("EXP-1")["status"] == "PAPER_SHADOW"


def test_expired_token_and_corrupted_promotion_record_fail_closed(tmp_path):
    exp_reg, sig_reg, issuer, mint_jwt, rep, t0 = _setup_env(tmp_path)
    fp, _, ev_hash, _, res_jwt, paper_tok = _seed_pair(exp_reg, sig_reg, issuer, mint_jwt, rep, t0)

    # Persist PENDING row, then retry AFTER token expiry -> fails closed, unconsumed
    now_iso = t0.isoformat()
    c = sqlite3.connect(exp_reg.db_path)
    c.execute(
        """
        INSERT INTO promotions (
            promotion_id, experiment_id, signal_id, signal_version, signal_fingerprint,
            evidence_hash, token_id, approver_id, requester_id, benchmark_name,
            state, last_error, created_at, updated_at
        ) VALUES ('prom-exp-1', 'EXP-1', 'SIG-1', '1.0.0', ?, ?, ?, 'rain2002', 'researcher', 'ETF_AND_GOLD', 'PENDING', NULL, ?, ?)
        """,
        (fp, ev_hash, paper_tok.token_id, now_iso, now_iso),
    )
    c.commit()
    c.close()

    ok_exp, msg_exp = promote_candidate_to_paper_shadow(
        exp_reg, "EXP-1", rep, "ETF_AND_GOLD",
        signal_registry=sig_reg, signal_id="SIG-1", version="1.0.0",
        requester_identity=res_jwt, approval_token=paper_tok, as_of=t0 + timedelta(seconds=1000),
    )
    assert ok_exp is False and "expired" in msg_exp
    assert sig_reg.get_consumed_token(paper_tok.token_id) is None
    assert exp_reg.get("EXP-1")["status"] == "PASSED_WFA"

    # Missing promotion record fails closed
    ok_miss, _ = reconcile_promotion(exp_reg, sig_reg, "does-not-exist")
    assert ok_miss is False

    # Corrupted signal_fingerprint in promotion record fails closed without altering signal/experiment
    c = sqlite3.connect(exp_reg.db_path)
    c.execute("UPDATE promotions SET signal_fingerprint = 'corrupted-fp' WHERE promotion_id = 'prom-exp-1'")
    c.commit()
    c.close()
    ok_corrupt, msg_corrupt = reconcile_promotion(exp_reg, sig_reg, "prom-exp-1")
    assert ok_corrupt is False and "signal_fingerprint mismatch" in msg_corrupt
    assert exp_reg.get_promotion("prom-exp-1")["state"] == "FAILED_RECOVERABLE"
    assert exp_reg.get("EXP-1")["status"] == "PASSED_WFA"

    # _update_promotion_state verifies rowcount == 1
    try:
        exp_reg._update_promotion_state("nonexistent-prom", "COMPLETED", None)
        assert False, "Expected RuntimeError for rowcount != 1"
    except RuntimeError as exc:
        assert "affected 0 rows" in str(exc)


def test_reconcile_verifies_authoritative_consumed_token_claims(tmp_path):
    exp_reg, sig_reg, issuer, mint_jwt, rep, t0 = _setup_env(tmp_path)
    fp, ev, ev_hash, _, res_jwt, paper_tok = _seed_pair(exp_reg, sig_reg, issuer, mint_jwt, rep, t0)

    # Consume token in SignalRegistry, leaving ExperimentRegistry in PASSED_WFA + promotion PENDING
    sig_reg.transition_stage(
        "SIG-1", "1.0.0", "paper",
        requester_identity=res_jwt, approval_token=paper_tok,
        validation_metrics=ev, experiment_id="EXP-1", require_evidence_binding=True, as_of=t0,
    )
    # Confirm authoritative consumed token stores all 7 immutable claims
    consumed = sig_reg.get_consumed_token(paper_tok.token_id)
    assert consumed is not None
    assert consumed["token_id"] == paper_tok.token_id
    assert consumed["approver_id"] == "rain2002"
    assert consumed["requester_id"] == "researcher"
    assert consumed["scope"] == "SIG-1@1.0.0:paper"
    assert consumed["signal_fingerprint"] == fp
    assert consumed["experiment_id"] == "EXP-1"
    assert consumed["evidence_hash"] == ev_hash

    now_iso = t0.isoformat()
    c = sqlite3.connect(exp_reg.db_path)
    c.execute(
        """
        INSERT INTO promotions (
            promotion_id, experiment_id, signal_id, signal_version, signal_fingerprint,
            evidence_hash, token_id, approver_id, requester_id, benchmark_name,
            state, last_error, created_at, updated_at
        ) VALUES ('prom-claims-1', 'EXP-1', 'SIG-1', '1.0.0', ?, ?, ?, 'rain2002', 'researcher', 'ETF_AND_GOLD', 'PENDING', NULL, ?, ?)
        """,
        (fp, ev_hash, paper_tok.token_id, now_iso, now_iso),
    )
    c.commit()
    c.close()

    # 1. Tampered evidence_hash in promotions after consumption -> rejected
    c = sqlite3.connect(exp_reg.db_path)
    c.execute("UPDATE promotions SET evidence_hash = 'tampered-ev-hash' WHERE promotion_id = 'prom-claims-1'")
    c.commit()
    c.close()
    ok, msg = reconcile_promotion(exp_reg, sig_reg, "prom-claims-1")
    assert ok is False and "evidence_hash mismatch" in msg
    assert exp_reg.get("EXP-1")["status"] == "PASSED_WFA"

    # 2. Tampered requester_id in promotions -> rejected
    c = sqlite3.connect(exp_reg.db_path)
    c.execute("UPDATE promotions SET evidence_hash = ?, requester_id = 'impostor' WHERE promotion_id = 'prom-claims-1'", (ev_hash,))
    c.commit()
    c.close()
    ok, msg = reconcile_promotion(exp_reg, sig_reg, "prom-claims-1")
    assert ok is False and "requester_id mismatch" in msg
    assert exp_reg.get("EXP-1")["status"] == "PASSED_WFA"

    # 3. Tampered experiment_id in promotions -> rejected
    c = sqlite3.connect(exp_reg.db_path)
    c.execute("UPDATE promotions SET requester_id = 'researcher', experiment_id = 'OTHER-EXP' WHERE promotion_id = 'prom-claims-1'")
    c.commit()
    c.close()
    ok, msg = reconcile_promotion(exp_reg, sig_reg, "prom-claims-1")
    assert ok is False and "experiment_id mismatch" in msg
    assert exp_reg.get("EXP-1")["status"] == "PASSED_WFA"

    # Restore valid experiment_id
    c = sqlite3.connect(exp_reg.db_path)
    c.execute("UPDATE promotions SET experiment_id = 'EXP-1' WHERE promotion_id = 'prom-claims-1'")
    c.commit()
    c.close()

    # 4. Consumed token scope mismatch -> rejected
    c = sqlite3.connect(sig_reg.db_path)
    c.execute("UPDATE used_approval_tokens SET scope = 'SIG-1@1.0.0:approved' WHERE token_id = ?", (paper_tok.token_id,))
    c.commit()
    c.close()
    ok, msg = reconcile_promotion(exp_reg, sig_reg, "prom-claims-1")
    assert ok is False and "scope mismatch" in msg
    assert exp_reg.get("EXP-1")["status"] == "PASSED_WFA"

    # 5. Missing consumed approval record (even while signal.stage == 'paper') -> rejected
    c = sqlite3.connect(sig_reg.db_path)
    c.execute("DELETE FROM used_approval_tokens WHERE token_id = ?", (paper_tok.token_id,))
    c.commit()
    c.close()
    ok, msg = reconcile_promotion(exp_reg, sig_reg, "prom-claims-1")
    assert ok is False and "not consumed" in msg
    assert exp_reg.get("EXP-1")["status"] == "PASSED_WFA"

    # Restore authoritative consumed token record (full signed envelope) and run concurrent reconciliations
    c = sqlite3.connect(sig_reg.db_path)
    c.execute(
        """
        INSERT INTO used_approval_tokens (
            token_id, approver_id, scope, used_at,
            requester_id, signal_fingerprint, experiment_id, evidence_hash,
            issuer, issued_at, expires_at, algorithm, key_id, signature
        ) VALUES (?, 'rain2002', 'SIG-1@1.0.0:paper', ?, 'researcher', ?, 'EXP-1', ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            paper_tok.token_id, now_iso, fp, ev_hash,
            paper_tok.issuer, paper_tok.issued_at, paper_tok.expires_at,
            paper_tok.algorithm, paper_tok.key_id, paper_tok.signature,
        ),
    )
    c.commit()
    c.close()

    rec_results = []
    barrier = threading.Barrier(2)

    def _rec():
        barrier.wait()
        rec_results.append(reconcile_promotion(exp_reg, sig_reg, "prom-claims-1"))

    t1, t2 = threading.Thread(target=_rec), threading.Thread(target=_rec)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert all(ok for ok, _ in rec_results)
    assert exp_reg.get_promotion("prom-claims-1")["state"] == "COMPLETED"
    assert exp_reg.get("EXP-1")["status"] == "PAPER_SHADOW"
    assert sig_reg.get("SIG-1", "1.0.0")["stage"] == "paper"


def test_signal_registry_v2_to_v3_migration_preserves_legacy_consumed_tokens(tmp_path):
    db_path = tmp_path / "legacy_v2.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE signals (
            signal_id TEXT NOT NULL, version TEXT NOT NULL, name TEXT NOT NULL,
            hypothesis TEXT NOT NULL, formula TEXT NOT NULL, params_json TEXT NOT NULL,
            asset_class TEXT NOT NULL, asset_universe_json TEXT NOT NULL DEFAULT '[]',
            timeframe TEXT NOT NULL DEFAULT 'EOD', observation_frequency TEXT NOT NULL DEFAULT 'daily',
            horizon_bars INTEGER NOT NULL, required_data_json TEXT NOT NULL DEFAULT '[]',
            data_vintage_hash TEXT NOT NULL, fingerprint TEXT NOT NULL,
            stage TEXT NOT NULL, notes TEXT NOT NULL DEFAULT '',
            metadata_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            PRIMARY KEY (signal_id, version)
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE signal_lifecycle_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, signal_id TEXT NOT NULL, version TEXT NOT NULL,
            from_stage TEXT, to_stage TEXT NOT NULL, actor TEXT NOT NULL, approver_id TEXT,
            token_id TEXT, reason TEXT NOT NULL, metrics_json TEXT, timestamp TEXT NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE used_approval_tokens (
            token_id TEXT PRIMARY KEY, approver_id TEXT NOT NULL, scope TEXT NOT NULL, used_at TEXT NOT NULL
        );
        """
    )
    conn.execute(
        "CREATE TABLE signal_evaluations (id INTEGER PRIMARY KEY AUTOINCREMENT, signal_id TEXT NOT NULL, version TEXT NOT NULL, eval_end TEXT NOT NULL, holdout_start TEXT NOT NULL, metrics_json TEXT NOT NULL, recorded_at TEXT NOT NULL);"
    )
    conn.execute(
        "CREATE TABLE schema_meta (id INTEGER PRIMARY KEY CHECK (id = 1), version INTEGER NOT NULL, migrated_at TEXT NOT NULL);"
    )
    conn.execute("INSERT INTO schema_meta VALUES (1, 2, '2026-12-20T00:00:00+00:00');")
    conn.execute(
        "INSERT INTO used_approval_tokens VALUES ('legacy-tok-1', 'rain2002', 'S1@1.0:paper', '2026-12-20T00:00:00+00:00');"
    )
    conn.commit()
    conn.close()

    reg = SignalRegistry(str(db_path))
    assert reg.get_schema_version() == 4
    # Repeated migration is idempotent
    reg_again = SignalRegistry(str(db_path))
    assert reg_again.get_schema_version() == 4
    tok = reg_again.get_consumed_token("legacy-tok-1")
    assert tok is not None
    assert tok["token_id"] == "legacy-tok-1"
    assert tok["approver_id"] == "rain2002"
    assert tok["scope"] == "S1@1.0:paper"
    assert tok["requester_id"] is None
    assert tok["signal_fingerprint"] is None
    assert tok["experiment_id"] is None
    assert tok["evidence_hash"] is None
    assert tok["signature"] is None
    assert tok["issuer"] is None


def test_envelope_cryptographic_reverification_defeats_dual_table_tampering(tmp_path):
    exp_reg, sig_reg, issuer, mint_jwt, rep, t0 = _setup_env(tmp_path)
    fp, ev, ev_hash, _, res_jwt, paper_tok = _seed_pair(exp_reg, sig_reg, issuer, mint_jwt, rep, t0)

    # Consume token while valid (used_at == t0 < expires_at == t0 + 900s)
    sig_reg.transition_stage(
        "SIG-1", "1.0.0", "paper",
        requester_identity=res_jwt, approval_token=paper_tok,
        validation_metrics=ev, experiment_id="EXP-1", require_evidence_binding=True, as_of=t0,
    )
    orig = sig_reg.get_consumed_token(paper_tok.token_id)
    assert orig is not None and orig["signature"] == paper_tok.signature

    c = sqlite3.connect(exp_reg.db_path)
    c.execute(
        """
        INSERT INTO promotions (
            promotion_id, experiment_id, signal_id, signal_version, signal_fingerprint,
            evidence_hash, token_id, approver_id, requester_id, benchmark_name,
            state, last_error, created_at, updated_at
        ) VALUES ('prom-env-1', 'EXP-1', 'SIG-1', '1.0.0', ?, ?, ?, 'rain2002', 'researcher', 'ETF_AND_GOLD', 'PENDING', NULL, ?, ?)
        """,
        (fp, ev_hash, paper_tok.token_id, t0.isoformat(), t0.isoformat()),
    )
    c.commit()
    c.close()

    def _restore_both():
        cs = sqlite3.connect(sig_reg.db_path)
        cs.execute(
            """
            UPDATE used_approval_tokens SET
                issuer=?, approver_id=?, requester_id=?, scope=?, issued_at=?, expires_at=?,
                algorithm=?, key_id=?, signature=?, signal_fingerprint=?, experiment_id=?,
                evidence_hash=?, used_at=?
            WHERE token_id=?
            """,
            (
                orig["issuer"], orig["approver_id"], orig["requester_id"], orig["scope"],
                orig["issued_at"], orig["expires_at"], orig["algorithm"], orig["key_id"],
                orig["signature"], orig["signal_fingerprint"], orig["experiment_id"],
                orig["evidence_hash"], orig["used_at"], paper_tok.token_id,
            ),
        )
        cs.commit()
        cs.close()
        ce = sqlite3.connect(exp_reg.db_path)
        ce.execute(
            """
            UPDATE promotions SET
                experiment_id='EXP-1', signal_id='SIG-1', signal_version='1.0.0',
                signal_fingerprint=?, evidence_hash=?, approver_id='rain2002', requester_id='researcher',
                state='PENDING', last_error=NULL
            WHERE promotion_id='prom-env-1'
            """,
            (fp, ev_hash),
        )
        ce.commit()
        ce.close()

    # 1. CRITICAL: Tampering with BOTH used_approval_tokens AND promotions consistently MUST FAIL signature check
    fake_ev = "f" * 64
    cs = sqlite3.connect(sig_reg.db_path)
    cs.execute("UPDATE used_approval_tokens SET evidence_hash = ? WHERE token_id = ?", (fake_ev, paper_tok.token_id))
    cs.commit()
    cs.close()
    ce = sqlite3.connect(exp_reg.db_path)
    ce.execute("UPDATE promotions SET evidence_hash = ? WHERE promotion_id = 'prom-env-1'", (fake_ev,))
    ce.commit()
    ce.close()
    ok_dual, msg_dual = reconcile_promotion(exp_reg, sig_reg, "prom-env-1")
    assert ok_dual is False and "Invalid approval signature" in msg_dual
    assert exp_reg.get("EXP-1")["status"] == "PASSED_WFA"

    # 2. Tampered signature, issuer, key_id, missing signature, invalid used_at
    import base64 as _b64

    _sig_raw = bytearray(_b64.urlsafe_b64decode(paper_tok.signature + "=" * ((4 - len(paper_tok.signature) % 4) % 4)))
    _sig_raw[0] ^= 0xFF
    bad_sig = _b64.urlsafe_b64encode(bytes(_sig_raw)).rstrip(b"=").decode("ascii")
    for label, sql, params, expected in [
        ("bad_sig", "UPDATE used_approval_tokens SET signature = ? WHERE token_id = ?", (bad_sig, paper_tok.token_id), "Invalid approval signature"),
        ("bad_issuer", "UPDATE used_approval_tokens SET issuer = 'evil-issuer' WHERE token_id = ?", (paper_tok.token_id,), "Untrusted token issuer"),
        ("bad_kid", "UPDATE used_approval_tokens SET key_id = 'unknown-kid' WHERE token_id = ?", (paper_tok.token_id,), "Unknown or ambiguous"),
        ("missing_sig", "UPDATE used_approval_tokens SET signature = NULL WHERE token_id = ?", (paper_tok.token_id,), "missing signed envelope field"),
        ("bad_used_at", "UPDATE used_approval_tokens SET used_at = 'not-a-timestamp' WHERE token_id = ?", (paper_tok.token_id,), "Invalid consumed token timestamp"),
    ]:
        _restore_both()
        cs = sqlite3.connect(sig_reg.db_path)
        cs.execute(sql, params)
        cs.commit()
        cs.close()
        ok_case, msg_case = reconcile_promotion(exp_reg, sig_reg, "prom-env-1")
        assert ok_case is False and expected in msg_case, f"Case {label} failed: {ok_case}, {msg_case}"
        assert exp_reg.get("EXP-1")["status"] == "PASSED_WFA"

    # 3. Valid baseline recovery succeeds when consumed_at (used_at) < expires_at
    # (Clock-advancing past expires_at is tested in test_deterministic_expiry_recovery_and_expired_at_consumption.)
    _restore_both()
    ok_recover, msg_recover = reconcile_promotion(exp_reg, sig_reg, "prom-env-1")
    assert ok_recover is True and "RECONCILED" in msg_recover
    assert exp_reg.get_promotion("prom-env-1")["state"] == "COMPLETED"
    assert exp_reg.get("EXP-1")["status"] == "PAPER_SHADOW"
    assert sig_reg.get("SIG-1", "1.0.0")["stage"] == "paper"


def test_deterministic_expiry_recovery_and_expired_at_consumption(tmp_path, monkeypatch):
    import trading_system.app.research.signal_registry as sr_mod

    exp_reg, sig_reg, issuer, mint_jwt, rep, t0 = _setup_env(tmp_path)
    fp, ev, ev_hash, app_jwt, res_jwt, _ = _seed_pair(exp_reg, sig_reg, issuer, mint_jwt, rep, t0)

    # Issue a short-lived token (60s TTL) consumed at t0 (strictly before expires_at = t0 + 60s)
    short_tok = issuer.issue(
        app_jwt, "researcher", "SIG-1", "1.0.0", "paper",
        ttl_seconds=60, as_of=t0,
        signal_fingerprint=fp, experiment_id="EXP-1", evidence_hash=ev_hash,
    )
    # Reset signal back to validated so we can consume short_tok in a clean test DB
    c = sqlite3.connect(sig_reg.db_path)
    c.execute("UPDATE signals SET stage = 'validated' WHERE signal_id = 'SIG-1' AND version = '1.0.0'")
    c.commit()
    c.close()

    sig_reg.transition_stage(
        "SIG-1", "1.0.0", "paper",
        requester_identity=res_jwt, approval_token=short_tok,
        validation_metrics=ev, experiment_id="EXP-1", require_evidence_binding=True, as_of=t0,
    )
    consumed = sig_reg.get_consumed_token(short_tok.token_id)
    consumed_dt = datetime.fromisoformat(consumed["used_at"])
    expires_dt = datetime.fromisoformat(consumed["expires_at"])
    assert consumed_dt < expires_dt

    c = sqlite3.connect(exp_reg.db_path)
    c.execute(
        """
        INSERT INTO promotions (
            promotion_id, experiment_id, signal_id, signal_version, signal_fingerprint,
            evidence_hash, token_id, approver_id, requester_id, benchmark_name,
            state, last_error, created_at, updated_at
        ) VALUES ('prom-exp-rec', 'EXP-1', 'SIG-1', '1.0.0', ?, ?, ?, 'rain2002', 'researcher', 'ETF_AND_GOLD', 'PENDING', NULL, ?, ?)
        """,
        (fp, ev_hash, short_tok.token_id, t0.isoformat(), t0.isoformat()),
    )
    c.commit()
    c.close()

    # Case A: Simulate wall-clock 2 hours past expires_at; recovery MUST succeed using used_at
    class _FutureDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return expires_dt + timedelta(hours=2)

    monkeypatch.setattr(sr_mod, "datetime", _FutureDatetime)
    ok_after_exp, msg_after = reconcile_promotion(exp_reg, sig_reg, "prom-exp-rec")
    assert ok_after_exp is True and "RECONCILED" in msg_after
    assert exp_reg.get_promotion("prom-exp-rec")["state"] == "COMPLETED"
    assert exp_reg.get("EXP-1")["status"] == "PAPER_SHADOW"

    # Case B: Token already expired AT consumption timestamp (used_at > expires_at) MUST fail closed
    c = sqlite3.connect(exp_reg.db_path)
    c.execute("UPDATE experiments SET status = 'PASSED_WFA', approved_by = NULL WHERE experiment_id = 'EXP-1'")
    c.execute("UPDATE promotions SET state = 'PENDING' WHERE promotion_id = 'prom-exp-rec'")
    c.commit()
    c.close()
    c = sqlite3.connect(sig_reg.db_path)
    c.execute("UPDATE used_approval_tokens SET used_at = ? WHERE token_id = ?", ((expires_dt + timedelta(seconds=10)).isoformat(), short_tok.token_id))
    c.commit()
    c.close()
    ok_late, msg_late = reconcile_promotion(exp_reg, sig_reg, "prom-exp-rec")
    assert ok_late is False and "expired" in msg_late
    assert exp_reg.get("EXP-1")["status"] == "PASSED_WFA"


def test_all_14_envelope_fields_tampering_rejected(tmp_path):
    exp_reg, sig_reg, issuer, mint_jwt, rep, t0 = _setup_env(tmp_path)
    fp, ev, ev_hash, _, res_jwt, paper_tok = _seed_pair(exp_reg, sig_reg, issuer, mint_jwt, rep, t0)

    sig_reg.transition_stage(
        "SIG-1", "1.0.0", "paper",
        requester_identity=res_jwt, approval_token=paper_tok,
        validation_metrics=ev, experiment_id="EXP-1", require_evidence_binding=True, as_of=t0,
    )
    orig = sig_reg.get_consumed_token(paper_tok.token_id)

    c = sqlite3.connect(exp_reg.db_path)
    c.execute(
        """
        INSERT INTO promotions (
            promotion_id, experiment_id, signal_id, signal_version, signal_fingerprint,
            evidence_hash, token_id, approver_id, requester_id, benchmark_name,
            state, last_error, created_at, updated_at
        ) VALUES ('prom-14', 'EXP-1', 'SIG-1', '1.0.0', ?, ?, ?, 'rain2002', 'researcher', 'ETF_AND_GOLD', 'PENDING', NULL, ?, ?)
        """,
        (fp, ev_hash, paper_tok.token_id, t0.isoformat(), t0.isoformat()),
    )
    c.commit()
    c.close()

    def _reset():
        cs = sqlite3.connect(sig_reg.db_path)
        cs.execute("DELETE FROM used_approval_tokens")
        cs.execute(
            """
            INSERT INTO used_approval_tokens (
                token_id, issuer, approver_id, requester_id, scope, issued_at, expires_at,
                algorithm, key_id, signature, signal_fingerprint, experiment_id, evidence_hash, used_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                orig["token_id"], orig["issuer"], orig["approver_id"], orig["requester_id"],
                orig["scope"], orig["issued_at"], orig["expires_at"], orig["algorithm"],
                orig["key_id"], orig["signature"], orig["signal_fingerprint"],
                orig["experiment_id"], orig["evidence_hash"], orig["used_at"],
            ),
        )
        cs.commit()
        cs.close()
        ce = sqlite3.connect(exp_reg.db_path)
        ce.execute(
            """
            UPDATE promotions SET
                token_id=?, experiment_id='EXP-1', signal_id='SIG-1', signal_version='1.0.0',
                signal_fingerprint=?, evidence_hash=?, approver_id='rain2002', requester_id='researcher',
                state='PENDING', last_error=NULL
            WHERE promotion_id='prom-14'
            """,
            (paper_tok.token_id, fp, ev_hash),
        )
        ce.execute("UPDATE experiments SET status='PASSED_WFA', approved_by=NULL WHERE experiment_id='EXP-1'")
        ce.commit()
        ce.close()

    import base64 as _b64

    sig_raw = bytearray(_b64.urlsafe_b64decode(orig["signature"] + "=" * ((4 - len(orig["signature"]) % 4) % 4)))
    sig_raw[0] ^= 0xFF
    flipped_sig = _b64.urlsafe_b64encode(bytes(sig_raw)).rstrip(b"=").decode("ascii")

    # (field_name, tampered_value, promotion_col_to_also_tamper_or_None)
    tamper_cases = [
        ("token_id", "sigapr-tampered-id", "token_id"),
        ("issuer", "evil-issuer", None),
        ("approver_id", "other-approver", "approver_id"),
        ("requester_id", "other-requester", "requester_id"),
        ("scope", "SIG-1@1.0.0:approved", None),
        ("issued_at", (t0 - timedelta(seconds=10)).isoformat(), None),
        ("expires_at", (t0 + timedelta(seconds=999)).isoformat(), None),
        ("algorithm", "RS256", None),
        ("key_id", "kms-tampered", None),
        ("signal_fingerprint", "a" * 64, "signal_fingerprint"),
        ("experiment_id", "OTHER-EXP", "experiment_id"),
        ("evidence_hash", "b" * 64, "evidence_hash"),
        ("used_at", "invalid-ts", None),
        ("signature", flipped_sig, None),
    ]
    for field_name, bad_val, prom_col in tamper_cases:
        _reset()
        cs = sqlite3.connect(sig_reg.db_path)
        cs.execute(f"UPDATE used_approval_tokens SET {field_name} = ?", (bad_val,))
        cs.commit()
        cs.close()
        if prom_col is not None:
            ce = sqlite3.connect(exp_reg.db_path)
            ce.execute(f"UPDATE promotions SET {prom_col} = ? WHERE promotion_id = 'prom-14'", (bad_val,))
            ce.commit()
            ce.close()
        ok, msg = reconcile_promotion(exp_reg, sig_reg, "prom-14")
        assert ok is False, f"Tampering {field_name} was unexpectedly accepted: {msg}"
        assert exp_reg.get("EXP-1")["status"] == "PASSED_WFA", f"Experiment advanced for tampered {field_name}"


def test_trusted_key_behavior_and_legacy_envelope_rejection(tmp_path):
    exp_reg, sig_reg, issuer, mint_jwt, rep, t0 = _setup_env(tmp_path)
    fp, ev, ev_hash, app_jwt, res_jwt, paper_tok = _seed_pair(exp_reg, sig_reg, issuer, mint_jwt, rep, t0)

    # Create a second keypair to test JWKS rotation, ambiguity, and outage
    kms_priv2 = ec.generate_private_key(ec.SECP256R1())
    kms_jwk2 = json.loads(ECAlgorithm.to_jwk(kms_priv2.public_key()))
    kms_jwk2.update({"kid": "kms-2", "use": "sig", "alg": "ES256"})
    idp_priv = ec.generate_private_key(ec.SECP256R1())
    idp_jwk = json.loads(ECAlgorithm.to_jwk(idp_priv.public_key()))
    idp_jwk.update({"kid": "idp-x", "use": "sig", "alg": "ES256"})

    # Consume token on primary sig_reg
    sig_reg.transition_stage(
        "SIG-1", "1.0.0", "paper",
        requester_identity=res_jwt, approval_token=paper_tok,
        validation_metrics=ev, experiment_id="EXP-1", require_evidence_binding=True, as_of=t0,
    )
    orig = sig_reg.get_consumed_token(paper_tok.token_id)

    c = sqlite3.connect(exp_reg.db_path)
    c.execute(
        """
        INSERT INTO promotions (
            promotion_id, experiment_id, signal_id, signal_version, signal_fingerprint,
            evidence_hash, token_id, approver_id, requester_id, benchmark_name,
            state, last_error, created_at, updated_at
        ) VALUES ('prom-keys', 'EXP-1', 'SIG-1', '1.0.0', ?, ?, ?, 'rain2002', 'researcher', 'ETF_AND_GOLD', 'PENDING', NULL, ?, ?)
        """,
        (fp, ev_hash, paper_tok.token_id, t0.isoformat(), t0.isoformat()),
    )
    c.commit()
    c.close()

    # 1. Missing key_id fails closed
    c = sqlite3.connect(sig_reg.db_path)
    c.execute("UPDATE used_approval_tokens SET key_id = NULL WHERE token_id = ?", (paper_tok.token_id,))
    c.commit()
    c.close()
    ok_no_kid, msg_no_kid = reconcile_promotion(exp_reg, sig_reg, "prom-keys")
    assert ok_no_kid is False and "key_id" in msg_no_kid

    # 2. Unsupported algorithm fails closed
    c = sqlite3.connect(sig_reg.db_path)
    c.execute("UPDATE used_approval_tokens SET key_id = ?, algorithm = 'HMAC-SHA256' WHERE token_id = ?", (orig["key_id"], paper_tok.token_id))
    c.commit()
    c.close()
    ok_alg, msg_alg = reconcile_promotion(exp_reg, sig_reg, "prom-keys")
    assert ok_alg is False and "alg=" in msg_alg

    # Restore valid envelope fields
    c = sqlite3.connect(sig_reg.db_path)
    c.execute("UPDATE used_approval_tokens SET algorithm = 'ES256', key_id = ? WHERE token_id = ?", (orig["key_id"], paper_tok.token_id))
    c.commit()
    c.close()

    # 3. Ambiguous key ID (two JWKs with identical kid) fails closed
    jwks_state = {"keys": [kms_jwk2, dict(kms_jwk2, kid="kms-1"), dict(kms_jwk2, kid="kms-1")], "fail": False}

    def _jwks_fn():
        if jwks_state["fail"]:
            raise RuntimeError("JWKS service down")
        return {"keys": list(jwks_state["keys"])}

    alt_pol = SignalAuthorizationPolicy(
        "rain-approval-svc",
        {"rain2002": {"validated", "paper"}},
        signature_verifier=AsymmetricApprovalSignatureVerifier(CachingJWKSProvider(_jwks_fn, ttl_seconds=300.0)),
    )
    alt_reg = SignalRegistry(sig_reg.db_path, authorization_policy=alt_pol)
    ok_amb, msg_amb = reconcile_promotion(exp_reg, alt_reg, "prom-keys")
    assert ok_amb is False and "Unknown or ambiguous" in msg_amb

    # 4. JWKS provider unavailable fails closed
    jwks_state["fail"] = True
    outage_pol = SignalAuthorizationPolicy(
        "rain-approval-svc",
        {"rain2002": {"validated", "paper"}},
        signature_verifier=AsymmetricApprovalSignatureVerifier(CachingJWKSProvider(_jwks_fn, ttl_seconds=300.0)),
    )
    outage_reg = SignalRegistry(sig_reg.db_path, authorization_policy=outage_pol)
    ok_out, msg_out = reconcile_promotion(exp_reg, outage_reg, "prom-keys")
    assert ok_out is False and "JWKS provider outage" in msg_out

    # 5. Unknown key ID (JWKS rotated without keeping kms-1) fails closed
    jwks_state["fail"] = False
    jwks_state["keys"] = [kms_jwk2]
    rot_pol = SignalAuthorizationPolicy(
        "rain-approval-svc",
        {"rain2002": {"validated", "paper"}},
        signature_verifier=AsymmetricApprovalSignatureVerifier(CachingJWKSProvider(_jwks_fn, ttl_seconds=300.0)),
    )
    rot_reg = SignalRegistry(sig_reg.db_path, authorization_policy=rot_pol)
    ok_unk, msg_unk = reconcile_promotion(exp_reg, rot_reg, "prom-keys")
    assert ok_unk is False and "Unknown or ambiguous" in msg_unk

    # 6. Legacy v2/v3 consumed-token row without signed envelope fails closed during reconcile_promotion
    c = sqlite3.connect(sig_reg.db_path)
    c.execute(
        "UPDATE used_approval_tokens SET issuer = NULL, issued_at = NULL, expires_at = NULL, algorithm = NULL, key_id = NULL, signature = NULL WHERE token_id = ?",
        (paper_tok.token_id,),
    )
    c.commit()
    c.close()
    ok_leg, msg_leg = reconcile_promotion(exp_reg, sig_reg, "prom-keys")
    assert ok_leg is False and "missing signed envelope field" in msg_leg
    assert exp_reg.get("EXP-1")["status"] == "PASSED_WFA"


def test_genuine_v3_to_v4_migration_rejects_reconciliation_without_envelope(tmp_path):
    exp_reg = ExperimentRegistry(str(tmp_path / "exp_v3.db"))
    exp_reg.record(
        ExperimentRecord(
            experiment_id="EXP-V3",
            hypothesis="Legacy v3 migration test",
            strategy_family="macro_asset_allocation",
            params={"lookback": 20},
            seed=11,
            data_vintage_hash="v2026-12-20",
            train_start="2020-01-01",
            train_end="2023-12-31",
            oos_start="2024-01-01",
            oos_end="2024-12-20",
            net_cagr=0.22,
            net_sharpe=1.45,
            max_drawdown=-0.10,
            deflated_sharpe=0.92,
            status="PASSED_WFA",
            commit_hash="c76e89d",
        )
    )

    # Build a genuine legacy v3 SignalRegistry SQLite DB:
    # includes the 4 v3 claim columns, EXCLUDES the 6 v4 signed-envelope columns.
    db_path = tmp_path / "legacy_v3.db"
    now_iso = "2026-12-24T12:00:00+00:00"
    legacy_fp = "1" * 64
    legacy_ev = "2" * 64
    legacy_tok_id = "legacy-v3-tok-1"

    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE signals (
            signal_id TEXT NOT NULL, version TEXT NOT NULL, name TEXT NOT NULL,
            hypothesis TEXT NOT NULL, formula TEXT NOT NULL, params_json TEXT NOT NULL,
            asset_class TEXT NOT NULL, asset_universe_json TEXT NOT NULL DEFAULT '[]',
            timeframe TEXT NOT NULL DEFAULT 'EOD', observation_frequency TEXT NOT NULL DEFAULT 'daily',
            horizon_bars INTEGER NOT NULL, required_data_json TEXT NOT NULL DEFAULT '[]',
            data_vintage_hash TEXT NOT NULL, fingerprint TEXT NOT NULL,
            stage TEXT NOT NULL, notes TEXT NOT NULL DEFAULT '',
            metadata_json TEXT NOT NULL DEFAULT '{}', created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
            PRIMARY KEY (signal_id, version)
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE signal_lifecycle_events (
            id INTEGER PRIMARY KEY AUTOINCREMENT, signal_id TEXT NOT NULL, version TEXT NOT NULL,
            from_stage TEXT, to_stage TEXT NOT NULL, actor TEXT NOT NULL, approver_id TEXT,
            token_id TEXT, reason TEXT NOT NULL, metrics_json TEXT, timestamp TEXT NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE TABLE used_approval_tokens (
            token_id TEXT PRIMARY KEY,
            approver_id TEXT NOT NULL,
            scope TEXT NOT NULL,
            used_at TEXT NOT NULL,
            requester_id TEXT,
            signal_fingerprint TEXT,
            experiment_id TEXT,
            evidence_hash TEXT
        );
        """
    )
    conn.execute(
        "CREATE TABLE signal_evaluations (id INTEGER PRIMARY KEY AUTOINCREMENT, signal_id TEXT NOT NULL, version TEXT NOT NULL, eval_end TEXT NOT NULL, holdout_start TEXT NOT NULL, metrics_json TEXT NOT NULL, recorded_at TEXT NOT NULL);"
    )
    conn.execute(
        "CREATE TABLE schema_meta (id INTEGER PRIMARY KEY CHECK (id = 1), version INTEGER NOT NULL, migrated_at TEXT NOT NULL);"
    )
    conn.execute("INSERT INTO schema_meta VALUES (1, 3, ?);", (now_iso,))
    conn.execute(
        """
        INSERT INTO signals VALUES (
            'SIG-V3', '1.0.0', 'Legacy V3 Sig', 'H', 'F', '{}', 'EQUITY_ETF', '[]',
            'EOD', 'daily', 1, '[]', 'v2026-12-20', ?, 'paper', '', '{}', ?, ?
        );
        """,
        (legacy_fp, now_iso, now_iso),
    )
    conn.execute(
        """
        INSERT INTO used_approval_tokens (
            token_id, approver_id, scope, used_at,
            requester_id, signal_fingerprint, experiment_id, evidence_hash
        ) VALUES (?, 'rain2002', 'SIG-V3@1.0.0:paper', ?, 'researcher', ?, 'EXP-V3', ?);
        """,
        (legacy_tok_id, now_iso, legacy_fp, legacy_ev),
    )
    conn.commit()
    conn.close()

    # Open through normal SignalRegistry migration path (v3 -> v4)
    kms_priv = ec.generate_private_key(ec.SECP256R1())
    kms_jwk = json.loads(ECAlgorithm.to_jwk(kms_priv.public_key()))
    kms_jwk.update({"kid": "kms-v3", "use": "sig", "alg": "ES256"})
    policy = SignalAuthorizationPolicy(
        "rain-approval-svc",
        {"rain2002": {"validated", "paper"}},
        signature_verifier=AsymmetricApprovalSignatureVerifier(CachingJWKSProvider(lambda: {"keys": [kms_jwk]})),
    )
    sig_reg = SignalRegistry(str(db_path), authorization_policy=policy)
    assert sig_reg.get_schema_version() == 4

    # All 4 v3 claim columns preserved; all 6 v4 envelope columns NULL
    tok = sig_reg.get_consumed_token(legacy_tok_id)
    assert tok is not None
    assert tok["token_id"] == legacy_tok_id
    assert tok["approver_id"] == "rain2002"
    assert tok["scope"] == "SIG-V3@1.0.0:paper"
    assert tok["requester_id"] == "researcher"
    assert tok["signal_fingerprint"] == legacy_fp
    assert tok["experiment_id"] == "EXP-V3"
    assert tok["evidence_hash"] == legacy_ev
    for col in ("issuer", "issued_at", "expires_at", "algorithm", "key_id", "signature"):
        assert tok[col] is None

    # Create pending promotion referencing the migrated legacy v3 token
    ce = sqlite3.connect(exp_reg.db_path)
    ce.execute(
        """
        INSERT INTO promotions (
            promotion_id, experiment_id, signal_id, signal_version, signal_fingerprint,
            evidence_hash, token_id, approver_id, requester_id, benchmark_name,
            state, last_error, created_at, updated_at
        ) VALUES ('prom-legacy-v3', 'EXP-V3', 'SIG-V3', '1.0.0', ?, ?, ?, 'rain2002', 'researcher', 'ETF_AND_GOLD', 'PENDING', NULL, ?, ?)
        """,
        (legacy_fp, legacy_ev, legacy_tok_id, now_iso, now_iso),
    )
    ce.commit()
    ce.close()

    # Reconcile MUST fail closed due to missing signed envelope; experiment stays PASSED_WFA
    ok, msg = reconcile_promotion(exp_reg, sig_reg, "prom-legacy-v3")
    assert ok is False and "missing signed envelope field" in msg
    assert exp_reg.get_promotion("prom-legacy-v3")["state"] == "FAILED_RECOVERABLE"
    assert exp_reg.get("EXP-V3")["status"] == "PASSED_WFA"

    # Repeated migration is idempotent and leaves all preserved legacy claims unchanged
    sig_reg_again = SignalRegistry(str(db_path), authorization_policy=policy)
    assert sig_reg_again.get_schema_version() == 4
    tok_after = sig_reg_again.get_consumed_token(legacy_tok_id)
    assert tok_after == tok
