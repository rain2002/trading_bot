"""
Stage 2, Step 1 (Security & Compatibility Hardened): Versioned Signal Registry.

Strictly isolated from production bots (etf_gold_bot, bond_cash_bot, run_manager, cro).
Key invariants:
- Cryptographically authenticated HMAC-SHA256 ApprovalTokens issued by a separate
  SignalApprovalIssuer boundary; caller-constructed dataclasses or tampered tokens
  fail closed. Residual limitation: production deployment must source secrets from an
  external KMS/OIDC boundary rather than in-process memory.
- Idempotent, transactional SQLite schema migrations from legacy v1 (fa47047) to v2.
- Immutable SHA-256 fingerprint covers all 13 meaning-affecting fields (mutable
  lifecycle/annotation fields `stage`, `notes`, and `metadata` are intentionally excluded).
- Ambiguous frequency aliases (such as `1m`) are rejected; intraday annualization uses
  explicit `market_session_hours` rather than silently assuming US equity hours globally.
- Holdout isolation requires explicit, 1-to-1 aligned, timezone-aware signal AND
  label-end timestamps; reordered/duplicated/missing/mismatched mappings fail closed.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import secrets
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from statistics import NormalDist
from typing import Any, Dict, List, Optional, Set, Tuple, Union

import numpy as np
import pandas as pd
from scipy.stats import spearmanr


CURRENT_SCHEMA_VERSION = 4

SIGNAL_LIFECYCLE_STAGES: Tuple[str, ...] = (
    "discovered",
    "registered",
    "research",
    "validated",
    "paper",
    "approved",
    "monitored",
    "degraded",
    "suspended",
    "retired",
)

ALLOWED_TRANSITIONS: Dict[str, Set[str]] = {
    "discovered": {"registered", "retired"},
    "registered": {"research", "retired"},
    "research": {"validated", "retired"},
    "validated": {"paper", "research", "retired"},
    "paper": {"approved", "research", "suspended", "retired"},
    "approved": {"monitored", "suspended", "retired"},
    "monitored": {"degraded", "suspended", "retired"},
    "degraded": {"monitored", "suspended", "retired"},
    "suspended": {"monitored", "research", "retired"},
    "retired": set(),
}

APPROVAL_REQUIRED_STAGES: Set[str] = {"validated", "paper", "approved", "retired"}

# Market session hours reference (must be supplied explicitly for non-US intraday evaluations)
MARKET_SESSION_HOURS: Dict[str, float] = {
    "US_EQUITY": 6.5,
    "NSE_EQUITY": 6.25,
}

# Explicit, unambiguous frequency names only ('1m' intentionally removed)
SUPPORTED_FREQUENCIES: Set[str] = {
    "daily",
    "1d",
    "weekly",
    "1w",
    "monthly",
    "hourly",
    "1h",
    "15min",
    "5min",
    "1min",
}


def resolve_annualization_factor(
    observation_frequency: str,
    market_session_hours: Optional[float] = None,
) -> float:
    """
    Resolves annualization periods/year from an explicit, unambiguous frequency name.
    For intraday frequencies, `market_session_hours` MUST be provided explicitly
    (e.g., 6.5 for US equities, 6.25 for NSE) so US assumptions are never silently applied.
    """
    key = str(observation_frequency or "").strip().lower()
    if key not in SUPPORTED_FREQUENCIES:
        raise ValueError(
            f"FAIL_CLOSED: Unsupported or ambiguous observation_frequency={observation_frequency!r}. "
            f"Supported (note '1m' removed; use 'monthly' or '1min'): {sorted(SUPPORTED_FREQUENCIES)}."
        )
    if key in ("daily", "1d"):
        return 252.0
    if key in ("weekly", "1w"):
        return 52.0
    if key == "monthly":
        return 12.0

    # Intraday frequencies require explicit market_session_hours
    if market_session_hours is None or isinstance(market_session_hours, bool) or not math.isfinite(float(market_session_hours)) or float(market_session_hours) <= 0.0:
        raise ValueError(
            f"FAIL_CLOSED: Intraday frequency {observation_frequency!r} requires explicit positive "
            "market_session_hours (e.g. 6.5 for US, 6.25 for NSE)."
        )
    hrs = float(market_session_hours)
    if hrs > 24.0:
        raise ValueError(f"FAIL_CLOSED: market_session_hours={hrs} exceeds 24h.")
    if key in ("hourly", "1h"):
        return 252.0 * hrs
    if key == "15min":
        return 252.0 * hrs * 4.0
    if key == "5min":
        return 252.0 * hrs * 12.0
    if key == "1min":
        return 252.0 * hrs * 60.0
    raise ValueError(f"FAIL_CLOSED: Unhandled frequency {observation_frequency!r}.")


def _normalize_utc_timestamp(ts: Any, label: str = "timestamp") -> pd.Timestamp:
    if ts is None:
        raise ValueError(f"FAIL_CLOSED: Missing {label}.")
    t = pd.Timestamp(ts)
    if pd.isna(t):
        raise ValueError(f"FAIL_CLOSED: Invalid {label}={ts!r}.")
    if t.tzinfo is None:
        raise ValueError(f"FAIL_CLOSED: {label} must be timezone-aware (got naive {t!r}).")
    return t.tz_convert("UTC")


def _normalize_utc_index(index: pd.DatetimeIndex, label: str = "index") -> pd.DatetimeIndex:
    if not isinstance(index, pd.DatetimeIndex) or len(index) == 0:
        raise ValueError(f"FAIL_CLOSED: {label} must be a non-empty DatetimeIndex.")
    if index.tz is None:
        raise ValueError(f"FAIL_CLOSED: {label} must be timezone-aware (got naive DatetimeIndex).")
    idx_utc = index.tz_convert("UTC")
    if idx_utc.has_duplicates:
        raise ValueError(f"FAIL_CLOSED: {label} contains duplicate timestamps.")
    if not idx_utc.is_monotonic_increasing:
        raise ValueError(f"FAIL_CLOSED: {label} must be strictly chronologically ordered.")
    return idx_utc


def _assert_pre_holdout(
    index: pd.DatetimeIndex,
    holdout_start: pd.Timestamp,
    label: str = "index",
) -> pd.DatetimeIndex:
    idx_utc = _normalize_utc_index(index, label)
    h_utc = _normalize_utc_timestamp(holdout_start, "holdout_start")
    if idx_utc.max() >= h_utc:
        raise RuntimeError(
            f"FAIL_CLOSED: {label} touched locked holdout window "
            f"(max={idx_utc.max().isoformat()} >= holdout_start={h_utc.isoformat()})."
        )
    return idx_utc


def _align_signal_returns_and_labels(
    signal_values: pd.Series,
    forward_returns: pd.Series,
    label_end_timestamps: pd.Series,
    holdout_start: pd.Timestamp,
) -> pd.DataFrame:
    if not isinstance(signal_values, pd.Series) or not isinstance(forward_returns, pd.Series):
        raise ValueError("FAIL_CLOSED: signal_values and forward_returns must be pandas Series.")
    if label_end_timestamps is None:
        raise ValueError("FAIL_CLOSED: Missing label_end_timestamps.")
    if not isinstance(label_end_timestamps, pd.Series):
        raise ValueError(
            "FAIL_CLOSED: Positional DatetimeIndex is rejected; label_end_timestamps must be an "
            "explicitly indexed pandas Series mapping signal_timestamp -> label_end_timestamp."
        )

    h_utc = _normalize_utc_timestamp(holdout_start, "holdout_start")
    sig_idx = _assert_pre_holdout(signal_values.index, h_utc, "signal_values")
    ret_idx = _assert_pre_holdout(forward_returns.index, h_utc, "forward_returns")

    lbl_map_idx = _normalize_utc_index(label_end_timestamps.index, "label_end_timestamps.index")
    if not lbl_map_idx.equals(sig_idx):
        raise ValueError(
            "FAIL_CLOSED: label_end_timestamps Series index must match signal_values index exactly "
            "(no reordered, duplicate, missing, or mismatched label mappings)."
        )
    lbl_raw = pd.DatetimeIndex(label_end_timestamps.tolist())
    if len(lbl_raw) == 0 or lbl_raw.tz is None or lbl_raw.isna().any():
        raise ValueError("FAIL_CLOSED: label_end_timestamps must be non-empty, non-null, and timezone-aware.")
    lbl_utc = lbl_raw.tz_convert("UTC")

    if (lbl_utc < sig_idx).any():
        raise ValueError("FAIL_CLOSED: label_end_timestamp precedes signal observation timestamp.")
    if lbl_utc.max() >= h_utc:
        raise RuntimeError(
            f"FAIL_CLOSED: Forward-return label horizon crossed into locked holdout window "
            f"(max_label_end={lbl_utc.max().isoformat()} >= holdout_start={h_utc.isoformat()})."
        )

    s_norm = pd.Series(signal_values.to_numpy(dtype=float), index=sig_idx, name="signal")
    r_norm = pd.Series(forward_returns.to_numpy(dtype=float), index=ret_idx, name="fwd_ret")
    l_norm = pd.Series(lbl_utc, index=sig_idx, name="label_end")
    df = pd.concat([s_norm, r_norm, l_norm], axis=1).dropna(subset=["signal", "fwd_ret", "label_end"])
    if df.empty:
        raise ValueError("FAIL_CLOSED: No overlapping finite observations between signal and forward returns.")
    if not np.isfinite(df["signal"].to_numpy()).all() or not np.isfinite(df["fwd_ret"].to_numpy()).all():
        raise ValueError("FAIL_CLOSED: Non-finite values detected in signal or forward returns.")
    return df


@dataclass(frozen=True)
class SignalRecord:
    """
    Immutable fields included in fingerprint (13):
      signal_id, version, name, hypothesis, formula, params, asset_class,
      asset_universe, timeframe, observation_frequency, horizon_bars,
      required_data, data_vintage_hash.
    Intentionally excluded mutable/annotation fields:
      stage (lifecycle state), notes (free-text), metadata (non-semantic annotations).
    """
    signal_id: str
    version: str
    name: str
    hypothesis: str
    formula: str
    params: Dict[str, Any]
    asset_class: str
    timeframe: str
    observation_frequency: str
    horizon_bars: int
    required_data: Tuple[str, ...]
    data_vintage_hash: str
    asset_universe: Tuple[str, ...] = ()
    stage: str = "discovered"
    notes: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)


ALLOWED_APPROVAL_ALGORITHMS: Set[str] = {"RS256", "ES256"}


def compute_evidence_hash(evidence: Dict[str, Any]) -> str:
    """Canonical deterministic SHA-256 digest of validation evidence / metrics."""
    if not isinstance(evidence, dict) or not evidence:
        raise ValueError("FAIL_CLOSED: Validation evidence must be a non-empty dict.")
    canonical = json.dumps(_canonicalize_nested(evidence), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class ApprovalToken:
    token_id: str
    issuer: str
    approver_id: str
    requester_id: str
    scope: str  # "{signal_id}@{version}:{target_stage}"
    issued_at: str  # UTC ISO-8601
    expires_at: str  # UTC ISO-8601
    signature: str  # Base64url asymmetric signature (RS256/ES256) or test-only HMAC-SHA256 hex
    algorithm: str = "HMAC-SHA256"
    key_id: Optional[str] = None
    signal_fingerprint: Optional[str] = None
    experiment_id: Optional[str] = None
    evidence_hash: Optional[str] = None


def _token_signing_payload(
    token_id: str,
    issuer: str,
    approver_id: str,
    requester_id: str,
    scope: str,
    issued_at: str,
    expires_at: str,
    algorithm: str = "HMAC-SHA256",
    key_id: Optional[str] = None,
    signal_fingerprint: Optional[str] = None,
    experiment_id: Optional[str] = None,
    evidence_hash: Optional[str] = None,
) -> bytes:
    canonical = json.dumps(
        {
            "token_id": str(token_id).strip(),
            "issuer": str(issuer).strip(),
            "approver_id": str(approver_id).strip(),
            "requester_id": str(requester_id).strip(),
            "scope": str(scope).strip(),
            "issued_at": str(issued_at).strip(),
            "expires_at": str(expires_at).strip(),
            "algorithm": str(algorithm).strip().upper(),
            "key_id": str(key_id).strip() if key_id is not None else "",
            "signal_fingerprint": str(signal_fingerprint).strip() if signal_fingerprint is not None else "",
            "experiment_id": str(experiment_id).strip() if experiment_id is not None else "",
            "evidence_hash": str(evidence_hash).strip() if evidence_hash is not None else "",
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return canonical.encode("utf-8")


ALLOWED_JWT_ALGORITHMS: Set[str] = {"RS256", "ES256"}
DEFAULT_MFA_AMR: Set[str] = {"mfa", "hwk", "swk", "otp", "webauthn"}


@dataclass(frozen=True)
class VerifiedJWTClaims:
    """Claims derived strictly from a cryptographically verified asymmetric OIDC/JWT."""
    subject: str
    issuer: str
    audience: Any
    key_id: str
    algorithm: str
    amr: Tuple[str, ...]
    acr: Optional[str]
    issued_at: datetime
    expires_at: datetime


class CachingJWKSProvider:
    """
    Concrete JWKS provider with bounded TTL caching, rotation-triggered refresh,
    and strict fail-closed behavior on stale cache or provider outage.
    """

    def __init__(self, fetcher: Any, ttl_seconds: float = 300.0):
        if not callable(fetcher):
            raise ValueError("FAIL_CLOSED: JWKS fetcher must be callable.")
        if isinstance(ttl_seconds, bool) or not math.isfinite(float(ttl_seconds)) or not (0.0 < float(ttl_seconds) <= 3600.0):
            raise ValueError(f"FAIL_CLOSED: ttl_seconds must be in (0, 3600], got {ttl_seconds!r}.")
        self._fetcher = fetcher
        self._ttl_seconds = float(ttl_seconds)
        self._cached_jwks: Optional[Dict[str, Any]] = None
        self._fetched_at: Optional[datetime] = None

    def get_jwks(self, force_refresh: bool = False, as_of: Optional[datetime] = None) -> Dict[str, Any]:
        now = _normalize_utc_timestamp(as_of or datetime.now(timezone.utc), "as_of").to_pydatetime()
        cache_valid = (
            not force_refresh
            and self._cached_jwks is not None
            and self._fetched_at is not None
            and 0.0 <= (now - self._fetched_at).total_seconds() < self._ttl_seconds
        )
        if cache_valid:
            return self._cached_jwks  # type: ignore[return-value]
        try:
            fresh = self._fetcher()
        except Exception as exc:
            raise PermissionError(f"FAIL_CLOSED: JWKS provider outage: {exc}") from exc
        if not isinstance(fresh, dict) or not isinstance(fresh.get("keys"), list):
            raise PermissionError("FAIL_CLOSED: JWKS provider returned invalid payload.")
        self._cached_jwks = fresh
        self._fetched_at = now
        return fresh

    def __call__(self) -> Dict[str, Any]:
        return self.get_jwks(force_refresh=False)


class OIDCJWTVerifier:
    """
    Genuine asymmetric OIDC/JWT verification boundary using JWKS public keys (RS256 / ES256).
    - Accepts ONLY compact externally issued JWT strings (never caller-constructed objects).
    - Rejects `none`, HMAC/symmetric algorithms, token-type confusion, JWK metadata mismatches
      (`use`, `key_ops`, `alg`, `kty`, `crv`), unknown/missing/ambiguous `kid`, invalid clock skew,
      expired/not-yet-valid/future-issued claims, missing `sub`, and insufficient MFA assurance.
    - Deterministic `as_of` time validation when supplied.
    """

    def __init__(
        self,
        trusted_issuer: str,
        expected_audience: str,
        jwks_provider: Any,
        allowed_algorithms: Tuple[str, ...] = ("RS256", "ES256"),
        required_amr: Optional[Set[str]] = None,
        required_acr: Optional[Set[str]] = None,
        allowed_token_types: Tuple[str, ...] = ("JWT", "AT+JWT"),
        leeway_seconds: int = 30,
    ):
        if not trusted_issuer or not str(trusted_issuer).strip():
            raise ValueError("FAIL_CLOSED: trusted_issuer must be non-empty.")
        if not expected_audience or not str(expected_audience).strip():
            raise ValueError("FAIL_CLOSED: expected_audience must be non-empty.")
        if not callable(jwks_provider) and not isinstance(jwks_provider, CachingJWKSProvider):
            raise ValueError("FAIL_CLOSED: jwks_provider must be callable or CachingJWKSProvider.")
        algs = {str(a).strip().upper() for a in allowed_algorithms}
        if not algs or not algs.issubset(ALLOWED_JWT_ALGORITHMS):
            raise ValueError(
                f"FAIL_CLOSED: Only asymmetric algorithms {sorted(ALLOWED_JWT_ALGORITHMS)} permitted (got {sorted(algs)})."
            )
        if isinstance(leeway_seconds, bool) or not isinstance(leeway_seconds, int) or not (0 <= leeway_seconds <= 120):
            raise ValueError(f"FAIL_CLOSED: leeway_seconds must be an int in [0, 120], got {leeway_seconds!r}.")
        self.trusted_issuer = str(trusted_issuer).strip()
        self.expected_audience = str(expected_audience).strip()
        self._jwks_provider = jwks_provider
        self.allowed_algorithms = tuple(sorted(algs))
        self.required_amr = {str(m).strip().lower() for m in (required_amr or DEFAULT_MFA_AMR)}
        self.required_acr = {str(a).strip() for a in required_acr} if required_acr else None
        self.allowed_token_types = {str(t).strip().upper() for t in allowed_token_types}
        self.leeway_seconds = leeway_seconds

    def _fetch_jwk_for_kid(self, kid: str, as_of: Optional[datetime]) -> Dict[str, Any]:
        def _load(force: bool) -> Dict[str, Any]:
            if isinstance(self._jwks_provider, CachingJWKSProvider):
                return self._jwks_provider.get_jwks(force_refresh=force, as_of=as_of)
            try:
                return self._jwks_provider()
            except Exception as exc:
                raise PermissionError(f"FAIL_CLOSED: JWKS provider unavailable: {exc}") from exc

        jwks = _load(force=False)
        if not isinstance(jwks, dict) or not isinstance(jwks.get("keys"), list):
            raise PermissionError("FAIL_CLOSED: Invalid JWKS payload.")
        matches = [k for k in jwks["keys"] if isinstance(k, dict) and str(k.get("kid") or "").strip() == kid]
        if not matches and isinstance(self._jwks_provider, CachingJWKSProvider):
            # Safe key-rotation retry once on unknown kid
            jwks = _load(force=True)
            matches = [k for k in jwks["keys"] if isinstance(k, dict) and str(k.get("kid") or "").strip() == kid]
        if len(matches) != 1:
            raise PermissionError(f"FAIL_CLOSED: Unknown or ambiguous JWKS key id {kid!r}.")
        return matches[0]

    def verify_jwt(self, compact_jwt: str, as_of: Optional[datetime] = None) -> VerifiedJWTClaims:
        if not isinstance(compact_jwt, str) or compact_jwt.count(".") != 2:
            raise PermissionError("FAIL_CLOSED: Malformed or missing compact JWT string.")

        try:
            import jwt
            from jwt.algorithms import ECAlgorithm, RSAAlgorithm
        except Exception as exc:
            raise PermissionError(f"FAIL_CLOSED: PyJWT/cryptography unavailable: {exc}") from exc

        try:
            header = jwt.get_unverified_header(compact_jwt)
        except Exception as exc:
            raise PermissionError(f"FAIL_CLOSED: Invalid JWT header: {exc}") from exc

        typ = header.get("typ")
        if typ is not None and str(typ).strip().upper() not in self.allowed_token_types:
            raise PermissionError(f"FAIL_CLOSED: Disallowed JWT token type typ={typ!r}.")

        alg = str(header.get("alg") or "").strip().upper()
        if alg not in self.allowed_algorithms:
            raise PermissionError(f"FAIL_CLOSED: Unsupported or disallowed JWT alg={alg!r}.")

        kid = str(header.get("kid") or "").strip()
        if not kid:
            raise PermissionError("FAIL_CLOSED: JWT header missing required 'kid'.")

        jwk = self._fetch_jwk_for_kid(kid, as_of=as_of)
        jwk_use = jwk.get("use")
        if jwk_use is not None and str(jwk_use).strip().lower() != "sig":
            raise PermissionError(f"FAIL_CLOSED: Invalid JWK use={jwk_use!r} (expected 'sig').")
        jwk_ops = jwk.get("key_ops")
        if jwk_ops is not None and (not isinstance(jwk_ops, list) or "verify" not in [str(o).lower() for o in jwk_ops]):
            raise PermissionError(f"FAIL_CLOSED: Invalid JWK key_ops={jwk_ops!r} (must include 'verify').")
        jwk_alg = jwk.get("alg")
        if jwk_alg is not None and str(jwk_alg).strip().upper() != alg:
            raise PermissionError(f"FAIL_CLOSED: JWK alg={jwk_alg!r} does not match JWT header alg={alg!r}.")

        kty = str(jwk.get("kty") or "").strip().upper()
        if alg == "RS256":
            if kty != "RSA":
                raise PermissionError(f"FAIL_CLOSED: JWT alg/kty mismatch (alg=RS256, kty={kty!r}).")
            pub_key = RSAAlgorithm.from_jwk(json.dumps(jwk))
        elif alg == "ES256":
            if kty != "EC" or str(jwk.get("crv") or "") != "P-256":
                raise PermissionError(f"FAIL_CLOSED: JWT alg/kty mismatch (alg=ES256, kty={kty!r}, crv={jwk.get('crv')!r}).")
            pub_key = ECAlgorithm.from_jwk(json.dumps(jwk))
        else:
            raise PermissionError(f"FAIL_CLOSED: Disallowed JWT algorithm {alg!r}.")

        deterministic = as_of is not None
        try:
            claims = jwt.decode(
                compact_jwt,
                pub_key,
                algorithms=[alg],
                issuer=self.trusted_issuer,
                audience=self.expected_audience,
                leeway=self.leeway_seconds,
                options={
                    "require": ["iss", "aud", "sub", "exp", "iat", "nbf"],
                    "verify_signature": True,
                    "verify_exp": not deterministic,
                    "verify_iat": not deterministic,
                    "verify_nbf": not deterministic,
                    "verify_iss": True,
                    "verify_aud": True,
                },
            )
        except Exception as exc:
            raise PermissionError(f"FAIL_CLOSED: JWT verification failed: {exc}") from exc

        sub = str(claims.get("sub") or "").strip()
        if not sub:
            raise PermissionError("FAIL_CLOSED: JWT missing required non-empty 'sub' claim.")

        if deterministic:
            now_ts = _normalize_utc_timestamp(as_of, "as_of").timestamp()
            if float(claims["iat"]) > now_ts + self.leeway_seconds:
                raise PermissionError("FAIL_CLOSED: JWT issued in the future relative to as_of.")
            if float(claims["nbf"]) > now_ts + self.leeway_seconds:
                raise PermissionError("FAIL_CLOSED: JWT not yet valid relative to as_of.")
            if float(claims["exp"]) <= now_ts - self.leeway_seconds:
                raise PermissionError("FAIL_CLOSED: JWT expired relative to as_of.")

        raw_amr = claims.get("amr")
        if not isinstance(raw_amr, list) or not raw_amr:
            raise PermissionError("FAIL_CLOSED: JWT missing required MFA 'amr' claim.")
        amr_norm = tuple(str(x).strip().lower() for x in raw_amr if str(x).strip())
        # Provider-specific MFA assurance: require a strong MFA claim (never single-factor 'pwd'/'sms')
        has_strong_mfa = any(m in self.required_amr for m in amr_norm)
        if not has_strong_mfa or amr_norm in (("pwd",), ("sms",)):
            raise PermissionError(f"FAIL_CLOSED: JWT 'amr'={list(amr_norm)} lacks acceptable MFA assurance.")

        acr = str(claims["acr"]).strip() if claims.get("acr") is not None else None
        if self.required_acr is not None and (acr is None or acr not in self.required_acr):
            raise PermissionError(f"FAIL_CLOSED: JWT 'acr'={acr!r} not in required allowlist.")

        return VerifiedJWTClaims(
            subject=sub,
            issuer=str(claims["iss"]),
            audience=claims["aud"],
            key_id=kid,
            algorithm=alg,
            amr=amr_norm,
            acr=acr,
            issued_at=datetime.fromtimestamp(float(claims["iat"]), tz=timezone.utc),
            expires_at=datetime.fromtimestamp(float(claims["exp"]), tz=timezone.utc),
        )

    def verify(self, compact_jwt: str, as_of: Optional[datetime] = None) -> str:
        return self.verify_jwt(compact_jwt, as_of=as_of).subject


class ApprovalSigningProvider:
    """
    Narrowly scoped interface for an external KMS / HSM / remote signing boundary.
    The research process MUST NOT possess the privileged approval-signing key;
    implementations call an out-of-process KMS or approval service and fail closed
    whenever the service is unavailable or unconfigured.
    """

    algorithm: Optional[str] = None
    key_id: Optional[str] = None

    def sign(self, payload: bytes) -> str:
        raise PermissionError(
            "FAIL_CLOSED: External ApprovalSigningProvider is not configured (KMS/HSM endpoint required)."
        )


class ApprovalSignatureVerifier:
    """
    Matching verification interface for externally signed approval tokens.
    Implementations verify asymmetric signatures using trusted public keys and
    fail closed whenever the verifier is unconfigured, unavailable, or detects
    an invalid signature, algorithm, key ID, or payload.
    """

    def verify(
        self,
        payload: bytes,
        signature: str,
        algorithm: str,
        key_id: Optional[str],
        as_of: Optional[datetime] = None,
    ) -> None:
        raise PermissionError(
            "FAIL_CLOSED: External ApprovalSignatureVerifier is not configured (trusted public keys required)."
        )


class AsymmetricApprovalSignatureVerifier(ApprovalSignatureVerifier):
    """
    Public-key verifier for RS256/ES256-signed ApprovalTokens backed by a trusted
    JWKS provider (callable or CachingJWKSProvider).
    - Rejects unsupported/symmetric algorithms (e.g. 'none', 'HS256', 'HMAC-SHA256').
    - Rejects missing, unknown, or ambiguous key IDs.
    - Validates JWK metadata (`use`, `key_ops`, `alg`, `kty`, `crv`).
    - Verifies base64url-encoded signatures over the canonical approval payload.
    - Fails closed on JWKS provider outages or malformed signatures.
    """

    def __init__(
        self,
        jwks_provider: Any,
        allowed_algorithms: Tuple[str, ...] = ("RS256", "ES256"),
    ):
        if not callable(jwks_provider) and not isinstance(jwks_provider, CachingJWKSProvider):
            raise ValueError("FAIL_CLOSED: jwks_provider must be callable or CachingJWKSProvider.")
        algs = {str(a).strip().upper() for a in allowed_algorithms}
        if not algs or not algs.issubset(ALLOWED_APPROVAL_ALGORITHMS):
            raise ValueError(
                f"FAIL_CLOSED: Only asymmetric algorithms {sorted(ALLOWED_APPROVAL_ALGORITHMS)} permitted (got {sorted(algs)})."
            )
        self._jwks_provider = jwks_provider
        self.allowed_algorithms = tuple(sorted(algs))

    def _fetch_jwk(self, kid: str, as_of: Optional[datetime]) -> Dict[str, Any]:
        def _load(force: bool) -> Dict[str, Any]:
            if isinstance(self._jwks_provider, CachingJWKSProvider):
                return self._jwks_provider.get_jwks(force_refresh=force, as_of=as_of)
            try:
                return self._jwks_provider()
            except Exception as exc:
                raise PermissionError(f"FAIL_CLOSED: Approval JWKS provider unavailable: {exc}") from exc

        jwks = _load(force=False)
        if not isinstance(jwks, dict) or not isinstance(jwks.get("keys"), list):
            raise PermissionError("FAIL_CLOSED: Invalid approval JWKS payload.")
        matches = [k for k in jwks["keys"] if isinstance(k, dict) and str(k.get("kid") or "").strip() == kid]
        if not matches and isinstance(self._jwks_provider, CachingJWKSProvider):
            jwks = _load(force=True)
            matches = [k for k in jwks["keys"] if isinstance(k, dict) and str(k.get("kid") or "").strip() == kid]
        if len(matches) != 1:
            raise PermissionError(f"FAIL_CLOSED: Unknown or ambiguous approval key id {kid!r}.")
        return matches[0]

    def verify(
        self,
        payload: bytes,
        signature: str,
        algorithm: str,
        key_id: Optional[str],
        as_of: Optional[datetime] = None,
    ) -> None:
        import base64

        alg = str(algorithm or "").strip().upper()
        if alg not in self.allowed_algorithms:
            raise PermissionError(
                f"FAIL_CLOSED: Unsupported or disallowed approval signature alg={alg!r}."
            )
        kid = str(key_id or "").strip()
        if not kid:
            raise PermissionError("FAIL_CLOSED: ApprovalToken missing required 'key_id'.")
        if not isinstance(signature, str) or not signature:
            raise PermissionError("FAIL_CLOSED: ApprovalToken signature is missing or malformed.")
        if signature != signature.strip() or any(ch.isspace() for ch in signature):
            raise PermissionError("FAIL_CLOSED: Malformed base64url approval signature: whitespace is prohibited.")
        if "=" in signature:
            raise PermissionError("FAIL_CLOSED: Malformed base64url approval signature: padding '=' is prohibited.")
        if not all(ch.isascii() and (ch.isalnum() or ch in "-_") for ch in signature):
            raise PermissionError("FAIL_CLOSED: Malformed base64url approval signature: invalid alphabet character.")

        try:
            if len(signature) % 4 == 1:
                raise ValueError("invalid unpadded base64url length")
            padded = signature + ("=" * ((4 - len(signature) % 4) % 4))
            sig_bytes = base64.urlsafe_b64decode(padded.encode("ascii"))
            # Strict canonical unpadded JOSE base64url round-trip (catches non-zero unused pad bits).
            if base64.urlsafe_b64encode(sig_bytes).rstrip(b"=").decode("ascii") != signature:
                raise ValueError("non-canonical base64url encoding")
        except Exception as exc:
            raise PermissionError(f"FAIL_CLOSED: Malformed base64url approval signature: {exc}") from exc
        if not sig_bytes:
            raise PermissionError("FAIL_CLOSED: Empty decoded approval signature.")

        jwk = self._fetch_jwk(kid, as_of=as_of)
        jwk_use = jwk.get("use")
        if jwk_use is not None and str(jwk_use).strip().lower() != "sig":
            raise PermissionError(f"FAIL_CLOSED: Invalid approval JWK use={jwk_use!r} (expected 'sig').")
        jwk_ops = jwk.get("key_ops")
        if jwk_ops is not None and (not isinstance(jwk_ops, list) or "verify" not in [str(o).lower() for o in jwk_ops]):
            raise PermissionError(f"FAIL_CLOSED: Invalid approval JWK key_ops={jwk_ops!r} (must include 'verify').")
        jwk_alg = jwk.get("alg")
        if jwk_alg is not None and str(jwk_alg).strip().upper() != alg:
            raise PermissionError(f"FAIL_CLOSED: Approval JWK alg={jwk_alg!r} does not match token alg={alg!r}.")

        try:
            from cryptography.hazmat.primitives import hashes
            from cryptography.hazmat.primitives.asymmetric import ec, padding
            from cryptography.hazmat.primitives.asymmetric.utils import encode_dss_signature
            from jwt.algorithms import ECAlgorithm, RSAAlgorithm
        except Exception as exc:
            raise PermissionError(f"FAIL_CLOSED: cryptography/PyJWT unavailable: {exc}") from exc

        kty = str(jwk.get("kty") or "").strip().upper()
        try:
            if alg == "RS256":
                if kty != "RSA":
                    raise PermissionError(f"FAIL_CLOSED: Approval alg/kty mismatch (alg=RS256, kty={kty!r}).")
                pub_key = RSAAlgorithm.from_jwk(json.dumps(jwk))
                pub_key.verify(sig_bytes, payload, padding.PKCS1v15(), hashes.SHA256())
            elif alg == "ES256":
                if kty != "EC" or str(jwk.get("crv") or "") != "P-256":
                    raise PermissionError(
                        f"FAIL_CLOSED: Approval alg/kty mismatch (alg=ES256, kty={kty!r}, crv={jwk.get('crv')!r})."
                    )
                # Standard JOSE ES256 (RFC 7515): fixed-width 64-byte raw R || S (never DER).
                if len(sig_bytes) != 64:
                    raise PermissionError(
                        f"FAIL_CLOSED: Invalid JOSE ES256 signature length {len(sig_bytes)} (expected 64-byte raw R||S)."
                    )
                r = int.from_bytes(sig_bytes[:32], "big")
                s = int.from_bytes(sig_bytes[32:], "big")
                p256_order = 0xFFFFFFFF00000000FFFFFFFFFFFFFFFFBCE6FAADA7179E84F3B9CAC2FC632551
                if not (1 <= r < p256_order and 1 <= s < p256_order):
                    raise PermissionError("FAIL_CLOSED: Invalid JOSE ES256 R/S scalar value (out of range [1, n-1]).")
                der_sig = encode_dss_signature(r, s)
                pub_key = ECAlgorithm.from_jwk(json.dumps(jwk))
                pub_key.verify(der_sig, payload, ec.ECDSA(hashes.SHA256()))
            else:
                raise PermissionError(f"FAIL_CLOSED: Disallowed approval algorithm {alg!r}.")
        except PermissionError:
            raise
        except Exception as exc:
            raise PermissionError(f"FAIL_CLOSED: Invalid approval signature: {exc}") from exc


class ExternalApprovalServiceClient:
    """
    Fail-closed client contract for an out-of-process approval service.
    Does NOT simulate an independent service in-process and NEVER trusts a
    returned ApprovalToken merely for having the right Python type: signature
    and claims are verified via `authorization_policy` before returning.
    """

    def __init__(
        self,
        endpoint_url: Optional[str] = None,
        transport: Any = None,
        authorization_policy: Optional[SignalAuthorizationPolicy] = None,
    ):
        self.endpoint_url = str(endpoint_url).strip() if endpoint_url else None
        self._transport = transport
        self._authorization_policy = authorization_policy

    def request_approval(
        self,
        approver_jwt: str,
        requester_id: str,
        signal_id: str,
        version: str,
        target_stage: str,
        ttl_seconds: int = 900,
        as_of: Optional[datetime] = None,
    ) -> ApprovalToken:
        if not self.endpoint_url or self._transport is None:
            raise PermissionError(
                "FAIL_CLOSED: External approval service unavailable or not configured."
            )
        if self._authorization_policy is None:
            raise PermissionError(
                "FAIL_CLOSED: ExternalApprovalServiceClient requires authorization_policy to verify returned tokens."
            )
        try:
            token = self._transport(
                endpoint_url=self.endpoint_url,
                approver_jwt=approver_jwt,
                requester_id=requester_id,
                signal_id=signal_id,
                version=version,
                target_stage=target_stage,
                ttl_seconds=ttl_seconds,
                as_of=as_of,
            )
        except Exception as exc:
            raise PermissionError(f"FAIL_CLOSED: External approval service error: {exc}") from exc
        if not isinstance(token, ApprovalToken):
            raise PermissionError("FAIL_CLOSED: External approval service returned invalid token payload.")
        self._authorization_policy.verify_token(
            token=token,
            signal_id=signal_id,
            version=version,
            target_stage=target_stage,
            requested_by=requester_id,
            as_of=as_of,
        )
        return token


class SignalApprovalIssuer:
    """
    Approval issuance boundary that mints signed, single-use, scoped ApprovalTokens.
    Requires a verified OIDC/JWT identity and either an external ApprovalSigningProvider
    (preferred KMS boundary so this process never holds the signing key) or an explicit
    in-memory key reserved strictly for isolated unit tests.
    """

    def __init__(
        self,
        issuer_id: str,
        secret_key: Optional[bytes] = None,
        identity_verifier: Optional[OIDCJWTVerifier] = None,
        signing_provider: Optional[ApprovalSigningProvider] = None,
    ):
        if not issuer_id or not str(issuer_id).strip():
            raise ValueError("FAIL_CLOSED: issuer_id must be non-empty.")
        if signing_provider is None:
            if secret_key is None or not isinstance(secret_key, (bytes, bytearray)) or len(secret_key) < 32:
                raise ValueError(
                    "FAIL_CLOSED: Provide an external signing_provider (preferred) or a test-only secret_key >= 32 bytes."
                )
            self._secret_key: Optional[bytes] = bytes(secret_key)
        else:
            if secret_key is not None:
                raise ValueError("FAIL_CLOSED: Do not pass both secret_key and external signing_provider.")
            self._secret_key = None
        self.issuer_id = str(issuer_id).strip()
        self._signing_provider = signing_provider
        self._identity_verifier = identity_verifier

    def issue(
        self,
        approver_identity: str,
        requester_id: str,
        signal_id: str,
        version: str,
        target_stage: str,
        ttl_seconds: int = 900,
        as_of: Optional[datetime] = None,
        signal_fingerprint: Optional[str] = None,
        experiment_id: Optional[str] = None,
        evidence_hash: Optional[str] = None,
    ) -> ApprovalToken:
        if self._identity_verifier is None:
            raise PermissionError("FAIL_CLOSED: No trusted OIDCJWTVerifier configured on SignalApprovalIssuer.")
        verified_approver = self._identity_verifier.verify(approver_identity, as_of=as_of)
        if int(ttl_seconds) <= 0 or int(ttl_seconds) > 86400:
            raise ValueError("FAIL_CLOSED: ttl_seconds must be in (0, 86400].")
        now = _normalize_utc_timestamp(as_of or datetime.now(timezone.utc), "as_of").to_pydatetime()
        exp = now + timedelta(seconds=int(ttl_seconds))
        tid = f"sigapr-{secrets.token_hex(12)}"
        scope = f"{signal_id}@{version}:{target_stage}"
        issued_iso = now.isoformat()
        expires_iso = exp.isoformat()
        sig_fp = str(signal_fingerprint).strip() if signal_fingerprint is not None else None
        exp_id = str(experiment_id).strip() if experiment_id is not None else None
        ev_hash = str(evidence_hash).strip() if evidence_hash is not None else None
        if self._signing_provider is not None:
            alg = str(getattr(self._signing_provider, "algorithm", "") or "").strip().upper()
            kid = str(getattr(self._signing_provider, "key_id", "") or "").strip()
            if alg not in ALLOWED_APPROVAL_ALGORITHMS:
                raise PermissionError(
                    f"FAIL_CLOSED: External signing_provider algorithm {alg!r} is unsupported (expected {sorted(ALLOWED_APPROVAL_ALGORITHMS)})."
                )
            if not kid:
                raise PermissionError("FAIL_CLOSED: External signing_provider missing required 'key_id'.")
            payload = _token_signing_payload(
                tid, self.issuer_id, verified_approver, requester_id, scope, issued_iso, expires_iso,
                algorithm=alg, key_id=kid,
                signal_fingerprint=sig_fp, experiment_id=exp_id, evidence_hash=ev_hash,
            )
            try:
                sig = self._signing_provider.sign(payload)
            except PermissionError:
                raise
            except Exception as exc:
                raise PermissionError(f"FAIL_CLOSED: Signing provider unavailable: {exc}") from exc
            if not isinstance(sig, str) or not sig:
                raise PermissionError("FAIL_CLOSED: Signing provider returned empty signature.")
            if sig != sig.strip() or any(ch.isspace() for ch in sig):
                raise PermissionError("FAIL_CLOSED: Signing provider returned non-canonical signature with whitespace.")
            return ApprovalToken(
                token_id=tid,
                issuer=self.issuer_id,
                approver_id=verified_approver,
                requester_id=str(requester_id).strip(),
                scope=scope,
                issued_at=issued_iso,
                expires_at=expires_iso,
                signature=sig,
                algorithm=alg,
                key_id=kid,
                signal_fingerprint=sig_fp,
                experiment_id=exp_id,
                evidence_hash=ev_hash,
            )
        assert self._secret_key is not None
        payload = _token_signing_payload(
            tid, self.issuer_id, verified_approver, requester_id, scope, issued_iso, expires_iso,
            algorithm="HMAC-SHA256", key_id=None,
            signal_fingerprint=sig_fp, experiment_id=exp_id, evidence_hash=ev_hash,
        )
        sig = hmac.new(self._secret_key, payload, hashlib.sha256).hexdigest()
        return ApprovalToken(
            token_id=tid,
            issuer=self.issuer_id,
            approver_id=verified_approver,
            requester_id=str(requester_id).strip(),
            scope=scope,
            issued_at=issued_iso,
            expires_at=expires_iso,
            signature=sig,
            algorithm="HMAC-SHA256",
            key_id=None,
            signal_fingerprint=sig_fp,
            experiment_id=exp_id,
            evidence_hash=ev_hash,
        )


class SignalAuthorizationPolicy:
    """
    Cryptographic verification boundary configured on SignalRegistry.
    - Preferred: supply `signature_verifier` (asymmetric public-key verifier).
      When configured, local HMAC fallback is strictly prohibited.
    - Test-only: supply `secret_key` (>= 32 bytes) without `signature_verifier`
      for isolated HMAC-SHA256 unit tests only.
    Rejects unsigned, forged, tampered, wrong-issuer, wrong-scope, self-approved,
    or expired tokens.
    """

    def __init__(
        self,
        trusted_issuer: str,
        approvers: Dict[str, Set[str]],
        secret_key: Optional[bytes] = None,
        signature_verifier: Optional[ApprovalSignatureVerifier] = None,
    ):
        if not trusted_issuer or not str(trusted_issuer).strip():
            raise ValueError("FAIL_CLOSED: trusted_issuer must be non-empty.")
        if signature_verifier is not None:
            if secret_key is not None:
                raise ValueError("FAIL_CLOSED: Do not pass both secret_key and external signature_verifier.")
            if not isinstance(signature_verifier, ApprovalSignatureVerifier):
                raise ValueError("FAIL_CLOSED: signature_verifier must implement ApprovalSignatureVerifier.")
            self._signature_verifier: Optional[ApprovalSignatureVerifier] = signature_verifier
            self._secret_key: Optional[bytes] = None
        else:
            if secret_key is None or not isinstance(secret_key, (bytes, bytearray)) or len(secret_key) < 32:
                raise ValueError(
                    "FAIL_CLOSED: Provide an external signature_verifier (preferred) or a test-only secret_key >= 32 bytes."
                )
            self._signature_verifier = None
            self._secret_key = bytes(secret_key)
        self.trusted_issuer = str(trusted_issuer).strip()
        self._approvers: Dict[str, Set[str]] = {
            str(k).strip(): {str(s).strip() for s in v}
            for k, v in (approvers or {}).items()
            if str(k).strip()
        }

    def verify_token(
        self,
        token: Optional[ApprovalToken],
        signal_id: str,
        version: str,
        target_stage: str,
        requested_by: str,
        as_of: Optional[datetime] = None,
        expected_signal_fingerprint: Optional[str] = None,
        expected_experiment_id: Optional[str] = None,
        expected_evidence_hash: Optional[str] = None,
        require_evidence_binding: bool = False,
    ) -> None:
        if not isinstance(token, ApprovalToken):
            raise PermissionError(f"FAIL_CLOSED: Valid signed ApprovalToken required for {target_stage!r}.")
        if str(token.issuer).strip() != self.trusted_issuer:
            raise PermissionError(f"FAIL_CLOSED: Untrusted token issuer {token.issuer!r}.")
        if not token.signature or not isinstance(token.signature, str):
            raise PermissionError("FAIL_CLOSED: Missing cryptographic token signature.")

        payload = _token_signing_payload(
            token.token_id,
            token.issuer,
            token.approver_id,
            token.requester_id,
            token.scope,
            token.issued_at,
            token.expires_at,
            algorithm=token.algorithm,
            key_id=token.key_id,
            signal_fingerprint=token.signal_fingerprint,
            experiment_id=token.experiment_id,
            evidence_hash=token.evidence_hash,
        )
        if self._signature_verifier is not None:
            # Never fall back to local HMAC when external asymmetric verification is configured.
            self._signature_verifier.verify(
                payload=payload,
                signature=token.signature,
                algorithm=token.algorithm,
                key_id=token.key_id,
                as_of=as_of,
            )
        else:
            if str(token.algorithm or "").strip().upper() != "HMAC-SHA256":
                raise PermissionError(
                    f"FAIL_CLOSED: Isolated test HMAC verifier rejects algorithm {token.algorithm!r}."
                )
            assert self._secret_key is not None
            expected_sig = hmac.new(self._secret_key, payload, hashlib.sha256).hexdigest()
            if not hmac.compare_digest(expected_sig, token.signature):
                raise PermissionError("FAIL_CLOSED: Invalid or forged token signature.")

        approver = str(token.approver_id or "").strip()
        requester = str(requested_by or "").strip()
        if not token.token_id.strip():
            raise PermissionError("FAIL_CLOSED: ApprovalToken.token_id cannot be empty.")
        if approver not in self._approvers:
            raise PermissionError(f"FAIL_CLOSED: Unknown or untrusted approver {approver!r}.")
        if str(token.requester_id).strip() != requester:
            raise PermissionError("FAIL_CLOSED: Token requester_id does not match requested_by.")
        if approver == requester:
            raise PermissionError("FAIL_CLOSED: Self-approval is prohibited.")
        if target_stage not in self._approvers[approver]:
            raise PermissionError(f"FAIL_CLOSED: Approver {approver!r} lacks permission for {target_stage!r}.")

        expected_scope = f"{signal_id}@{version}:{target_stage}"
        if str(token.scope).strip() != expected_scope:
            raise PermissionError(f"FAIL_CLOSED: Invalid approval scope {token.scope!r} (expected {expected_scope!r}).")

        if require_evidence_binding:
            if not token.signal_fingerprint or not expected_signal_fingerprint:
                raise PermissionError("FAIL_CLOSED: ApprovalToken missing required signal_fingerprint binding.")
            if not token.experiment_id or not expected_experiment_id:
                raise PermissionError("FAIL_CLOSED: ApprovalToken missing required experiment_id binding.")
            if not token.evidence_hash or not expected_evidence_hash:
                raise PermissionError("FAIL_CLOSED: ApprovalToken missing required evidence_hash binding.")

        if token.signal_fingerprint is not None and expected_signal_fingerprint is not None:
            if str(token.signal_fingerprint).strip() != str(expected_signal_fingerprint).strip():
                raise PermissionError(
                    "FAIL_CLOSED: ApprovalToken signal_fingerprint does not match persisted signal fingerprint."
                )
        elif token.signal_fingerprint is not None and expected_signal_fingerprint is None:
            raise PermissionError("FAIL_CLOSED: ApprovalToken binds signal_fingerprint, but none was provided.")

        if token.experiment_id is not None and expected_experiment_id is not None:
            if str(token.experiment_id).strip() != str(expected_experiment_id).strip():
                raise PermissionError(
                    "FAIL_CLOSED: ApprovalToken experiment_id does not match requested experiment_id."
                )
        elif token.experiment_id is not None and expected_experiment_id is None:
            raise PermissionError("FAIL_CLOSED: ApprovalToken binds experiment_id, but none was provided.")

        if token.evidence_hash is not None and expected_evidence_hash is not None:
            if str(token.evidence_hash).strip() != str(expected_evidence_hash).strip():
                raise PermissionError(
                    "FAIL_CLOSED: ApprovalToken evidence_hash does not match canonical validation evidence digest."
                )
        elif token.evidence_hash is not None and expected_evidence_hash is None:
            raise PermissionError("FAIL_CLOSED: ApprovalToken binds evidence_hash, but no validation evidence was provided.")

        now = _normalize_utc_timestamp(as_of or datetime.now(timezone.utc), "as_of").to_pydatetime()
        issued = _normalize_utc_timestamp(token.issued_at, "issued_at").to_pydatetime()
        expires = _normalize_utc_timestamp(token.expires_at, "expires_at").to_pydatetime()
        if (issued - now).total_seconds() > 60.0:
            raise PermissionError("FAIL_CLOSED: ApprovalToken issued_at is in the future.")
        if expires <= now:
            raise PermissionError("FAIL_CLOSED: ApprovalToken has expired.")
        if expires <= issued:
            raise PermissionError("FAIL_CLOSED: ApprovalToken expires_at must be after issued_at.")


def _canonicalize_nested(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(k): _canonicalize_nested(v) for k, v in sorted(value.items(), key=lambda kv: str(kv[0]))}
    if isinstance(value, (list, tuple)):
        return [_canonicalize_nested(v) for v in value]
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"FAIL_CLOSED: Non-finite float {value!r} in signal definition.")
        return value
    return value


def compute_signal_fingerprint(record: SignalRecord) -> str:
    """Canonical deterministic SHA-256 over all 13 immutable, meaning-affecting fields."""
    payload = {
        "signal_id": str(record.signal_id).strip(),
        "version": str(record.version).strip(),
        "name": str(record.name).strip(),
        "hypothesis": str(record.hypothesis).strip(),
        "formula": str(record.formula).strip(),
        "params": _canonicalize_nested(record.params or {}),
        "asset_class": str(record.asset_class).strip(),
        "asset_universe": sorted(str(s).strip() for s in (record.asset_universe or ())),
        "timeframe": str(record.timeframe).strip(),
        "observation_frequency": str(record.observation_frequency).strip().lower(),
        "horizon_bars": int(record.horizon_bars),
        "required_data": sorted(str(d).strip() for d in (record.required_data or ())),
        "data_vintage_hash": str(record.data_vintage_hash).strip(),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class SignalRegistry:
    """Durable SQLite-backed versioned signal registry with transactional schema migrations."""

    def __init__(
        self,
        db_path: str,
        authorization_policy: Optional[SignalAuthorizationPolicy] = None,
        identity_verifier: Optional[OIDCJWTVerifier] = None,
    ):
        self.db_path = os.path.abspath(db_path)
        self._auth_policy = authorization_policy
        self._identity_verifier = identity_verifier
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self._init_and_migrate_db()

    @contextmanager
    def _conn_ctx(self):
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=DELETE;")
        conn.execute("PRAGMA synchronous=FULL;")
        try:
            yield conn
        finally:
            conn.close()

    def _init_and_migrate_db(self) -> None:
        """Creates v2 schema on fresh DB or transactionally migrates legacy v1 DB in place."""
        with self._conn_ctx() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS signals (
                        signal_id TEXT NOT NULL,
                        version TEXT NOT NULL,
                        name TEXT NOT NULL,
                        hypothesis TEXT NOT NULL,
                        formula TEXT NOT NULL,
                        params_json TEXT NOT NULL,
                        asset_class TEXT NOT NULL,
                        asset_universe_json TEXT NOT NULL DEFAULT '[]',
                        timeframe TEXT NOT NULL DEFAULT 'LEGACY_UNSPECIFIED',
                        observation_frequency TEXT NOT NULL DEFAULT 'LEGACY_UNSPECIFIED',
                        horizon_bars INTEGER NOT NULL,
                        required_data_json TEXT NOT NULL DEFAULT '[]',
                        data_vintage_hash TEXT NOT NULL,
                        fingerprint TEXT NOT NULL,
                        stage TEXT NOT NULL,
                        notes TEXT NOT NULL DEFAULT '',
                        metadata_json TEXT NOT NULL DEFAULT '{}',
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL,
                        PRIMARY KEY (signal_id, version)
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS signal_lifecycle_events (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        signal_id TEXT NOT NULL,
                        version TEXT NOT NULL,
                        from_stage TEXT,
                        to_stage TEXT NOT NULL,
                        actor TEXT NOT NULL,
                        approver_id TEXT,
                        token_id TEXT,
                        reason TEXT NOT NULL,
                        metrics_json TEXT,
                        timestamp TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS used_approval_tokens (
                        token_id TEXT PRIMARY KEY,
                        approver_id TEXT NOT NULL,
                        scope TEXT NOT NULL,
                        used_at TEXT NOT NULL,
                        requester_id TEXT,
                        signal_fingerprint TEXT,
                        experiment_id TEXT,
                        evidence_hash TEXT,
                        issuer TEXT,
                        issued_at TEXT,
                        expires_at TEXT,
                        algorithm TEXT,
                        key_id TEXT,
                        signature TEXT
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS signal_evaluations (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        signal_id TEXT NOT NULL,
                        version TEXT NOT NULL,
                        eval_end TEXT NOT NULL,
                        holdout_start TEXT NOT NULL,
                        metrics_json TEXT NOT NULL,
                        recorded_at TEXT NOT NULL
                    );
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS schema_meta (
                        id INTEGER PRIMARY KEY CHECK (id = 1),
                        version INTEGER NOT NULL,
                        migrated_at TEXT NOT NULL
                    );
                    """
                )

                # Fail closed on unsupported future schema versions
                existing_ver_row = conn.execute("SELECT version FROM schema_meta WHERE id = 1").fetchone()
                if existing_ver_row is not None and int(existing_ver_row["version"]) > CURRENT_SCHEMA_VERSION:
                    raise RuntimeError(
                        f"FAIL_CLOSED: Unsupported future SignalRegistry schema version "
                        f"{existing_ver_row['version']} (max supported={CURRENT_SCHEMA_VERSION})."
                    )

                # Idempotent column migrations for legacy v1 (fa47047) tables
                sig_cols = {r["name"] for r in conn.execute("PRAGMA table_info(signals);").fetchall()}
                for col_name, col_ddl in [
                    ("asset_universe_json", "TEXT NOT NULL DEFAULT '[]'"),
                    ("timeframe", "TEXT NOT NULL DEFAULT 'LEGACY_UNSPECIFIED'"),
                    ("observation_frequency", "TEXT NOT NULL DEFAULT 'LEGACY_UNSPECIFIED'"),
                    ("required_data_json", "TEXT NOT NULL DEFAULT '[]'"),
                ]:
                    if col_name not in sig_cols:
                        conn.execute(f"ALTER TABLE signals ADD COLUMN {col_name} {col_ddl};")

                ev_cols = {r["name"] for r in conn.execute("PRAGMA table_info(signal_lifecycle_events);").fetchall()}
                for col_name, col_ddl in [
                    ("approver_id", "TEXT"),
                    ("token_id", "TEXT"),
                ]:
                    if col_name not in ev_cols:
                        conn.execute(f"ALTER TABLE signal_lifecycle_events ADD COLUMN {col_name} {col_ddl};")

                # Idempotent v2 -> v3 -> v4 migration: persist full signed approval envelope on consumed tokens
                tok_cols = {r["name"] for r in conn.execute("PRAGMA table_info(used_approval_tokens);").fetchall()}
                for col_name, col_ddl in [
                    ("requester_id", "TEXT"),
                    ("signal_fingerprint", "TEXT"),
                    ("experiment_id", "TEXT"),
                    ("evidence_hash", "TEXT"),
                    ("issuer", "TEXT"),
                    ("issued_at", "TEXT"),
                    ("expires_at", "TEXT"),
                    ("algorithm", "TEXT"),
                    ("key_id", "TEXT"),
                    ("signature", "TEXT"),
                ]:
                    if col_name not in tok_cols:
                        conn.execute(f"ALTER TABLE used_approval_tokens ADD COLUMN {col_name} {col_ddl};")

                conn.execute(
                    """
                    INSERT INTO schema_meta (id, version, migrated_at) VALUES (1, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET version = excluded.version, migrated_at = excluded.migrated_at;
                    """,
                    (CURRENT_SCHEMA_VERSION, datetime.now(timezone.utc).isoformat()),
                )
                conn.execute("COMMIT;")
            except Exception:
                conn.execute("ROLLBACK;")
                raise

    def get_schema_version(self) -> int:
        with self._conn_ctx() as conn:
            row = conn.execute("SELECT version FROM schema_meta WHERE id = 1").fetchone()
            return int(row["version"]) if row else 0

    def register(self, record: SignalRecord, actor: str = "researcher") -> str:
        if not record.signal_id.strip() or not record.version.strip() or not record.name.strip():
            raise ValueError("FAIL_CLOSED: signal_id, version, and name must be non-empty.")
        if not record.hypothesis.strip() or not record.formula.strip():
            raise ValueError("FAIL_CLOSED: hypothesis and formula must be non-empty.")
        if int(record.horizon_bars) < 1:
            raise ValueError("FAIL_CLOSED: horizon_bars must be >= 1.")
        # Validate frequency string (for intraday, registration only checks supported name)
        freq_key = str(record.observation_frequency or "").strip().lower()
        if freq_key not in SUPPORTED_FREQUENCIES:
            raise ValueError(f"FAIL_CLOSED: Unsupported or ambiguous observation_frequency={record.observation_frequency!r}.")
        if not record.timeframe.strip() or not record.asset_class.strip():
            raise ValueError("FAIL_CLOSED: timeframe and asset_class must be non-empty.")
        if not record.data_vintage_hash.strip():
            raise ValueError("FAIL_CLOSED: data_vintage_hash must be non-empty.")
        if record.stage not in SIGNAL_LIFECYCLE_STAGES:
            raise ValueError(f"FAIL_CLOSED: Invalid stage {record.stage!r}.")
        if record.stage in APPROVAL_REQUIRED_STAGES:
            raise ValueError(f"FAIL_CLOSED: Cannot register directly into privileged stage {record.stage!r}.")

        fp = compute_signal_fingerprint(record)
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._conn_ctx() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            existing = conn.execute(
                "SELECT fingerprint FROM signals WHERE signal_id = ? AND version = ?",
                (record.signal_id, record.version),
            ).fetchone()
            if existing is not None:
                conn.execute("ROLLBACK;")
                if existing["fingerprint"] != fp:
                    raise ValueError(
                        f"FAIL_CLOSED: Signal {record.signal_id}@{record.version} already registered "
                        "with a different immutable fingerprint."
                    )
                return fp

            conn.execute(
                """
                INSERT INTO signals (
                    signal_id, version, name, hypothesis, formula, params_json,
                    asset_class, asset_universe_json, timeframe, observation_frequency,
                    horizon_bars, required_data_json, data_vintage_hash, fingerprint,
                    stage, notes, metadata_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    record.signal_id,
                    record.version,
                    record.name,
                    record.hypothesis,
                    record.formula,
                    json.dumps(_canonicalize_nested(record.params or {}), sort_keys=True),
                    record.asset_class,
                    json.dumps(sorted(record.asset_universe)),
                    record.timeframe,
                    freq_key,
                    int(record.horizon_bars),
                    json.dumps(sorted(record.required_data)),
                    record.data_vintage_hash,
                    fp,
                    record.stage,
                    record.notes,
                    json.dumps(record.metadata, sort_keys=True),
                    now_iso,
                    now_iso,
                ),
            )
            conn.execute(
                """
                INSERT INTO signal_lifecycle_events (
                    signal_id, version, from_stage, to_stage, actor, approver_id, token_id, reason, metrics_json, timestamp
                ) VALUES (?, ?, NULL, ?, ?, NULL, NULL, ?, NULL, ?);
                """,
                (record.signal_id, record.version, record.stage, actor, "INITIAL_REGISTRATION", now_iso),
            )
            conn.execute("COMMIT;")
        return fp

    def get(self, signal_id: str, version: str) -> Optional[Dict[str, Any]]:
        with self._conn_ctx() as conn:
            row = conn.execute(
                "SELECT * FROM signals WHERE signal_id = ? AND version = ?",
                (signal_id, version),
            ).fetchone()
        if row is None:
            return None
        d = dict(row)
        d["params"] = json.loads(d.pop("params_json"))
        d["asset_universe"] = json.loads(d.pop("asset_universe_json"))
        d["required_data"] = json.loads(d.pop("required_data_json"))
        d["metadata"] = json.loads(d.pop("metadata_json"))
        return d

    def get_consumed_token(self, token_id: str) -> Optional[Dict[str, Any]]:
        """Read-only lookup of a consumed single-use approval token and its signed envelope."""
        with self._conn_ctx() as conn:
            row = conn.execute(
                """
                SELECT token_id, issuer, approver_id, requester_id, scope,
                       issued_at, expires_at, algorithm, key_id, signature,
                       signal_fingerprint, experiment_id, evidence_hash, used_at
                FROM used_approval_tokens
                WHERE token_id = ?
                """,
                (str(token_id),),
            ).fetchone()
        return dict(row) if row is not None else None

    def verify_consumed_token_envelope(
        self,
        token_id: str,
        signal_id: str,
        version: str,
        target_stage: str,
        requester_id: str,
        signal_fingerprint: str,
        experiment_id: str,
        evidence_hash: str,
    ) -> Dict[str, Any]:
        """
        Independently reconstructs the original signed ApprovalToken from persisted
        envelope columns and cryptographically reverifies its signature and claims
        against the configured trusted authorization policy at `as_of=used_at`.
        """
        if self._auth_policy is None:
            raise PermissionError(
                "FAIL_CLOSED: Trusted SignalAuthorizationPolicy required to reverify consumed approval envelope."
            )
        consumed = self.get_consumed_token(token_id)
        if consumed is None:
            raise PermissionError(f"FAIL_CLOSED: Consumed approval token {token_id!r} not found.")

        required_fields = (
            "token_id", "issuer", "approver_id", "requester_id", "scope",
            "issued_at", "expires_at", "algorithm", "signature",
            "signal_fingerprint", "experiment_id", "evidence_hash", "used_at",
        )
        for field_name in required_fields:
            val = consumed.get(field_name)
            if val is None or not str(val).strip():
                raise PermissionError(
                    f"FAIL_CLOSED: Consumed token {token_id!r} missing signed envelope field {field_name!r}."
                )

        try:
            consumed_at = _normalize_utc_timestamp(consumed["used_at"], "used_at").to_pydatetime()
        except Exception as exc:
            raise PermissionError(f"FAIL_CLOSED: Invalid consumed token timestamp used_at: {exc}") from exc

        reconstructed = ApprovalToken(
            token_id=str(consumed["token_id"]),
            issuer=str(consumed["issuer"]),
            approver_id=str(consumed["approver_id"]),
            requester_id=str(consumed["requester_id"]),
            scope=str(consumed["scope"]),
            issued_at=str(consumed["issued_at"]),
            expires_at=str(consumed["expires_at"]),
            signature=str(consumed["signature"]),
            algorithm=str(consumed["algorithm"]),
            key_id=str(consumed["key_id"]) if consumed.get("key_id") is not None else None,
            signal_fingerprint=str(consumed["signal_fingerprint"]),
            experiment_id=str(consumed["experiment_id"]),
            evidence_hash=str(consumed["evidence_hash"]),
        )
        self._auth_policy.verify_token(
            token=reconstructed,
            signal_id=signal_id,
            version=version,
            target_stage=target_stage,
            requested_by=requester_id,
            as_of=consumed_at,
            expected_signal_fingerprint=signal_fingerprint,
            expected_experiment_id=experiment_id,
            expected_evidence_hash=evidence_hash,
            require_evidence_binding=True,
        )
        return consumed

    def get_lifecycle_history(self, signal_id: str, version: str) -> List[Dict[str, Any]]:
        with self._conn_ctx() as conn:
            rows = conn.execute(
                "SELECT * FROM signal_lifecycle_events WHERE signal_id = ? AND version = ? ORDER BY id ASC",
                (signal_id, version),
            ).fetchall()
        return [dict(r) for r in rows]

    def verify_transition_authorization(
        self,
        signal_id: str,
        version: str,
        target_stage: str,
        requester_identity: Optional[str],
        approval_token: Optional[ApprovalToken],
        validation_metrics: Optional[Dict[str, Any]] = None,
        as_of: Optional[datetime] = None,
        experiment_id: Optional[str] = None,
        require_evidence_binding: bool = False,
    ) -> Tuple[str, str]:
        """Verifies identity, signature, scope, and evidence binding without consuming the token."""
        if self._auth_policy is None or self._identity_verifier is None:
            raise PermissionError(
                "FAIL_CLOSED: Trusted SignalAuthorizationPolicy and IdentityVerifier required."
            )
        requester = self._identity_verifier.verify(requester_identity, as_of=as_of)
        persisted_fp: Optional[str] = None
        with self._conn_ctx() as conn:
            fp_row = conn.execute(
                "SELECT fingerprint FROM signals WHERE signal_id = ? AND version = ?",
                (signal_id, version),
            ).fetchone()
            if fp_row is not None:
                persisted_fp = str(fp_row["fingerprint"])
        ev_hash: Optional[str] = (
            compute_evidence_hash(validation_metrics)
            if isinstance(validation_metrics, dict) and validation_metrics
            else None
        )
        self._auth_policy.verify_token(
            token=approval_token,
            signal_id=signal_id,
            version=version,
            target_stage=target_stage,
            requested_by=requester,
            as_of=as_of,
            expected_signal_fingerprint=persisted_fp,
            expected_experiment_id=experiment_id,
            expected_evidence_hash=ev_hash,
            require_evidence_binding=require_evidence_binding,
        )
        return requester, str(persisted_fp or "")

    def transition_stage(
        self,
        signal_id: str,
        version: str,
        target_stage: str,
        requested_by: Optional[str] = None,
        requester_identity: Optional[str] = None,
        approval_token: Optional[ApprovalToken] = None,
        reason: str = "",
        validation_metrics: Optional[Dict[str, Any]] = None,
        as_of: Optional[datetime] = None,
        experiment_id: Optional[str] = None,
        require_evidence_binding: bool = False,
    ) -> Dict[str, Any]:
        if target_stage not in SIGNAL_LIFECYCLE_STAGES:
            raise ValueError(f"FAIL_CLOSED: Invalid target stage {target_stage!r}.")

        approver_id: Optional[str] = None
        token_id: Optional[str] = None
        if target_stage in APPROVAL_REQUIRED_STAGES:
            requester, _ = self.verify_transition_authorization(
                signal_id=signal_id,
                version=version,
                target_stage=target_stage,
                requester_identity=requester_identity,
                approval_token=approval_token,
                validation_metrics=validation_metrics,
                as_of=as_of,
                experiment_id=experiment_id,
                require_evidence_binding=require_evidence_binding,
            )
            approver_id = approval_token.approver_id  # type: ignore[union-attr]
            token_id = approval_token.token_id  # type: ignore[union-attr]
        else:
            requester = str(requested_by or "").strip()
            if not requester:
                raise PermissionError("FAIL_CLOSED: requested_by is required.")

        now_iso = _normalize_utc_timestamp(as_of or datetime.now(timezone.utc), "as_of").isoformat()
        with self._conn_ctx() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            row = conn.execute(
                "SELECT stage FROM signals WHERE signal_id = ? AND version = ?",
                (signal_id, version),
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK;")
                raise KeyError(f"FAIL_CLOSED: Signal {signal_id}@{version} not found.")
            curr_stage = str(row["stage"])
            if target_stage not in ALLOWED_TRANSITIONS.get(curr_stage, set()):
                conn.execute("ROLLBACK;")
                raise ValueError(f"FAIL_CLOSED: Invalid lifecycle transition {curr_stage!r} -> {target_stage!r}.")
            if target_stage in ("validated", "paper", "approved"):
                if not isinstance(validation_metrics, dict) or not validation_metrics:
                    conn.execute("ROLLBACK;")
                    raise ValueError(f"FAIL_CLOSED: Transition to {target_stage!r} requires validation_metrics.")

            if token_id is not None:
                used = conn.execute("SELECT 1 FROM used_approval_tokens WHERE token_id = ?", (token_id,)).fetchone()
                if used is not None:
                    conn.execute("ROLLBACK;")
                    raise PermissionError(f"FAIL_CLOSED: ApprovalToken {token_id!r} was already used (replay rejected).")
                tok_obj = approval_token  # type: ignore[assignment]
                conn.execute(
                    """
                    INSERT INTO used_approval_tokens (
                        token_id, approver_id, scope, used_at,
                        requester_id, signal_fingerprint, experiment_id, evidence_hash,
                        issuer, issued_at, expires_at, algorithm, key_id, signature
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                    """,
                    (
                        token_id,
                        approver_id,
                        f"{signal_id}@{version}:{target_stage}",
                        now_iso,
                        requester,
                        tok_obj.signal_fingerprint,
                        tok_obj.experiment_id,
                        tok_obj.evidence_hash,
                        tok_obj.issuer,
                        tok_obj.issued_at,
                        tok_obj.expires_at,
                        tok_obj.algorithm,
                        tok_obj.key_id,
                        tok_obj.signature,
                    ),
                )

            conn.execute(
                "UPDATE signals SET stage = ?, updated_at = ? WHERE signal_id = ? AND version = ?",
                (target_stage, now_iso, signal_id, version),
            )
            conn.execute(
                """
                INSERT INTO signal_lifecycle_events (
                    signal_id, version, from_stage, to_stage, actor, approver_id, token_id, reason, metrics_json, timestamp
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    signal_id,
                    version,
                    curr_stage,
                    target_stage,
                    requester,
                    approver_id,
                    token_id,
                    reason or f"TRANSITION_{curr_stage}_TO_{target_stage}",
                    json.dumps(validation_metrics, sort_keys=True) if validation_metrics is not None else None,
                    now_iso,
                ),
            )
            conn.execute("COMMIT;")
        return self.get(signal_id, version)  # type: ignore[return-value]

    def record_evaluation(
        self,
        signal_id: str,
        version: str,
        metrics: Dict[str, Any],
        holdout_start: pd.Timestamp,
        eval_end: pd.Timestamp,
    ) -> None:
        h_utc = _normalize_utc_timestamp(holdout_start, "holdout_start")
        e_utc = _normalize_utc_timestamp(eval_end, "eval_end")
        if e_utc >= h_utc:
            raise RuntimeError(
                f"FAIL_CLOSED: Evaluation end {e_utc.isoformat()} touches locked holdout (>= {h_utc.isoformat()})."
            )
        if not isinstance(metrics, dict) or not metrics:
            raise ValueError("FAIL_CLOSED: metrics must be a non-empty dict.")
        now_iso = datetime.now(timezone.utc).isoformat()
        with self._conn_ctx() as conn:
            conn.execute("BEGIN IMMEDIATE;")
            exists = conn.execute(
                "SELECT 1 FROM signals WHERE signal_id = ? AND version = ?",
                (signal_id, version),
            ).fetchone()
            if exists is None:
                conn.execute("ROLLBACK;")
                raise KeyError(f"FAIL_CLOSED: Signal {signal_id}@{version} not found.")
            conn.execute(
                """
                INSERT INTO signal_evaluations (
                    signal_id, version, eval_end, holdout_start, metrics_json, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?);
                """,
                (signal_id, version, e_utc.isoformat(), h_utc.isoformat(), json.dumps(metrics, sort_keys=True), now_iso),
            )
            conn.execute("COMMIT;")


def evaluate_signal_ic(
    signal_values: pd.Series,
    forward_returns: pd.Series,
    label_end_timestamps: Union[pd.DatetimeIndex, pd.Series],
    holdout_start: pd.Timestamp,
    observation_frequency: str,
    horizon_bars: int = 1,
    cost_bps_one_way: float = 15.0,
    market_session_hours: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Strictly pre-holdout signal IC evaluation.
    Statistical caveat: `effective_observations = n / horizon_bars` is a conservative
    analytical approximation for overlapping forward-return horizons, not a full
    Newey-West HAC covariance estimator.
    """
    ann_factor = resolve_annualization_factor(observation_frequency, market_session_hours=market_session_hours)
    if int(horizon_bars) < 1:
        raise ValueError("FAIL_CLOSED: horizon_bars must be >= 1.")
    df = _align_signal_returns_and_labels(signal_values, forward_returns, label_end_timestamps, holdout_start)
    n = len(df)
    if n < 5:
        raise ValueError("FAIL_CLOSED: Insufficient observations (< 5) for signal IC evaluation.")
    if not math.isfinite(float(cost_bps_one_way)) or float(cost_bps_one_way) < 0.0:
        raise ValueError(f"FAIL_CLOSED: Invalid cost_bps_one_way={cost_bps_one_way}.")

    sig = df["signal"].to_numpy()
    ret = df["fwd_ret"].to_numpy()
    if np.std(sig) < 1e-12 or np.std(ret) < 1e-12:
        raise ValueError("FAIL_CLOSED: Constant signal or forward returns cannot produce meaningful IC.")

    pearson_ic = float(np.corrcoef(sig, ret)[0, 1])
    rank_ic = float(spearmanr(sig, ret).statistic)
    n_eff = max(3.0, n / float(horizon_bars))
    denom = math.sqrt(max(1e-12, 1.0 - pearson_ic ** 2))
    ic_tstat = float(pearson_ic * math.sqrt(max(1.0, n_eff - 2.0)) / denom)

    pos = np.sign(sig)
    gross_rets = pos * ret
    turnover = np.abs(np.diff(pos, prepend=0.0))
    net_rets = gross_rets - (turnover * (float(cost_bps_one_way) / 10000.0))
    eff_ann = ann_factor / float(horizon_bars)
    gross_ann = float(np.mean(gross_rets) * eff_ann)
    net_ann = float(np.mean(net_rets) * eff_ann)
    net_std = float(np.std(net_rets, ddof=1)) if n > 1 else 0.0
    net_sharpe = float((np.mean(net_rets) / net_std) * math.sqrt(eff_ann)) if net_std > 1e-9 else 0.0

    return {
        "observations": n,
        "effective_observations": round(n_eff, 2),
        "observation_frequency": observation_frequency.strip().lower(),
        "horizon_bars": int(horizon_bars),
        "annualization_factor": eff_ann,
        "pearson_ic": round(pearson_ic, 6),
        "rank_ic": round(rank_ic, 6),
        "ic_tstat": round(ic_tstat, 4),
        "hit_rate": round(float(np.mean(np.sign(sig) == np.sign(ret))), 6),
        "gross_ann_return": round(gross_ann, 6),
        "net_ann_return": round(net_ann, 6),
        "net_sharpe": round(net_sharpe, 4),
        "avg_turnover": round(float(np.mean(turnover)), 6),
        "eval_start": df.index.min().isoformat(),
        "eval_end": df.index.max().isoformat(),
        "max_label_end": df["label_end"].max().isoformat(),
        "statistical_caveat": "PRELIMINARY_EFFECTIVE_N_APPROXIMATION_NOT_GLOBAL_PROOF",
    }


def compute_signal_correlation_matrix(
    signals: Dict[str, pd.Series],
    holdout_start: pd.Timestamp,
) -> pd.DataFrame:
    if not signals:
        raise ValueError("FAIL_CLOSED: signals dict cannot be empty.")
    cols: Dict[str, pd.Series] = {}
    for name, ser in signals.items():
        idx_utc = _assert_pre_holdout(ser.index, holdout_start, f"signal[{name}]")
        cols[name] = pd.Series(ser.to_numpy(dtype=float), index=idx_utc)
    df = pd.DataFrame(cols).dropna()
    if len(df) < 5:
        raise ValueError("FAIL_CLOSED: Insufficient overlapping rows (< 5) for correlation matrix.")
    return df.corr(method="spearman")


def find_redundant_signal_pairs(corr_matrix: pd.DataFrame, threshold: float = 0.70) -> List[Tuple[str, str, float]]:
    if not (0.0 < float(threshold) <= 1.0):
        raise ValueError(f"FAIL_CLOSED: Invalid correlation threshold {threshold}.")
    pairs: List[Tuple[str, str, float]] = []
    names = list(corr_matrix.columns)
    for i in range(len(names)):
        for j in range(i + 1, len(names)):
            val = float(corr_matrix.iloc[i, j])
            if math.isfinite(val) and abs(val) >= float(threshold):
                pairs.append((names[i], names[j], round(val, 6)))
    return pairs


def compute_incremental_oos_contribution(
    base_returns: pd.Series,
    candidate_returns: pd.Series,
    holdout_start: pd.Timestamp,
    observation_frequency: str,
    blend_weight: float = 0.25,
    candidate_cost_bps: float = 0.0,
    min_observations: int = 60,
    market_session_hours: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Preliminary aligned diagnostic comparing baseline vs augmented returns.
    Does NOT prove independent OOS alpha and never auto-promotes signals.
    """
    ann_factor = resolve_annualization_factor(observation_frequency, market_session_hours=market_session_hours)
    if not (0.0 < float(blend_weight) < 1.0):
        raise ValueError(f"FAIL_CLOSED: blend_weight must be in (0, 1), got {blend_weight}.")
    if not math.isfinite(float(candidate_cost_bps)) or float(candidate_cost_bps) < 0.0:
        raise ValueError(f"FAIL_CLOSED: Invalid candidate_cost_bps={candidate_cost_bps}.")

    b_idx = _assert_pre_holdout(base_returns.index, holdout_start, "base_returns")
    c_idx = _assert_pre_holdout(candidate_returns.index, holdout_start, "candidate_returns")
    df = pd.concat(
        [
            pd.Series(base_returns.to_numpy(dtype=float), index=b_idx, name="base"),
            pd.Series(candidate_returns.to_numpy(dtype=float), index=c_idx, name="cand"),
        ],
        axis=1,
    ).dropna()
    if len(df) < int(min_observations):
        raise ValueError(f"FAIL_CLOSED: Insufficient aligned observations ({len(df)} < {min_observations}).")

    cand_net = df["cand"] - (float(candidate_cost_bps) / 10000.0)
    blended = (1.0 - float(blend_weight)) * df["base"] + float(blend_weight) * cand_net

    def _stats(s: pd.Series) -> Tuple[float, float, float, float]:
        ann_ret = float(s.mean() * ann_factor)
        ann_vol = float(s.std(ddof=1) * math.sqrt(ann_factor))
        sr = (ann_ret / ann_vol) if ann_vol > 1e-9 else 0.0
        eq = (1.0 + s).cumprod()
        peak = eq.cummax()
        return ann_ret, ann_vol, sr, float(((eq - peak) / peak).min())

    b_ret, b_vol, b_sr, b_dd = _stats(df["base"])
    a_ret, a_vol, a_sr, a_dd = _stats(blended)
    return {
        "observations": len(df),
        "observation_frequency": observation_frequency.strip().lower(),
        "eval_start": df.index.min().isoformat(),
        "eval_end": df.index.max().isoformat(),
        "base_ann_return": round(b_ret, 6),
        "base_ann_vol": round(b_vol, 6),
        "base_sharpe": round(b_sr, 4),
        "base_max_dd": round(b_dd, 6),
        "blended_ann_return": round(a_ret, 6),
        "blended_ann_vol": round(a_vol, 6),
        "blended_sharpe": round(a_sr, 4),
        "blended_max_dd": round(a_dd, 6),
        "marginal_sharpe": round(a_sr - b_sr, 4),
        "marginal_max_dd": round(a_dd - b_dd, 6),
        "corr_with_base": round(float(df["base"].corr(cand_net)), 6),
        "statistical_caveat": "PRELIMINARY_DIAGNOSTIC_NOT_INDEPENDENT_OOS_PROOF",
    }


def evaluate_regime_conditioned_ic(
    signal_values: pd.Series,
    forward_returns: pd.Series,
    label_end_timestamps: Union[pd.DatetimeIndex, pd.Series],
    regimes: pd.Series,
    holdout_start: pd.Timestamp,
) -> Dict[str, Dict[str, Any]]:
    df = _align_signal_returns_and_labels(signal_values, forward_returns, label_end_timestamps, holdout_start)
    reg_idx = _assert_pre_holdout(regimes.index, holdout_start, "regimes")
    df["regime"] = pd.Series(regimes.to_numpy(), index=reg_idx).reindex(df.index)
    df = df.dropna(subset=["regime"])
    if df.empty:
        raise ValueError("FAIL_CLOSED: No overlapping regime labels.")
    out: Dict[str, Dict[str, Any]] = {}
    for reg, grp in df.groupby("regime"):
        n = len(grp)
        if n < 5 or grp["signal"].std() < 1e-12 or grp["fwd_ret"].std() < 1e-12:
            out[str(reg)] = {"observations": n, "pearson_ic": None, "rank_ic": None}
            continue
        p_ic = float(np.corrcoef(grp["signal"].to_numpy(), grp["fwd_ret"].to_numpy())[0, 1])
        r_ic = float(spearmanr(grp["signal"].to_numpy(), grp["fwd_ret"].to_numpy()).statistic)
        out[str(reg)] = {"observations": n, "pearson_ic": round(p_ic, 6), "rank_ic": round(r_ic, 6)}
    return out


def detect_signal_decay(
    signal_values: pd.Series,
    forward_returns: pd.Series,
    label_end_timestamps: Union[pd.DatetimeIndex, pd.Series],
    holdout_start: pd.Timestamp,
    horizon_bars: int = 1,
    rolling_window: int = 60,
    ic_floor: float = 0.0,
    min_ratio: float = 0.5,
    significance_alpha: float = 0.05,
    multiple_testing_trials: int = 1,
) -> Dict[str, Any]:
    """
    Fisher-z signal decay diagnostic adjusted for overlapping horizons and caller-provided
    Bonferroni trial count. Caller-supplied trial counts do NOT guarantee global
    multiple-testing control; this diagnostic never auto-retires signals.
    """
    if int(horizon_bars) < 1:
        raise ValueError("FAIL_CLOSED: horizon_bars must be >= 1.")
    if int(rolling_window) < 10:
        raise ValueError("FAIL_CLOSED: rolling_window must be >= 10.")
    if not (0.0 < float(significance_alpha) < 0.5):
        raise ValueError("FAIL_CLOSED: significance_alpha must be in (0, 0.5).")
    trials = max(1, int(multiple_testing_trials))

    df = _align_signal_returns_and_labels(signal_values, forward_returns, label_end_timestamps, holdout_start)
    win = int(rolling_window)
    if len(df) < win * 2:
        return {
            "status": "INSUFFICIENT_EVIDENCE",
            "observations": len(df),
            "required_observations": win * 2,
            "baseline_ic": None,
            "recent_ic": None,
            "z_score": None,
            "p_value": None,
            "statistical_caveat": "CALLER_SUPPLIED_TRIALS_NOT_GLOBAL_CONTROL",
        }

    recent = df.iloc[-win:]
    prior = df.iloc[:-win]

    def _safe_ic(frame: pd.DataFrame) -> float:
        if frame["signal"].std() < 1e-12 or frame["fwd_ret"].std() < 1e-12:
            return 0.0
        return float(np.clip(np.corrcoef(frame["signal"].to_numpy(), frame["fwd_ret"].to_numpy())[0, 1], -0.9999, 0.9999))

    baseline_ic = _safe_ic(prior)
    recent_ic = _safe_ic(recent)
    n_prior_eff = max(4.0, len(prior) / float(horizon_bars))
    n_recent_eff = max(4.0, len(recent) / float(horizon_bars))
    z_diff = math.atanh(recent_ic) - math.atanh(baseline_ic)
    se_diff = math.sqrt((1.0 / max(1.0, n_prior_eff - 3.0)) + (1.0 / max(1.0, n_recent_eff - 3.0)))
    z_score = float(z_diff / se_diff) if se_diff > 1e-12 else 0.0
    p_one_sided = float(NormalDist().cdf(z_score))
    adj_alpha = float(significance_alpha) / float(trials)

    point_drop = (recent_ic <= float(ic_floor)) or (
        baseline_ic > 0.0 and recent_ic < baseline_ic * float(min_ratio)
    )
    if point_drop and p_one_sided < adj_alpha:
        status = "DEGRADED"
    elif point_drop:
        status = "WATCH"
    else:
        status = "HEALTHY"

    return {
        "status": status,
        "observations": len(df),
        "baseline_ic": round(baseline_ic, 6),
        "recent_ic": round(recent_ic, 6),
        "rolling_window": win,
        "prior_observations": len(prior),
        "z_score": round(z_score, 4),
        "p_value": round(p_one_sided, 6),
        "adjusted_alpha": round(adj_alpha, 6),
        "multiple_testing_trials": trials,
        "statistical_caveat": "CALLER_SUPPLIED_TRIALS_NOT_GLOBAL_CONTROL",
    }
