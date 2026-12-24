"""
Stage 2, Step 1 (Hardened): Versioned Signal Registry & Signal Evaluation Harness.

Strictly isolated from production bots (etf_gold_bot, bond_cash_bot, run_manager, cro).
Key invariants:
- Forward-return holdout isolation requires timezone-aware signal AND label-end timestamps,
  rejecting any observation whose signal or label horizon enters or crosses holdout_start.
- Privileged lifecycle transitions require a trusted SignalAuthorizationPolicy configured on
  the registry plus a single-use, scoped, non-expired ApprovalToken (never caller-supplied
  allowlists; self-approval and replays fail closed).
- Immutable SHA-256 fingerprint covers every meaning-affecting signal field.
- Explicit observation_frequency drives annualization; unsupported frequencies fail closed.
- Effective sample size adjusts t-stats / decay SE for overlapping forward-return horizons.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from statistics import NormalDist
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple

import numpy as np
import pandas as pd
from scipy.stats import spearmanr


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

# Explicit annualization factors (bars per trading year, assuming 6.5h equity session for intraday)
FREQUENCY_PERIODS_PER_YEAR: Dict[str, float] = {
    "daily": 252.0,
    "1d": 252.0,
    "weekly": 52.0,
    "1w": 52.0,
    "monthly": 12.0,
    "1m": 12.0,
    "hourly": 252.0 * 6.5,
    "1h": 252.0 * 6.5,
    "15min": 252.0 * 26.0,
    "5min": 252.0 * 78.0,
}


def resolve_annualization_factor(observation_frequency: str) -> float:
    key = str(observation_frequency or "").strip().lower()
    if key not in FREQUENCY_PERIODS_PER_YEAR:
        raise ValueError(
            f"FAIL_CLOSED: Unsupported or ambiguous observation_frequency={observation_frequency!r}. "
            f"Supported: {sorted(FREQUENCY_PERIODS_PER_YEAR.keys())}."
        )
    return float(FREQUENCY_PERIODS_PER_YEAR[key])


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
    label_end_timestamps: pd.DatetimeIndex,
    holdout_start: pd.Timestamp,
) -> pd.DataFrame:
    if not isinstance(signal_values, pd.Series) or not isinstance(forward_returns, pd.Series):
        raise ValueError("FAIL_CLOSED: signal_values and forward_returns must be pandas Series.")
    if label_end_timestamps is None:
        raise ValueError("FAIL_CLOSED: Missing label_end_timestamps (required to prevent forward-return holdout leakage).")
    if not isinstance(label_end_timestamps, pd.DatetimeIndex) or len(label_end_timestamps) != len(signal_values):
        raise ValueError(
            "FAIL_CLOSED: label_end_timestamps must be a DatetimeIndex aligned 1-to-1 with signal_values."
        )

    h_utc = _normalize_utc_timestamp(holdout_start, "holdout_start")
    sig_idx = _assert_pre_holdout(signal_values.index, h_utc, "signal_values")
    ret_idx = _assert_pre_holdout(forward_returns.index, h_utc, "forward_returns")
    if label_end_timestamps.tz is None:
        raise ValueError("FAIL_CLOSED: label_end_timestamps must be timezone-aware.")
    lbl_utc = label_end_timestamps.tz_convert("UTC")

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
    stage: str = "discovered"
    notes: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ApprovalToken:
    token_id: str
    approver_id: str
    scope: str  # Expected: "{signal_id}@{version}:{target_stage}"
    issued_at: datetime
    expires_at: datetime


class SignalAuthorizationPolicy:
    """Trusted authorization boundary configured on SignalRegistry (never caller-supplied per call)."""

    def __init__(self, approvers: Dict[str, Set[str]]):
        """
        approvers: mapping of approver_id -> set of permitted target stages
                   (e.g. {"rain2002": {"validated", "paper", "approved", "retired"}}).
        """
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
    ) -> None:
        if not isinstance(token, ApprovalToken):
            raise PermissionError(f"FAIL_CLOSED: Valid ApprovalToken required for transition to {target_stage!r}.")
        approver = str(token.approver_id or "").strip()
        requester = str(requested_by or "").strip()
        if not token.token_id.strip():
            raise PermissionError("FAIL_CLOSED: ApprovalToken.token_id cannot be empty.")
        if not approver or approver not in self._approvers:
            raise PermissionError(f"FAIL_CLOSED: Unknown or untrusted approver {approver!r}.")
        if approver == requester:
            raise PermissionError("FAIL_CLOSED: Self-approval is prohibited.")
        if target_stage not in self._approvers[approver]:
            raise PermissionError(
                f"FAIL_CLOSED: Approver {approver!r} lacks permission for stage {target_stage!r}."
            )
        expected_scope = f"{signal_id}@{version}:{target_stage}"
        if str(token.scope).strip() != expected_scope:
            raise PermissionError(
                f"FAIL_CLOSED: Invalid approval scope {token.scope!r} (expected {expected_scope!r})."
            )
        now = _normalize_utc_timestamp(as_of or datetime.now(timezone.utc), "as_of").to_pydatetime()
        issued = _normalize_utc_timestamp(token.issued_at, "issued_at").to_pydatetime()
        expires = _normalize_utc_timestamp(token.expires_at, "expires_at").to_pydatetime()
        if (issued - now).total_seconds() > 60.0:
            raise PermissionError("FAIL_CLOSED: ApprovalToken issued_at is in the future.")
        if expires <= now:
            raise PermissionError("FAIL_CLOSED: ApprovalToken has expired.")
        if expires <= issued:
            raise PermissionError("FAIL_CLOSED: ApprovalToken expires_at must be after issued_at.")


def compute_signal_fingerprint(record: SignalRecord) -> str:
    """Canonical deterministic SHA-256 over every immutable, meaning-affecting field."""
    payload = {
        "signal_id": str(record.signal_id).strip(),
        "version": str(record.version).strip(),
        "name": str(record.name).strip(),
        "hypothesis": str(record.hypothesis).strip(),
        "formula": str(record.formula).strip(),
        "params": record.params or {},
        "asset_class": str(record.asset_class).strip(),
        "timeframe": str(record.timeframe).strip(),
        "observation_frequency": str(record.observation_frequency).strip().lower(),
        "horizon_bars": int(record.horizon_bars),
        "required_data": sorted(str(d).strip() for d in (record.required_data or ())),
        "data_vintage_hash": str(record.data_vintage_hash).strip(),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class SignalRegistry:
    """Durable SQLite-backed versioned signal registry with trusted approval boundary."""

    def __init__(
        self,
        db_path: str,
        authorization_policy: Optional[SignalAuthorizationPolicy] = None,
    ):
        self.db_path = os.path.abspath(db_path)
        self._auth_policy = authorization_policy
        os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
        self._init_db()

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

    def _init_db(self) -> None:
        with self._conn_ctx() as conn:
            conn.execute("BEGIN IMMEDIATE;")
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
                    timeframe TEXT NOT NULL,
                    observation_frequency TEXT NOT NULL,
                    horizon_bars INTEGER NOT NULL,
                    required_data_json TEXT NOT NULL,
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
                    used_at TEXT NOT NULL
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
            conn.execute("COMMIT;")

    def register(self, record: SignalRecord, actor: str = "researcher") -> str:
        if not record.signal_id.strip() or not record.version.strip() or not record.name.strip():
            raise ValueError("FAIL_CLOSED: signal_id, version, and name must be non-empty.")
        if not record.hypothesis.strip() or not record.formula.strip():
            raise ValueError("FAIL_CLOSED: hypothesis and formula must be non-empty.")
        if int(record.horizon_bars) < 1:
            raise ValueError("FAIL_CLOSED: horizon_bars must be >= 1.")
        resolve_annualization_factor(record.observation_frequency)
        if not record.timeframe.strip() or not record.asset_class.strip():
            raise ValueError("FAIL_CLOSED: timeframe and asset_class must be non-empty.")
        if not record.data_vintage_hash.strip():
            raise ValueError("FAIL_CLOSED: data_vintage_hash must be non-empty.")
        if record.stage not in SIGNAL_LIFECYCLE_STAGES:
            raise ValueError(f"FAIL_CLOSED: Invalid stage {record.stage!r}.")
        if record.stage in APPROVAL_REQUIRED_STAGES:
            raise ValueError(
                f"FAIL_CLOSED: Cannot register directly into privileged stage {record.stage!r}."
            )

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
                    asset_class, timeframe, observation_frequency, horizon_bars,
                    required_data_json, data_vintage_hash, fingerprint,
                    stage, notes, metadata_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    record.signal_id,
                    record.version,
                    record.name,
                    record.hypothesis,
                    record.formula,
                    json.dumps(record.params, sort_keys=True),
                    record.asset_class,
                    record.timeframe,
                    record.observation_frequency.strip().lower(),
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
        d["required_data"] = json.loads(d.pop("required_data_json"))
        d["metadata"] = json.loads(d.pop("metadata_json"))
        return d

    def get_lifecycle_history(self, signal_id: str, version: str) -> List[Dict[str, Any]]:
        with self._conn_ctx() as conn:
            rows = conn.execute(
                """
                SELECT * FROM signal_lifecycle_events
                WHERE signal_id = ? AND version = ?
                ORDER BY id ASC
                """,
                (signal_id, version),
            ).fetchall()
        return [dict(r) for r in rows]

    def transition_stage(
        self,
        signal_id: str,
        version: str,
        target_stage: str,
        requested_by: str,
        approval_token: Optional[ApprovalToken] = None,
        reason: str = "",
        validation_metrics: Optional[Dict[str, Any]] = None,
        as_of: Optional[datetime] = None,
    ) -> Dict[str, Any]:
        """
        Transitions a signal lifecycle stage.
        Privileged stages require a trusted SignalAuthorizationPolicy configured at registry
        construction time plus a valid, scoped, single-use, non-expired ApprovalToken.
        Caller-supplied allowlists are intentionally NOT accepted.
        """
        if target_stage not in SIGNAL_LIFECYCLE_STAGES:
            raise ValueError(f"FAIL_CLOSED: Invalid target stage {target_stage!r}.")
        requester = str(requested_by or "").strip()
        if not requester:
            raise PermissionError("FAIL_CLOSED: requested_by is required.")

        approver_id: Optional[str] = None
        token_id: Optional[str] = None
        if target_stage in APPROVAL_REQUIRED_STAGES:
            if self._auth_policy is None:
                raise PermissionError(
                    "FAIL_CLOSED: No trusted SignalAuthorizationPolicy configured on registry."
                )
            self._auth_policy.verify_token(
                token=approval_token,
                signal_id=signal_id,
                version=version,
                target_stage=target_stage,
                requested_by=requester,
                as_of=as_of,
            )
            approver_id = approval_token.approver_id  # type: ignore[union-attr]
            token_id = approval_token.token_id  # type: ignore[union-attr]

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
                raise ValueError(
                    f"FAIL_CLOSED: Invalid lifecycle transition {curr_stage!r} -> {target_stage!r}."
                )
            if target_stage in ("validated", "paper", "approved"):
                if not isinstance(validation_metrics, dict) or not validation_metrics:
                    conn.execute("ROLLBACK;")
                    raise ValueError(
                        f"FAIL_CLOSED: Transition to {target_stage!r} requires validation_metrics evidence."
                    )

            if token_id is not None:
                used = conn.execute(
                    "SELECT 1 FROM used_approval_tokens WHERE token_id = ?", (token_id,)
                ).fetchone()
                if used is not None:
                    conn.execute("ROLLBACK;")
                    raise PermissionError(f"FAIL_CLOSED: ApprovalToken {token_id!r} was already used (replay rejected).")
                conn.execute(
                    "INSERT INTO used_approval_tokens (token_id, approver_id, scope, used_at) VALUES (?, ?, ?, ?);",
                    (token_id, approver_id, f"{signal_id}@{version}:{target_stage}", now_iso),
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
    label_end_timestamps: pd.DatetimeIndex,
    holdout_start: pd.Timestamp,
    observation_frequency: str,
    horizon_bars: int = 1,
    cost_bps_one_way: float = 15.0,
) -> Dict[str, Any]:
    """
    Strictly pre-holdout predictive power evaluation with explicit frequency, horizon,
    timezone-aware label-end checks, and overlapping-horizon effective-N adjustment.
    """
    ann_factor = resolve_annualization_factor(observation_frequency)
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
    # Adjust effective sample size for overlapping forward-return horizons
    n_eff = max(3.0, n / float(horizon_bars))
    denom = math.sqrt(max(1e-12, 1.0 - pearson_ic ** 2))
    ic_tstat = float(pearson_ic * math.sqrt(max(1.0, n_eff - 2.0)) / denom)

    pos = np.sign(sig)
    gross_rets = pos * ret
    turnover = np.abs(np.diff(pos, prepend=0.0))
    cost_drag = turnover * (float(cost_bps_one_way) / 10000.0)
    net_rets = gross_rets - cost_drag

    # Per-period scaling accounts for horizon_bars overlap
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


def find_redundant_signal_pairs(
    corr_matrix: pd.DataFrame,
    threshold: float = 0.70,
) -> List[Tuple[str, str, float]]:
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
) -> Dict[str, Any]:
    """
    Compares baseline vs augmented portfolio over identical aligned pre-holdout windows,
    reporting return, volatility, drawdown, Sharpe, correlation, and marginal improvement.
    """
    ann_factor = resolve_annualization_factor(observation_frequency)
    if not (0.0 < float(blend_weight) < 1.0):
        raise ValueError(f"FAIL_CLOSED: blend_weight must be in (0, 1), got {blend_weight}.")
    if not math.isfinite(float(candidate_cost_bps)) or float(candidate_cost_bps) < 0.0:
        raise ValueError(f"FAIL_CLOSED: Invalid candidate_cost_bps={candidate_cost_bps}.")

    b_idx = _assert_pre_holdout(base_returns.index, holdout_start, "base_returns")
    c_idx = _assert_pre_holdout(candidate_returns.index, holdout_start, "candidate_returns")
    b_s = pd.Series(base_returns.to_numpy(dtype=float), index=b_idx, name="base")
    c_s = pd.Series(candidate_returns.to_numpy(dtype=float), index=c_idx, name="cand")
    df = pd.concat([b_s, c_s], axis=1).dropna()
    if len(df) < int(min_observations):
        raise ValueError(
            f"FAIL_CLOSED: Insufficient aligned observations ({len(df)} < {min_observations})."
        )

    cand_net = df["cand"] - (float(candidate_cost_bps) / 10000.0)
    w = float(blend_weight)
    blended = (1.0 - w) * df["base"] + w * cand_net

    def _stats(s: pd.Series) -> Tuple[float, float, float, float]:
        ann_ret = float(s.mean() * ann_factor)
        ann_vol = float(s.std(ddof=1) * math.sqrt(ann_factor))
        sr = (ann_ret / ann_vol) if ann_vol > 1e-9 else 0.0
        eq = (1.0 + s).cumprod()
        peak = eq.cummax()
        mdd = float(((eq - peak) / peak).min())
        return ann_ret, ann_vol, sr, mdd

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
    }


def evaluate_regime_conditioned_ic(
    signal_values: pd.Series,
    forward_returns: pd.Series,
    label_end_timestamps: pd.DatetimeIndex,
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
    label_end_timestamps: pd.DatetimeIndex,
    holdout_start: pd.Timestamp,
    horizon_bars: int = 1,
    rolling_window: int = 60,
    ic_floor: float = 0.0,
    min_ratio: float = 0.5,
    significance_alpha: float = 0.05,
    multiple_testing_trials: int = 1,
) -> Dict[str, Any]:
    """
    Statistically aware signal decay detector using Fisher-z SE adjusted for overlapping
    horizons and Bonferroni multiple-testing correction. Distinguishes INSUFFICIENT_EVIDENCE
    and noisy WATCH states from statistically significant DEGRADED decay.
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
    }
