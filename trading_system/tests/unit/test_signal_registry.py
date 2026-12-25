"""Asymmetric OIDC/JWT JWKS security, adversarial auth, and migration rollback tests."""

import json
import secrets
import sqlite3
from datetime import datetime, timedelta, timezone

import jwt
import numpy as np
import pandas as pd
import pytest
from cryptography.hazmat.primitives.asymmetric import ec, rsa
from jwt.algorithms import ECAlgorithm, RSAAlgorithm

from trading_system.app.research.signal_registry import (
    CURRENT_SCHEMA_VERSION,
    ApprovalSignatureVerifier,
    ApprovalSigningProvider,
    ApprovalToken,
    AsymmetricApprovalSignatureVerifier,
    CachingJWKSProvider,
    ExternalApprovalServiceClient,
    OIDCJWTVerifier,
    SignalApprovalIssuer,
    SignalAuthorizationPolicy,
    SignalRecord,
    SignalRegistry,
    compute_signal_fingerprint,
    evaluate_signal_ic,
    resolve_annualization_factor,
)


def _gen_rsa_pair(kid: str = "rsa-k1"):
    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    jwk = json.loads(RSAAlgorithm.to_jwk(priv.public_key()))
    jwk["kid"] = kid
    jwk["use"] = "sig"
    jwk["alg"] = "RS256"
    return priv, jwk


def _gen_ec_pair(kid: str = "ec-k1"):
    priv = ec.generate_private_key(ec.SECP256R1())
    jwk = json.loads(ECAlgorithm.to_jwk(priv.public_key()))
    jwk["kid"] = kid
    jwk["use"] = "sig"
    jwk["alg"] = "ES256"
    return priv, jwk


def _sign_test_jwt(
    priv_key,
    kid: str,
    alg: str = "RS256",
    sub: str = "rain2002",
    iss: str = "https://idp.example.test",
    aud: str = "signal-registry",
    amr=None,
    acr: str = "urn:mace:incommon:iap:silver",
    exp_offset_s: int = 900,
    nbf_offset_s: int = -5,
    iat_offset_s: int = -5,
) -> str:
    now = datetime.now(timezone.utc)
    claims = {
        "iss": iss,
        "aud": aud,
        "sub": sub,
        "iat": int((now + timedelta(seconds=iat_offset_s)).timestamp()),
        "nbf": int((now + timedelta(seconds=nbf_offset_s)).timestamp()),
        "exp": int((now + timedelta(seconds=exp_offset_s)).timestamp()),
        "amr": ["pwd", "mfa"] if amr is None else amr,
        "acr": acr,
    }
    return jwt.encode(claims, priv_key, algorithm=alg, headers={"kid": kid})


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


def test_oidc_jwt_asymmetric_verification_rotation_and_adversarial_matrix(tmp_path):
    rsa_priv1, rsa_jwk1 = _gen_rsa_pair("rsa-k1")
    rsa_priv2, rsa_jwk2 = _gen_rsa_pair("rsa-k2")
    ec_priv, ec_jwk = _gen_ec_pair("ec-k1")
    jwks_state = {"keys": [rsa_jwk1, ec_jwk]}

    verifier = OIDCJWTVerifier(
        trusted_issuer="https://idp.example.test",
        expected_audience="signal-registry",
        jwks_provider=lambda: jwks_state,
        allowed_algorithms=("RS256", "ES256"),
        required_acr={"urn:mace:incommon:iap:silver"},
    )

    # 1. Valid RS256 and ES256 signed JWTs pass
    t_rsa = _sign_test_jwt(rsa_priv1, "rsa-k1", alg="RS256", sub="rain2002")
    claims = verifier.verify_jwt(t_rsa)
    assert claims.subject == "rain2002" and claims.algorithm == "RS256" and claims.key_id == "rsa-k1"

    t_ec = _sign_test_jwt(ec_priv, "ec-k1", alg="ES256", sub="researcher")
    assert verifier.verify_jwt(t_ec).algorithm == "ES256"

    # 2. Invalid signature (signed with wrong RSA key)
    with pytest.raises(PermissionError, match="JWT verification failed"):
        verifier.verify_jwt(_sign_test_jwt(rsa_priv2, "rsa-k1", alg="RS256"))

    # 3. Unknown key id
    with pytest.raises(PermissionError, match="Unknown or ambiguous JWKS key id"):
        verifier.verify_jwt(_sign_test_jwt(rsa_priv2, "rsa-unknown", alg="RS256"))

    # 4. JWKS key rotation: add rsa-k2, retire rsa-k1
    jwks_state["keys"] = [rsa_jwk2, ec_jwk]
    assert verifier.verify_jwt(_sign_test_jwt(rsa_priv2, "rsa-k2", alg="RS256")).key_id == "rsa-k2"
    with pytest.raises(PermissionError, match="Unknown or ambiguous JWKS key id"):
        verifier.verify_jwt(t_rsa)
    # Restore k1 for subsequent tests
    jwks_state["keys"] = [rsa_jwk1, ec_jwk]

    # 5. Disallowed / symmetric algorithms & alg/kty mismatch
    hs_tok = jwt.encode(
        {"iss": "https://idp.example.test", "aud": "signal-registry", "sub": "rain2002", "iat": 1, "nbf": 1, "exp": 9999999999, "amr": ["mfa"]},
        "secret" * 8,
        algorithm="HS256",
        headers={"kid": "rsa-k1"},
    )
    with pytest.raises(PermissionError, match="Unsupported or disallowed JWT alg"):
        verifier.verify_jwt(hs_tok)
    with pytest.raises(PermissionError, match="JWK alg='RS256' does not match JWT header alg='ES256'"):
        verifier.verify_jwt(_sign_test_jwt(ec_priv, "rsa-k1", alg="ES256"))
    # Also verify alg/kty mismatch when JWK omits alg metadata
    rsa_no_alg = {k: v for k, v in rsa_jwk1.items() if k != "alg"}
    v_no_alg = OIDCJWTVerifier("https://idp.example.test", "signal-registry", lambda: {"keys": [rsa_no_alg]})
    with pytest.raises(PermissionError, match="alg/kty mismatch"):
        v_no_alg.verify_jwt(_sign_test_jwt(ec_priv, "rsa-k1", alg="ES256"))

    # 6. Invalid issuer, audience, expired, not-yet-valid, missing sub, missing MFA, malformed, forged object
    with pytest.raises(PermissionError, match="JWT verification failed"):
        verifier.verify_jwt(_sign_test_jwt(rsa_priv1, "rsa-k1", iss="https://evil.test"))
    with pytest.raises(PermissionError, match="JWT verification failed"):
        verifier.verify_jwt(_sign_test_jwt(rsa_priv1, "rsa-k1", aud="wrong-aud"))
    with pytest.raises(PermissionError, match="JWT verification failed"):
        verifier.verify_jwt(_sign_test_jwt(rsa_priv1, "rsa-k1", exp_offset_s=-120))
    with pytest.raises(PermissionError, match="JWT verification failed"):
        verifier.verify_jwt(_sign_test_jwt(rsa_priv1, "rsa-k1", nbf_offset_s=600))
    with pytest.raises(PermissionError, match="non-empty 'sub'"):
        verifier.verify_jwt(_sign_test_jwt(rsa_priv1, "rsa-k1", sub="   "))
    with pytest.raises(PermissionError, match="MFA"):
        verifier.verify_jwt(_sign_test_jwt(rsa_priv1, "rsa-k1", amr=["pwd"]))
    with pytest.raises(PermissionError, match="acr"):
        verifier.verify_jwt(_sign_test_jwt(rsa_priv1, "rsa-k1", acr="weak-acr"))
    with pytest.raises(PermissionError, match="Malformed"):
        verifier.verify_jwt("not.a.jwt.token")
    with pytest.raises(PermissionError, match="Malformed"):
        verifier.verify_jwt({"sub": "rain2002"})  # type: ignore[arg-type]

    # 7. Full SignalRegistry privileged transition with JWTs + replay protection
    tok_key = secrets.token_bytes(32)
    issuer = SignalApprovalIssuer("rain-approval-svc", tok_key, identity_verifier=verifier)
    policy = SignalAuthorizationPolicy(
        trusted_issuer="rain-approval-svc",
        secret_key=tok_key,
        approvers={"rain2002": {"validated", "paper", "approved", "retired"}},
    )
    reg = SignalRegistry(str(tmp_path / "signals.db"), authorization_policy=policy, identity_verifier=verifier)
    reg.register(_rec())
    reg.transition_stage("SIG-MOM-20", "1.0.0", "registered", requested_by="researcher")
    reg.transition_stage("SIG-MOM-20", "1.0.0", "research", requested_by="researcher")

    approver_jwt = _sign_test_jwt(rsa_priv1, "rsa-k1", sub="rain2002")
    researcher_jwt = _sign_test_jwt(ec_priv, "ec-k1", alg="ES256", sub="researcher")
    unauth_jwt = _sign_test_jwt(rsa_priv1, "rsa-k1", sub="intern")

    # Unauthorized approver, self-approval, wrong scope
    with pytest.raises(PermissionError, match="Unknown or untrusted approver"):
        reg.transition_stage(
            "SIG-MOM-20", "1.0.0", "validated",
            requester_identity=researcher_jwt,
            approval_token=issuer.issue(unauth_jwt, "researcher", "SIG-MOM-20", "1.0.0", "validated"),
            validation_metrics={"rank_ic": 0.05},
        )
    with pytest.raises(PermissionError, match="Self-approval"):
        reg.transition_stage(
            "SIG-MOM-20", "1.0.0", "validated",
            requester_identity=approver_jwt,
            approval_token=issuer.issue(approver_jwt, "rain2002", "SIG-MOM-20", "1.0.0", "validated"),
            validation_metrics={"rank_ic": 0.05},
        )
    with pytest.raises(PermissionError, match="Invalid approval scope"):
        reg.transition_stage(
            "SIG-MOM-20", "1.0.0", "validated",
            requester_identity=researcher_jwt,
            approval_token=issuer.issue(approver_jwt, "researcher", "SIG-MOM-20", "1.0.0", "approved"),
            validation_metrics={"rank_ic": 0.05},
        )

    # Valid transition + replay rejected
    ok_tok = issuer.issue(approver_jwt, "researcher", "SIG-MOM-20", "1.0.0", "validated")
    out = reg.transition_stage(
        "SIG-MOM-20", "1.0.0", "validated",
        requester_identity=researcher_jwt, approval_token=ok_tok, validation_metrics={"rank_ic": 0.05},
    )
    assert out["stage"] == "validated"
    reg.transition_stage("SIG-MOM-20", "1.0.0", "research", requested_by="researcher")
    with pytest.raises(PermissionError, match="already used"):
        reg.transition_stage(
            "SIG-MOM-20", "1.0.0", "validated",
            requester_identity=researcher_jwt, approval_token=ok_tok, validation_metrics={"rank_ic": 0.05},
        )

    # Missing provider config fails closed
    reg_none = SignalRegistry(str(tmp_path / "none.db"))
    reg_none.register(_rec())
    reg_none.transition_stage("SIG-MOM-20", "1.0.0", "registered", requested_by="researcher")
    reg_none.transition_stage("SIG-MOM-20", "1.0.0", "research", requested_by="researcher")
    with pytest.raises(PermissionError, match="Trusted SignalAuthorizationPolicy and IdentityVerifier required"):
        reg_none.transition_stage("SIG-MOM-20", "1.0.0", "validated", requested_by="researcher")


def test_complete_migration_rollback_and_recovery(tmp_path):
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
    orig_tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    orig_sig_cols = {r[1] for r in conn.execute("PRAGMA table_info(signals)").fetchall()}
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

    c = sqlite3.connect(str(db_path))
    assert {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()} == orig_tables
    assert {r[1] for r in c.execute("PRAGMA table_info(signals)").fetchall()} == orig_sig_cols
    assert c.execute("SELECT version FROM schema_meta WHERE id = 1").fetchone()[0] == 1
    assert c.execute("SELECT fingerprint FROM signals WHERE signal_id='S1'").fetchone()[0] == "fp-legacy"
    assert c.execute("SELECT COUNT(*) FROM signal_lifecycle_events").fetchone()[0] == 1
    assert c.execute("SELECT COUNT(*) FROM signal_evaluations").fetchone()[0] == 1
    c.execute("DROP TRIGGER fail_meta_update;")
    c.commit()
    c.close()

    reg = SignalRegistry(str(db_path))
    assert reg.get_schema_version() == CURRENT_SCHEMA_VERSION
    assert reg.get("S1", "1.0")["fingerprint"] == "fp-legacy"
    assert reg.get("S1", "1.0")["timeframe"] == "LEGACY_UNSPECIFIED"

    # Future schema version rejected
    c = sqlite3.connect(str(db_path))
    c.execute("UPDATE schema_meta SET version = 999 WHERE id = 1")
    c.commit()
    c.close()
    with pytest.raises(RuntimeError, match="Unsupported future SignalRegistry schema version"):
        SignalRegistry(str(db_path))


def test_positional_label_rejection_and_fingerprint_sanity():
    rng = np.random.default_rng(11)
    holdout = pd.Timestamp("2025-01-01T00:00:00Z")
    dates = pd.bdate_range("2024-11-01", periods=30, tz="UTC")
    sig = pd.Series(rng.normal(size=30), index=dates)
    fwd = pd.Series(0.002 * sig.to_numpy() + rng.normal(0.0, 0.005, size=30), index=dates)
    lbl_ok = pd.Series(dates + pd.Timedelta(hours=6), index=dates)

    with pytest.raises(ValueError, match="Positional DatetimeIndex is rejected"):
        evaluate_signal_ic(sig, fwd, dates + pd.Timedelta(hours=6), holdout, "daily")  # type: ignore[arg-type]
    assert evaluate_signal_ic(sig, fwd, lbl_ok, holdout, "daily")["observations"] == 30
    assert compute_signal_fingerprint(_rec(asset_universe=("GOLDBEES.NS", "NIFTYBEES.NS"))) == compute_signal_fingerprint(_rec())
    assert resolve_annualization_factor("monthly") == 12.0
    with pytest.raises(ValueError, match="Unsupported or ambiguous"):
        resolve_annualization_factor("1m")


def test_caching_jwks_provider_rotation_outage_and_jwk_metadata_hardening():
    rsa_priv1, rsa_jwk1 = _gen_rsa_pair("rsa-k1")
    rsa_priv2, rsa_jwk2 = _gen_rsa_pair("rsa-k2")
    t0 = datetime(2026, 12, 24, 12, 0, 0, tzinfo=timezone.utc)
    state = {"keys": [rsa_jwk1], "calls": 0, "fail": False}

    def _fetcher():
        state["calls"] += 1
        if state["fail"]:
            raise RuntimeError("upstream 503")
        return {"keys": list(state["keys"])}

    # Invalid TTL rejected
    with pytest.raises(ValueError, match="ttl_seconds"):
        CachingJWKSProvider(_fetcher, ttl_seconds=0)
    with pytest.raises(ValueError, match="ttl_seconds"):
        CachingJWKSProvider(_fetcher, ttl_seconds=9999)

    provider = CachingJWKSProvider(_fetcher, ttl_seconds=300.0)
    verifier = OIDCJWTVerifier(
        trusted_issuer="https://idp.example.test",
        expected_audience="signal-registry",
        jwks_provider=provider,
        allowed_algorithms=("RS256",),
        leeway_seconds=30,
    )

    def _signed(priv, kid, typ="JWT", iat_s=0, nbf_s=0, exp_s=600, amr=None):
        claims = {
            "iss": "https://idp.example.test",
            "aud": "signal-registry",
            "sub": "rain2002",
            "iat": int((t0 + timedelta(seconds=iat_s)).timestamp()),
            "nbf": int((t0 + timedelta(seconds=nbf_s)).timestamp()),
            "exp": int((t0 + timedelta(seconds=exp_s)).timestamp()),
            "amr": ["pwd", "mfa"] if amr is None else amr,
        }
        headers = {"kid": kid}
        if typ is not None:
            headers["typ"] = typ
        return jwt.encode(claims, priv, algorithm="RS256", headers=headers)

    # 1. TTL caching: two verifications within TTL cause only 1 fetch
    assert verifier.verify(_signed(rsa_priv1, "rsa-k1"), as_of=t0) == "rain2002"
    assert verifier.verify(_signed(rsa_priv1, "rsa-k1", typ="AT+JWT"), as_of=t0 + timedelta(seconds=60)) == "rain2002"
    assert state["calls"] == 1

    # 2. Rotation-triggered refresh on unknown kid
    state["keys"] = [rsa_jwk2]
    assert verifier.verify(_signed(rsa_priv2, "rsa-k2"), as_of=t0 + timedelta(seconds=65)) == "rain2002"
    assert state["calls"] == 2

    # 3. Provider outage after TTL expires fails closed
    state["fail"] = True
    with pytest.raises(PermissionError, match="JWKS provider outage"):
        verifier.verify(_signed(rsa_priv2, "rsa-k2"), as_of=t0 + timedelta(seconds=400))

    # 4. Token-type confusion rejected
    state["fail"] = False
    for bad_typ in ("refresh", "id+jwt"):
        with pytest.raises(PermissionError, match="Disallowed JWT token type"):
            verifier.verify(_signed(rsa_priv2, "rsa-k2", typ=bad_typ), as_of=t0 + timedelta(seconds=410))

    # 5. Deterministic as_of time checks (expired, not-yet-valid, future-issued)
    with pytest.raises(PermissionError, match="expired"):
        verifier.verify(_signed(rsa_priv2, "rsa-k2", exp_s=100), as_of=t0 + timedelta(seconds=410))
    with pytest.raises(PermissionError, match="not yet valid"):
        verifier.verify(_signed(rsa_priv2, "rsa-k2", nbf_s=600, exp_s=900), as_of=t0 + timedelta(seconds=410))
    with pytest.raises(PermissionError, match="future"):
        verifier.verify(_signed(rsa_priv2, "rsa-k2", iat_s=600, exp_s=900), as_of=t0 + timedelta(seconds=410))

    # 6. Single-factor AMR rejected
    for weak_amr in (["pwd"], ["sms"]):
        with pytest.raises(PermissionError, match="MFA"):
            verifier.verify(_signed(rsa_priv2, "rsa-k2", amr=weak_amr), as_of=t0 + timedelta(seconds=100))

    # 7. Invalid leeway_seconds rejected
    for bad_leeway in (-1, 999, True):
        with pytest.raises(ValueError, match="leeway_seconds"):
            OIDCJWTVerifier("https://idp.example.test", "signal-registry", provider, leeway_seconds=bad_leeway)

    # 8. JWK metadata mismatches (use, key_ops, alg) rejected
    for label, patch in [
        ("use", {"use": "enc"}),
        ("key_ops", {"key_ops": ["sign"]}),
        ("alg", {"alg": "ES256"}),
    ]:
        bad_jwk = dict(rsa_jwk2)
        bad_jwk.update(patch)
        v_bad = OIDCJWTVerifier("https://idp.example.test", "signal-registry", lambda j=bad_jwk: {"keys": [j]})
        with pytest.raises(PermissionError, match=f"JWK {label}"):
            v_bad.verify(_signed(rsa_priv2, "rsa-k2"), as_of=t0 + timedelta(seconds=100))


def test_external_approval_service_and_signing_provider_fail_closed(tmp_path):
    import base64
    from dataclasses import replace

    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec, padding
    from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

    idp_priv, idp_jwk = _gen_rsa_pair("idp-k1")
    idp_verifier = OIDCJWTVerifier("https://idp.example.test", "signal-registry", lambda: {"keys": [idp_jwk]})
    approver_jwt = _sign_test_jwt(idp_priv, "idp-k1", sub="rain2002")
    researcher_jwt = _sign_test_jwt(idp_priv, "idp-k1", sub="researcher")

    # Separate asymmetric KMS keypairs for approval token signing (RS256 & ES256)
    appr_rsa_priv, appr_rsa_jwk = _gen_rsa_pair("kms-rsa-1")
    _, wrong_rsa_jwk = _gen_rsa_pair("kms-rsa-1")  # same kid, different public key
    appr_ec_priv, appr_ec_jwk = _gen_ec_pair("kms-ec-1")

    class _AsymKMSSigner(ApprovalSigningProvider):
        def __init__(self, priv, alg: str, kid: str, fail: bool = False):
            self._priv = priv
            self.algorithm = alg
            self.key_id = kid
            self._fail = fail

        def sign(self, payload: bytes) -> str:
            if self._fail:
                raise ConnectionError("KMS unreachable")
            if self.algorithm == "RS256":
                sig = self._priv.sign(payload, padding.PKCS1v15(), hashes.SHA256())
            elif self.algorithm == "ES256":
                der_sig = self._priv.sign(payload, ec.ECDSA(hashes.SHA256()))
                r, s = decode_dss_signature(der_sig)
                sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
            else:
                raise ValueError(f"Unsupported test alg {self.algorithm}")
            return base64.urlsafe_b64encode(sig).rstrip(b"=").decode("ascii")

    # 1. Default unconfigured external service client fails closed
    client = ExternalApprovalServiceClient()
    with pytest.raises(PermissionError, match="unavailable or not configured"):
        client.request_approval(approver_jwt, "researcher", "SIG-MOM-20", "1.0.0", "validated")

    # 2. Missing verifier / mixing HMAC + external verifier rejected
    with pytest.raises(ValueError, match="Provide an external signature_verifier"):
        SignalAuthorizationPolicy("rain-approval-svc", approvers={"rain2002": {"validated"}})
    with pytest.raises(ValueError, match="Do not pass both"):
        SignalAuthorizationPolicy(
            "rain-approval-svc",
            approvers={"rain2002": {"validated"}},
            secret_key=secrets.token_bytes(32),
            signature_verifier=ApprovalSignatureVerifier(),
        )
    with pytest.raises(ValueError, match="Do not pass both"):
        SignalApprovalIssuer(
            "rain-approval-svc",
            secret_key=secrets.token_bytes(32),
            identity_verifier=idp_verifier,
            signing_provider=ApprovalSigningProvider(),
        )

    # 3. Default unconfigured ApprovalSigningProvider fails closed inside SignalApprovalIssuer
    issuer_unconf = SignalApprovalIssuer("rain-approval-svc", identity_verifier=idp_verifier, signing_provider=ApprovalSigningProvider())
    with pytest.raises(PermissionError, match="unsupported"):
        issuer_unconf.issue(approver_jwt, "researcher", "SIG-MOM-20", "1.0.0", "validated")

    # 4. External signing outage fails closed
    issuer_down = SignalApprovalIssuer(
        "rain-approval-svc",
        identity_verifier=idp_verifier,
        signing_provider=_AsymKMSSigner(appr_rsa_priv, "RS256", "kms-rsa-1", fail=True),
    )
    with pytest.raises(PermissionError, match="Signing provider unavailable"):
        issuer_down.issue(approver_jwt, "researcher", "SIG-MOM-20", "1.0.0", "validated")

    # 5. Complete RS256 and ES256 asymmetric signer -> verifier -> SignalRegistry round trips
    jwks_state = {"keys": [appr_rsa_jwk, appr_ec_jwk], "fail": False}

    def _fetch_appr_jwks():
        if jwks_state["fail"]:
            raise RuntimeError("JWKS endpoint 503")
        return {"keys": list(jwks_state["keys"])}

    asym_verifier = AsymmetricApprovalSignatureVerifier(CachingJWKSProvider(_fetch_appr_jwks, ttl_seconds=300.0))
    policy = SignalAuthorizationPolicy(
        trusted_issuer="rain-approval-svc",
        approvers={"rain2002": {"validated", "paper", "approved", "retired"}},
        signature_verifier=asym_verifier,
    )
    issuer_rsa = SignalApprovalIssuer(
        "rain-approval-svc",
        identity_verifier=idp_verifier,
        signing_provider=_AsymKMSSigner(appr_rsa_priv, "RS256", "kms-rsa-1"),
    )
    issuer_ec = SignalApprovalIssuer(
        "rain-approval-svc",
        identity_verifier=idp_verifier,
        signing_provider=_AsymKMSSigner(appr_ec_priv, "ES256", "kms-ec-1"),
    )

    t0 = datetime.now(timezone.utc)
    rsa_tok = issuer_rsa.issue(approver_jwt, "researcher", "SIG-MOM-20", "1.0.0", "validated", as_of=t0)
    ec_tok = issuer_ec.issue(approver_jwt, "researcher", "SIG-MOM-20", "1.0.0", "paper", as_of=t0)

    # Direct verification passes for both RS256 and ES256
    policy.verify_token(rsa_tok, "SIG-MOM-20", "1.0.0", "validated", requested_by="researcher", as_of=t0)
    policy.verify_token(ec_tok, "SIG-MOM-20", "1.0.0", "paper", requested_by="researcher", as_of=t0)

    # 6. Tampered payload, wrong public key, unknown kid, unsupported alg, malformed sig
    with pytest.raises(PermissionError, match="Invalid approval signature"):
        policy.verify_token(replace(rsa_tok, scope="SIG-MOM-20@1.0.0:approved"), "SIG-MOM-20", "1.0.0", "approved", requested_by="researcher", as_of=t0)
    with pytest.raises(PermissionError, match="Unknown or ambiguous approval key id"):
        policy.verify_token(replace(rsa_tok, key_id="kms-missing"), "SIG-MOM-20", "1.0.0", "validated", requested_by="researcher", as_of=t0)
    with pytest.raises(PermissionError, match="Unsupported or disallowed approval signature alg"):
        policy.verify_token(replace(rsa_tok, algorithm="HMAC-SHA256"), "SIG-MOM-20", "1.0.0", "validated", requested_by="researcher", as_of=t0)
    with pytest.raises(PermissionError, match="Unsupported or disallowed approval signature alg"):
        policy.verify_token(replace(rsa_tok, algorithm="none"), "SIG-MOM-20", "1.0.0", "validated", requested_by="researcher", as_of=t0)
    with pytest.raises(PermissionError, match="Malformed base64url"):
        policy.verify_token(replace(rsa_tok, signature="!!!not-base64!!!"), "SIG-MOM-20", "1.0.0", "validated", requested_by="researcher", as_of=t0)

    wrong_key_policy = SignalAuthorizationPolicy(
        trusted_issuer="rain-approval-svc",
        approvers={"rain2002": {"validated"}},
        signature_verifier=AsymmetricApprovalSignatureVerifier(lambda: {"keys": [wrong_rsa_jwk]}),
    )
    with pytest.raises(PermissionError, match="Invalid approval signature"):
        wrong_key_policy.verify_token(rsa_tok, "SIG-MOM-20", "1.0.0", "validated", requested_by="researcher", as_of=t0)

    # 7. Unconfigured base ApprovalSignatureVerifier fails closed
    unconf_policy = SignalAuthorizationPolicy(
        trusted_issuer="rain-approval-svc",
        approvers={"rain2002": {"validated"}},
        signature_verifier=ApprovalSignatureVerifier(),
    )
    with pytest.raises(PermissionError, match="External ApprovalSignatureVerifier is not configured"):
        unconf_policy.verify_token(rsa_tok, "SIG-MOM-20", "1.0.0", "validated", requested_by="researcher", as_of=t0)

    # 8. External JWKS verification outage fails closed
    jwks_state["fail"] = True
    outage_policy = SignalAuthorizationPolicy(
        trusted_issuer="rain-approval-svc",
        approvers={"rain2002": {"validated"}},
        signature_verifier=AsymmetricApprovalSignatureVerifier(CachingJWKSProvider(_fetch_appr_jwks, ttl_seconds=300.0)),
    )
    with pytest.raises(PermissionError, match="JWKS provider outage"):
        outage_policy.verify_token(rsa_tok, "SIG-MOM-20", "1.0.0", "validated", requested_by="researcher", as_of=t0)
    jwks_state["fail"] = False

    # 9. Wrong issuer, requester, scope, self-approval, expired
    with pytest.raises(PermissionError, match="Untrusted token issuer"):
        policy.verify_token(replace(rsa_tok, issuer="evil-issuer"), "SIG-MOM-20", "1.0.0", "validated", requested_by="researcher", as_of=t0)
    with pytest.raises(PermissionError, match="requester_id does not match"):
        policy.verify_token(rsa_tok, "SIG-MOM-20", "1.0.0", "validated", requested_by="other-user", as_of=t0)
    with pytest.raises(PermissionError, match="Invalid approval scope"):
        policy.verify_token(rsa_tok, "SIG-MOM-20", "1.0.0", "paper", requested_by="researcher", as_of=t0)
    self_tok = issuer_rsa.issue(approver_jwt, "rain2002", "SIG-MOM-20", "1.0.0", "validated", as_of=t0)
    with pytest.raises(PermissionError, match="Self-approval"):
        policy.verify_token(self_tok, "SIG-MOM-20", "1.0.0", "validated", requested_by="rain2002", as_of=t0)
    with pytest.raises(PermissionError, match="expired"):
        policy.verify_token(rsa_tok, "SIG-MOM-20", "1.0.0", "validated", requested_by="researcher", as_of=t0 + timedelta(seconds=1000))

    # 10. ExternalApprovalServiceClient refuses unverified/forged tokens & requires policy
    with pytest.raises(PermissionError, match="requires authorization_policy"):
        ExternalApprovalServiceClient("https://kms.internal/approve", transport=lambda **_k: rsa_tok).request_approval(
            approver_jwt, "researcher", "SIG-MOM-20", "1.0.0", "validated", as_of=t0
        )
    forged_tok = replace(rsa_tok, signature=base64.urlsafe_b64encode(b"forged").decode("ascii"))
    with pytest.raises(PermissionError, match="Invalid approval signature"):
        ExternalApprovalServiceClient(
            "https://kms.internal/approve", transport=lambda **_k: forged_tok, authorization_policy=policy
        ).request_approval(approver_jwt, "researcher", "SIG-MOM-20", "1.0.0", "validated", as_of=t0)
    verified_tok = ExternalApprovalServiceClient(
        "https://kms.internal/approve", transport=lambda **_k: rsa_tok, authorization_policy=policy
    ).request_approval(approver_jwt, "researcher", "SIG-MOM-20", "1.0.0", "validated", as_of=t0)
    assert verified_tok == rsa_tok

    # 11. Isolated HMAC test policy rejects asymmetric tokens (cannot silently fall back)
    hmac_only_policy = SignalAuthorizationPolicy(
        trusted_issuer="rain-approval-svc",
        approvers={"rain2002": {"validated"}},
        secret_key=secrets.token_bytes(32),
    )
    with pytest.raises(PermissionError, match="Isolated test HMAC verifier rejects algorithm"):
        hmac_only_policy.verify_token(rsa_tok, "SIG-MOM-20", "1.0.0", "validated", requested_by="researcher", as_of=t0)

    # 12. Full SignalRegistry privileged transition + replay rejection using asymmetric tokens
    reg = SignalRegistry(str(tmp_path / "asym_signals.db"), authorization_policy=policy, identity_verifier=idp_verifier)
    reg.register(_rec())
    reg.transition_stage("SIG-MOM-20", "1.0.0", "registered", requested_by="researcher")
    reg.transition_stage("SIG-MOM-20", "1.0.0", "research", requested_by="researcher")
    out = reg.transition_stage(
        "SIG-MOM-20", "1.0.0", "validated",
        requester_identity=researcher_jwt, approval_token=verified_tok, validation_metrics={"rank_ic": 0.05}, as_of=t0,
    )
    assert out["stage"] == "validated"
    reg.transition_stage("SIG-MOM-20", "1.0.0", "research", requested_by="researcher")
    with pytest.raises(PermissionError, match="already used"):
        reg.transition_stage(
            "SIG-MOM-20", "1.0.0", "validated",
            requester_identity=researcher_jwt, approval_token=verified_tok, validation_metrics={"rank_ic": 0.05}, as_of=t0,
        )


def test_jose_es256_interop_and_adversarial_encoding():
    import base64

    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric import ec

    ec_priv1, ec_jwk1 = _gen_ec_pair("es-k1")
    ec_priv2, ec_jwk2 = _gen_ec_pair("es-k2")
    _, wrong_ec_jwk1 = _gen_ec_pair("es-k1")
    jwks_state = {"keys": [ec_jwk1], "calls": 0}

    def _fetch_jwks():
        jwks_state["calls"] += 1
        return {"keys": list(jwks_state["keys"])}

    verifier = AsymmetricApprovalSignatureVerifier(CachingJWKSProvider(_fetch_jwks, ttl_seconds=300.0))
    t0 = datetime(2026, 12, 24, 18, 0, 0, tzinfo=timezone.utc)

    # 1. Interoperability: PyJWT-generated ES256 signature verified via same JWKS public key
    pyjwt_tok = _sign_test_jwt(ec_priv1, "es-k1", alg="ES256", sub="rain2002")
    hdr_b64, pay_b64, sig_b64 = pyjwt_tok.split(".")
    signing_input = f"{hdr_b64}.{pay_b64}".encode("ascii")
    verifier.verify(signing_input, sig_b64, "ES256", "es-k1", as_of=t0)
    assert jwks_state["calls"] == 1

    # 2. Invalid signature (flipped byte) rejected
    raw_valid = bytearray(base64.urlsafe_b64decode(sig_b64 + "=" * ((4 - len(sig_b64) % 4) % 4)))
    raw_valid[0] ^= 0xFF
    bad_sig_b64 = base64.urlsafe_b64encode(bytes(raw_valid)).rstrip(b"=").decode("ascii")
    with pytest.raises(PermissionError, match="Invalid approval signature"):
        verifier.verify(signing_input, bad_sig_b64, "ES256", "es-k1", as_of=t0)

    # 3. DER-encoded ECDSA signature MUST be rejected under JOSE ES256
    der_sig = ec_priv1.sign(signing_input, ec.ECDSA(hashes.SHA256()))
    assert len(der_sig) != 64
    der_b64 = base64.urlsafe_b64encode(der_sig).rstrip(b"=").decode("ascii")
    with pytest.raises(PermissionError, match="expected 64-byte raw R\\|\\|S"):
        verifier.verify(signing_input, der_b64, "ES256", "es-k1", as_of=t0)

    # 4. Incorrect raw signature lengths rejected
    for bad_len in (0, 32, 63, 65, 96):
        b64 = base64.urlsafe_b64encode(b"\x01" * bad_len).rstrip(b"=").decode("ascii")
        expected_msg = "missing or malformed" if bad_len == 0 else "expected 64-byte raw R\\|\\|S"
        with pytest.raises(PermissionError, match=expected_msg):
            verifier.verify(signing_input, b64, "ES256", "es-k1", as_of=t0)

    # 5. Invalid R / S scalar values (zero and >= P-256 curve order) rejected
    p256_n = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
    for r_val, s_val in [(0, 1), (1, 0), (p256_n, 1), (1, p256_n)]:
        raw_rs = r_val.to_bytes(32, "big") + s_val.to_bytes(32, "big")
        b64_rs = base64.urlsafe_b64encode(raw_rs).rstrip(b"=").decode("ascii")
        with pytest.raises(PermissionError, match="R/S scalar value"):
            verifier.verify(signing_input, b64_rs, "ES256", "es-k1", as_of=t0)

    # 6. Wrong public key & unknown key ID rejected
    wrong_verifier = AsymmetricApprovalSignatureVerifier(lambda: {"keys": [wrong_ec_jwk1]})
    with pytest.raises(PermissionError, match="Invalid approval signature"):
        wrong_verifier.verify(signing_input, sig_b64, "ES256", "es-k1", as_of=t0)
    with pytest.raises(PermissionError, match="Unknown or ambiguous approval key id"):
        verifier.verify(signing_input, sig_b64, "ES256", "es-unknown", as_of=t0)

    # 7. JWKS cache refresh & key rotation for AsymmetricApprovalSignatureVerifier
    jwks_state["keys"] = [ec_jwk2]
    tok2 = _sign_test_jwt(ec_priv2, "es-k2", alg="ES256", sub="rain2002")
    h2, p2, s2 = tok2.split(".")
    calls_before = jwks_state["calls"]
    verifier.verify(f"{h2}.{p2}".encode("ascii"), s2, "ES256", "es-k2", as_of=t0 + timedelta(seconds=30))
    assert jwks_state["calls"] == calls_before + 1
    with pytest.raises(PermissionError, match="Unknown or ambiguous approval key id"):
        verifier.verify(signing_input, sig_b64, "ES256", "es-k1", as_of=t0 + timedelta(seconds=35))

    # 8. Strict canonical unpadded JOSE base64url checks (ES256 & RS256)
    for bad_pad in (s2 + "=", s2 + "==", s2 + "===", s2 + "======"):
        with pytest.raises(PermissionError, match="padding '=' is prohibited"):
            verifier.verify(f"{h2}.{p2}".encode("ascii"), bad_pad, "ES256", "es-k2", as_of=t0 + timedelta(seconds=35))
    for bad_ws in (" " + s2, s2 + " ", s2 + "\n", "\t" + s2, s2[:10] + " " + s2[10:]):
        with pytest.raises(PermissionError, match="whitespace is prohibited"):
            verifier.verify(f"{h2}.{p2}".encode("ascii"), bad_ws, "ES256", "es-k2", as_of=t0 + timedelta(seconds=35))
    for bad_alpha in (s2[:-1] + "+", s2[:-1] + "/", s2[:-1] + "!", s2[:-1] + "."):
        with pytest.raises(PermissionError, match="invalid alphabet character"):
            verifier.verify(f"{h2}.{p2}".encode("ascii"), bad_alpha, "ES256", "es-k2", as_of=t0 + timedelta(seconds=35))

    # Non-canonical base64url: flip unused low trailing bits of the final char
    b64_alphabet = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_"
    last_idx = b64_alphabet.index(s2[-1])
    noncanonical_last = b64_alphabet[last_idx ^ 1]
    assert noncanonical_last != s2[-1]
    noncanonical_sig = s2[:-1] + noncanonical_last
    with pytest.raises(PermissionError, match="non-canonical base64url encoding"):
        verifier.verify(f"{h2}.{p2}".encode("ascii"), noncanonical_sig, "ES256", "es-k2", as_of=t0 + timedelta(seconds=35))

    # Valid unpadded RS256 signature still verifies, and padded/whitespace RS256 rejected
    rsa_priv, rsa_jwk = _gen_rsa_pair("rs-k1")
    rsa_verifier = AsymmetricApprovalSignatureVerifier(lambda: {"keys": [rsa_jwk]})
    rs_tok = _sign_test_jwt(rsa_priv, "rs-k1", alg="RS256", sub="rain2002")
    rh, rp, rs = rs_tok.split(".")
    rsa_verifier.verify(f"{rh}.{rp}".encode("ascii"), rs, "RS256", "rs-k1", as_of=t0)
    with pytest.raises(PermissionError, match="padding '=' is prohibited"):
        rsa_verifier.verify(f"{rh}.{rp}".encode("ascii"), rs + "==", "RS256", "rs-k1", as_of=t0)
    with pytest.raises(PermissionError, match="whitespace is prohibited"):
        rsa_verifier.verify(f"{rh}.{rp}".encode("ascii"), " " + rs, "RS256", "rs-k1", as_of=t0)
