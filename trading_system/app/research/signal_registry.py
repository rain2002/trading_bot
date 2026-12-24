"""
Stage 2, Step 1: Versioned Signal Registry & Signal Evaluation Harness.

Strictly isolated from production bots (etf_gold_bot, bond_cash_bot, run_manager, cro).
A signal is tracked as a first-class, versioned research artifact distinct from a
complete trading strategy. All evaluation helpers enforce locked holdout isolation
and fail closed on invalid, missing, duplicate, or out-of-order inputs.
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


@dataclass(frozen=True)
class SignalRecord:
    signal_id: str
    version: str
    name: str
    hypothesis: str
    formula: str
    params: Dict[str, Any]
    asset_class: str
    horizon_bars: int
    data_vintage_hash: str
    stage: str = "discovered"
    notes: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)


def _assert_pre_holdout(index: pd.DatetimeIndex, holdout_start: pd.Timestamp, label: str = "index") -> None:
    if not isinstance(index, pd.DatetimeIndex) or len(index) == 0:
        raise ValueError(f"FAIL_CLOSED: {label} must be a non-empty DatetimeIndex.")
    if index.has_duplicates:
        raise ValueError(f"FAIL_CLOSED: {label} contains duplicate timestamps.")
    if not index.is_monotonic_increasing:
        raise ValueError(f"FAIL_CLOSED: {label} must be strictly chronologically ordered.")
    h_ts = pd.Timestamp(holdout_start)
    if index.max() >= h_ts:
        raise RuntimeError(
            f"FAIL_CLOSED: {label} touched locked holdout window "
            f"(max={index.max().date()} >= holdout_start={h_ts.date()})."
        )


def _align_signal_and_returns(
    signal_values: pd.Series,
    forward_returns: pd.Series,
    holdout_start: pd.Timestamp,
) -> pd.DataFrame:
    if not isinstance(signal_values, pd.Series) or not isinstance(forward_returns, pd.Series):
        raise ValueError("FAIL_CLOSED: signal_values and forward_returns must be pandas Series.")
    _assert_pre_holdout(signal_values.index, holdout_start, "signal_values")
    _assert_pre_holdout(forward_returns.index, holdout_start, "forward_returns")
    df = pd.DataFrame({"signal": signal_values.astype(float), "fwd_ret": forward_returns.astype(float)}).dropna()
    if df.empty:
        raise ValueError("FAIL_CLOSED: No overlapping finite observations between signal and forward returns.")
    if not np.isfinite(df["signal"].to_numpy()).all() or not np.isfinite(df["fwd_ret"].to_numpy()).all():
        raise ValueError("FAIL_CLOSED: Non-finite values detected in signal or forward returns.")
    return df


def compute_signal_fingerprint(
    name: str,
    version: str,
    formula: str,
    params: Dict[str, Any],
    horizon_bars: int,
    data_vintage_hash: str,
) -> str:
    payload = {
        "name": str(name).strip(),
        "version": str(version).strip(),
        "formula": str(formula).strip(),
        "params": params or {},
        "horizon_bars": int(horizon_bars),
        "data_vintage_hash": str(data_vintage_hash).strip(),
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


class SignalRegistry:
    """Durable SQLite-backed versioned signal registry with auditable lifecycle transitions."""

    def __init__(self, db_path: str):
        self.db_path = os.path.abspath(db_path)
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
                    horizon_bars INTEGER NOT NULL,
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
                    reason TEXT NOT NULL,
                    metrics_json TEXT,
                    timestamp TEXT NOT NULL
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
        if record.stage not in SIGNAL_LIFECYCLE_STAGES:
            raise ValueError(f"FAIL_CLOSED: Invalid stage {record.stage!r}.")
        if record.stage in APPROVAL_REQUIRED_STAGES:
            raise ValueError(
                f"FAIL_CLOSED: Cannot register directly into privileged stage {record.stage!r}; "
                "use transition_stage() with authorized approval."
            )

        fp = compute_signal_fingerprint(
            name=record.name,
            version=record.version,
            formula=record.formula,
            params=record.params,
            horizon_bars=record.horizon_bars,
            data_vintage_hash=record.data_vintage_hash,
        )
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
                    asset_class, horizon_bars, data_vintage_hash, fingerprint,
                    stage, notes, metadata_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    record.signal_id,
                    record.version,
                    record.name,
                    record.hypothesis,
                    record.formula,
                    json.dumps(record.params, sort_keys=True),
                    record.asset_class,
                    int(record.horizon_bars),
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
                    signal_id, version, from_stage, to_stage, actor, reason, metrics_json, timestamp
                ) VALUES (?, ?, NULL, ?, ?, ?, NULL, ?);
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
        d["metadata"] = json.loads(d.pop("metadata_json"))
        return d

    def list_signals(self, stage: Optional[str] = None) -> List[Dict[str, Any]]:
        with self._conn_ctx() as conn:
            if stage is None:
                rows = conn.execute("SELECT * FROM signals ORDER BY signal_id, version").fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM signals WHERE stage = ? ORDER BY signal_id, version", (stage,)
                ).fetchall()
        out = []
        for row in rows:
            d = dict(row)
            d["params"] = json.loads(d.pop("params_json"))
            d["metadata"] = json.loads(d.pop("metadata_json"))
            out.append(d)
        return out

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
        actor: str,
        authorized_approvers: Optional[Iterable[str]] = None,
        reason: str = "",
        validation_metrics: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        if target_stage not in SIGNAL_LIFECYCLE_STAGES:
            raise ValueError(f"FAIL_CLOSED: Invalid target stage {target_stage!r}.")
        actor_name = str(actor or "").strip()
        if not actor_name:
            raise PermissionError("FAIL_CLOSED: actor is required for lifecycle transitions.")

        if target_stage in APPROVAL_REQUIRED_STAGES:
            allow = {str(a).strip() for a in (authorized_approvers or []) if str(a).strip()}
            if not allow or actor_name not in allow:
                raise PermissionError(
                    f"FAIL_CLOSED: Unauthorized actor {actor_name!r} for transition to {target_stage!r}."
                )

        now_iso = datetime.now(timezone.utc).isoformat()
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

            conn.execute(
                "UPDATE signals SET stage = ?, updated_at = ? WHERE signal_id = ? AND version = ?",
                (target_stage, now_iso, signal_id, version),
            )
            conn.execute(
                """
                INSERT INTO signal_lifecycle_events (
                    signal_id, version, from_stage, to_stage, actor, reason, metrics_json, timestamp
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?);
                """,
                (
                    signal_id,
                    version,
                    curr_stage,
                    target_stage,
                    actor_name,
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
        h_ts = pd.Timestamp(holdout_start)
        e_ts = pd.Timestamp(eval_end)
        if e_ts >= h_ts:
            raise RuntimeError(
                f"FAIL_CLOSED: Evaluation end {e_ts.date()} touches locked holdout (>= {h_ts.date()})."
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
                (signal_id, version, str(e_ts.date()), str(h_ts.date()), json.dumps(metrics, sort_keys=True), now_iso),
            )
            conn.execute("COMMIT;")


def evaluate_signal_ic(
    signal_values: pd.Series,
    forward_returns: pd.Series,
    holdout_start: pd.Timestamp,
    cost_bps_one_way: float = 15.0,
) -> Dict[str, Any]:
    """
    Computes strictly pre-holdout predictive power (Pearson IC, Spearman Rank-IC,
    t-statistic, hit rate, and gross/net sign-weighted return proxy).
    """
    df = _align_signal_and_returns(signal_values, forward_returns, holdout_start)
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
    rank_ic_res = spearmanr(sig, ret)
    rank_ic = float(rank_ic_res.statistic)
    denom = math.sqrt(max(1e-12, 1.0 - pearson_ic ** 2))
    ic_tstat = float(pearson_ic * math.sqrt(max(1, n - 2)) / denom)

    pos = np.sign(sig)
    gross_rets = pos * ret
    turnover = np.abs(np.diff(pos, prepend=0.0))
    daily_cost = turnover * (float(cost_bps_one_way) / 10000.0)
    net_rets = gross_rets - daily_cost

    hit_rate = float(np.mean(np.sign(sig) == np.sign(ret)))
    gross_ann = float(np.mean(gross_rets) * 252.0)
    net_ann = float(np.mean(net_rets) * 252.0)
    net_std = float(np.std(net_rets, ddof=1)) if n > 1 else 0.0
    net_sharpe = float((np.mean(net_rets) / net_std) * math.sqrt(252.0)) if net_std > 1e-9 else 0.0

    return {
        "observations": n,
        "pearson_ic": round(pearson_ic, 6),
        "rank_ic": round(rank_ic, 6),
        "ic_tstat": round(ic_tstat, 4),
        "hit_rate": round(hit_rate, 6),
        "gross_ann_return": round(gross_ann, 6),
        "net_ann_return": round(net_ann, 6),
        "net_sharpe": round(net_sharpe, 4),
        "avg_turnover": round(float(np.mean(turnover)), 6),
        "eval_start": str(df.index.min().date()),
        "eval_end": str(df.index.max().date()),
    }


def compute_signal_correlation_matrix(
    signals: Dict[str, pd.Series],
    holdout_start: pd.Timestamp,
) -> pd.DataFrame:
    """Computes pairwise Spearman correlation strictly pre-holdout to detect redundant signals."""
    if not signals:
        raise ValueError("FAIL_CLOSED: signals dict cannot be empty.")
    cols: Dict[str, pd.Series] = {}
    for name, ser in signals.items():
        _assert_pre_holdout(ser.index, holdout_start, f"signal[{name}]")
        cols[name] = ser.astype(float)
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
    blend_weight: float = 0.25,
) -> Dict[str, float]:
    """Measures marginal Sharpe and drawdown impact of adding a candidate signal to a baseline."""
    if not (0.0 < float(blend_weight) < 1.0):
        raise ValueError(f"FAIL_CLOSED: blend_weight must be in (0, 1), got {blend_weight}.")
    _assert_pre_holdout(base_returns.index, holdout_start, "base_returns")
    _assert_pre_holdout(candidate_returns.index, holdout_start, "candidate_returns")
    df = pd.DataFrame({"base": base_returns.astype(float), "cand": candidate_returns.astype(float)}).dropna()
    if len(df) < 20:
        raise ValueError("FAIL_CLOSED: Need >= 20 overlapping rows for incremental contribution.")

    w = float(blend_weight)
    blended = (1.0 - w) * df["base"] + w * df["cand"]

    def _sharpe(s: pd.Series) -> float:
        std = float(s.std(ddof=1))
        return float((s.mean() / std) * math.sqrt(252.0)) if std > 1e-9 else 0.0

    def _max_dd(s: pd.Series) -> float:
        eq = (1.0 + s).cumprod()
        peak = eq.cummax()
        return float(((eq - peak) / peak).min())

    base_sr = _sharpe(df["base"])
    blend_sr = _sharpe(blended)
    base_dd = _max_dd(df["base"])
    blend_dd = _max_dd(blended)
    return {
        "base_sharpe": round(base_sr, 4),
        "blended_sharpe": round(blend_sr, 4),
        "marginal_sharpe": round(blend_sr - base_sr, 4),
        "base_max_dd": round(base_dd, 6),
        "blended_max_dd": round(blend_dd, 6),
        "marginal_max_dd": round(blend_dd - base_dd, 6),
        "corr_with_base": round(float(df["base"].corr(df["cand"])), 6),
    }


def evaluate_regime_conditioned_ic(
    signal_values: pd.Series,
    forward_returns: pd.Series,
    regimes: pd.Series,
    holdout_start: pd.Timestamp,
) -> Dict[str, Dict[str, Any]]:
    """Evaluates signal IC/Rank-IC separately within each market regime strictly pre-holdout."""
    df = _align_signal_and_returns(signal_values, forward_returns, holdout_start)
    _assert_pre_holdout(regimes.index, holdout_start, "regimes")
    df["regime"] = regimes.reindex(df.index)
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
        out[str(reg)] = {
            "observations": n,
            "pearson_ic": round(p_ic, 6),
            "rank_ic": round(r_ic, 6),
        }
    return out


def detect_signal_decay(
    signal_values: pd.Series,
    forward_returns: pd.Series,
    holdout_start: pd.Timestamp,
    rolling_window: int = 60,
    ic_floor: float = 0.0,
    min_ratio: float = 0.5,
) -> Dict[str, Any]:
    """Detects rolling IC decay comparing recent window against prior historical baseline."""
    df = _align_signal_and_returns(signal_values, forward_returns, holdout_start)
    win = int(rolling_window)
    if win < 10:
        raise ValueError("FAIL_CLOSED: rolling_window must be >= 10.")
    if len(df) < win * 2:
        raise ValueError(f"FAIL_CLOSED: Need at least {win * 2} observations to detect decay.")

    recent = df.iloc[-win:]
    prior = df.iloc[:-win]

    def _safe_ic(frame: pd.DataFrame) -> float:
        if frame["signal"].std() < 1e-12 or frame["fwd_ret"].std() < 1e-12:
            return 0.0
        return float(np.corrcoef(frame["signal"].to_numpy(), frame["fwd_ret"].to_numpy())[0, 1])

    baseline_ic = _safe_ic(prior)
    recent_ic = _safe_ic(recent)
    degraded = (recent_ic <= float(ic_floor)) or (
        baseline_ic > 0.0 and recent_ic < baseline_ic * float(min_ratio)
    )
    return {
        "status": "DEGRADED" if degraded else "HEALTHY",
        "baseline_ic": round(baseline_ic, 6),
        "recent_ic": round(recent_ic, 6),
        "rolling_window": win,
        "prior_observations": len(prior),
    }
