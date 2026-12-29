"""
Set 2: Quant Research Lab & Strategy Families (Tasks 7-12)
==========================================================
Provides reproducible experiment tracking, purged walk-forward validation with
locked holdout protection, benchmark preservation, 6 established strategy families,
net-of-cost robustness & Monte Carlo evaluation, and human-approved paper promotion.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
import os
import sqlite3
import struct
import subprocess
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from trading_system.app.common.interfaces import StrategyInterface
from trading_system.app.validation.trial_logger import get_current_commit_hash


# ---------------------------------------------------------------------------
# Task 7: Experiment Tracking & Reproducibility
# ---------------------------------------------------------------------------

@dataclass
class ExperimentRecord:
    experiment_id: str
    hypothesis: str
    strategy_family: str
    params: Dict[str, Any]
    seed: int
    data_vintage_hash: str
    train_start: str
    train_end: str
    oos_start: str
    oos_end: str
    net_cagr: float
    net_sharpe: float
    max_drawdown: float
    deflated_sharpe: float
    status: str  # "REJECTED", "PASSED_WFA", "PAPER_SHADOW"
    commit_hash: str = ""
    approved_by: Optional[str] = None
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    evaluation_config: Dict[str, Any] = field(default_factory=dict)


def _canonical_json_strict(value: Any, label: str) -> str:
    """Serializes `value` canonically while rejecting NaN/Infinity and non-dict top levels."""
    if not isinstance(value, dict):
        raise ValueError(f"FAIL_CLOSED: {label} must be a dict (got {type(value).__name__}).")
    try:
        return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"FAIL_CLOSED: {label} is not canonically JSON-serializable: {exc}") from exc


_PLACEHOLDER_COMMIT_HASHES = frozenset({"", "unknown", "none", "null", "n/a", "legacy-unknown"})

REQUIRED_EVALUATION_CONFIG_KEYS = (
    "annual_turnover",
    "cost_bps_one_way",
    "slippage_stress_multiplier",
    "mc_paths",
    "block_size",
    "block_sizes",
    "seed",
    "order_costs_sha256",
)

TERMINAL_TRIAL_STATUSES = frozenset({"COMPLETED", "PASSED_WFA", "REJECTED", "FAILED"})
PERMITTED_TRIAL_STATUSES = frozenset({"STARTED"}) | TERMINAL_TRIAL_STATUSES
PROMOTION_ONLY_EXPERIMENT_STATUSES = frozenset({"PAPER_SHADOW"})
SUPPORTED_INTENT_MARKETS = frozenset({"US", "INDIA"})

_RESEARCH_TRIALS_SCHEMA_VERSION = 2
_TRIAL_METRIC_COLS = ("net_cagr", "net_sharpe", "max_drawdown", "deflated_sharpe")
_TRIAL_COLUMNS = (
    "trial_fingerprint",
    "legacy_fingerprint",
    "experiment_id",
    "hypothesis",
    "strategy_family",
    "params_json",
    "evaluation_config_json",
    "seed",
    "data_vintage_hash",
    "commit_hash",
    "train_start",
    "train_end",
    "oos_start",
    "oos_end",
    "status",
    "net_cagr",
    "net_sharpe",
    "max_drawdown",
    "deflated_sharpe",
    "created_at",
    "provenance_quality",
)

_RESEARCH_TRIALS_V2_COLUMNS_SQL = """
    trial_fingerprint TEXT PRIMARY KEY NOT NULL,
    legacy_fingerprint TEXT NOT NULL,
    experiment_id TEXT NOT NULL,
    hypothesis TEXT NOT NULL,
    strategy_family TEXT NOT NULL,
    params_json TEXT NOT NULL,
    evaluation_config_json TEXT NOT NULL,
    seed INTEGER NOT NULL,
    data_vintage_hash TEXT NOT NULL,
    commit_hash TEXT NOT NULL,
    train_start TEXT NOT NULL,
    train_end TEXT NOT NULL,
    oos_start TEXT NOT NULL,
    oos_end TEXT NOT NULL,
    status TEXT NOT NULL,
    net_cagr REAL,
    net_sharpe REAL,
    max_drawdown REAL,
    deflated_sharpe REAL,
    created_at TEXT NOT NULL,
    provenance_quality TEXT NOT NULL DEFAULT 'VERIFIED',
    CONSTRAINT chk_research_trials_status_and_metrics CHECK (
        (
            status = 'FAILED'
            AND net_cagr IS NULL
            AND net_sharpe IS NULL
            AND max_drawdown IS NULL
            AND deflated_sharpe IS NULL
        )
        OR (
            status IN ('STARTED', 'COMPLETED', 'PASSED_WFA', 'REJECTED')
            AND net_cagr IS NOT NULL
            AND net_sharpe IS NOT NULL
            AND max_drawdown IS NOT NULL
            AND deflated_sharpe IS NOT NULL
            AND typeof(net_cagr) IN ('real', 'integer')
            AND typeof(net_sharpe) IN ('real', 'integer')
            AND typeof(max_drawdown) IN ('real', 'integer')
            AND typeof(deflated_sharpe) IN ('real', 'integer')
            AND net_cagr = net_cagr AND abs(net_cagr) < 1e999
            AND net_sharpe = net_sharpe AND abs(net_sharpe) < 1e999
            AND max_drawdown = max_drawdown AND abs(max_drawdown) < 1e999
            AND deflated_sharpe = deflated_sharpe AND abs(deflated_sharpe) < 1e999
        )
    )
"""

_FINALIZATION_INTENT_INDEX_NAME = "idx_research_trial_events_intent_id_unique"
_FINALIZATION_INTENT_INDEX_DDL = (
    f"CREATE UNIQUE INDEX IF NOT EXISTS {_FINALIZATION_INTENT_INDEX_NAME} "
    "ON research_trial_events(finalization_intent_id) "
    "WHERE finalization_intent_id IS NOT NULL;"
)


def _normalize_metric_for_hash(value: Any, label: str) -> float:
    f = _require_finite_float(value, label)
    return 0.0 if f == 0.0 else f


def _validate_trial_status_and_metrics(
    status: str,
    net_cagr: Optional[float],
    net_sharpe: Optional[float],
    max_drawdown: Optional[float],
    deflated_sharpe: Optional[float],
    *,
    allowed_statuses: Any = PERMITTED_TRIAL_STATUSES,
) -> Tuple[Optional[float], Optional[float], Optional[float], Optional[float]]:
    clean_status = _require_nonempty_str(status, "status")
    if clean_status not in allowed_statuses:
        raise ValueError(
            f"FAIL_CLOSED: Invalid trial status {clean_status!r} "
            f"(expected one of {sorted(allowed_statuses)})."
        )
    raw = (
        ("net_cagr", net_cagr),
        ("net_sharpe", net_sharpe),
        ("max_drawdown", max_drawdown),
        ("deflated_sharpe", deflated_sharpe),
    )
    if clean_status == "FAILED":
        non_null = [name for name, val in raw if val is not None]
        if non_null:
            raise ValueError(
                f"FAIL_CLOSED: FAILED trials must have NULL for all four metrics (got non-NULL: {non_null})."
            )
        return (None, None, None, None)
    return tuple(_require_finite_float(val, name) for name, val in raw)  # type: ignore[return-value]


def _metrics_equal(
    status: str,
    existing: Tuple[Any, Any, Any, Any],
    supplied: Tuple[Optional[float], Optional[float], Optional[float], Optional[float]],
) -> bool:
    if status == "FAILED":
        return all(e is None and s is None for e, s in zip(existing, supplied))
    for e, s in zip(existing, supplied):
        if e is None or s is None:
            return False
        if not math.isclose(float(e), float(s), abs_tol=1e-12):
            return False
    return True


def _typed_value_token(val: Any) -> Tuple[str, Any]:
    """Preserves SQLite storage class and exact IEEE-754 bit pattern for REALs."""
    if val is None:
        return ("null", None)
    if isinstance(val, int) and not isinstance(val, bool):
        return ("integer", int(val))
    if isinstance(val, float):
        return ("real", struct.pack("!d", val).hex())
    if isinstance(val, str):
        return ("text", val)
    if isinstance(val, (bytes, bytearray)):
        return ("blob", bytes(val).hex())
    raise ValueError(f"FAIL_CLOSED: Unsupported SQLite value type for snapshot: {type(val).__name__}.")


def _typed_row_snapshot(rows: List[sqlite3.Row], col_names: Tuple[str, ...]) -> List[Tuple[Tuple[str, Any], ...]]:
    return [tuple(_typed_value_token(row[c]) for c in col_names) for row in rows]


def compute_trial_result_sha256(
    *,
    status: str,
    net_cagr: Optional[float],
    net_sharpe: Optional[float],
    max_drawdown: Optional[float],
    deflated_sharpe: Optional[float],
) -> str:
    """Deterministic SHA-256 over canonical terminal trial status and 4 metrics (NULLs for FAILED)."""
    clean_status = _require_nonempty_str(status, "status")
    cagr_v, sr_v, dd_v, dsr_v = _validate_trial_status_and_metrics(
        clean_status,
        net_cagr,
        net_sharpe,
        max_drawdown,
        deflated_sharpe,
        allowed_statuses=TERMINAL_TRIAL_STATUSES,
    )
    payload = {
        "schema": "trial_result_v1",
        "status": clean_status,
        "net_cagr": None if cagr_v is None else (0.0 if cagr_v == 0.0 else cagr_v),
        "net_sharpe": None if sr_v is None else (0.0 if sr_v == 0.0 else sr_v),
        "max_drawdown": None if dd_v is None else (0.0 if dd_v == 0.0 else dd_v),
        "deflated_sharpe": None if dsr_v is None else (0.0 if dsr_v == 0.0 else dsr_v),
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_finalization_intent_id(
    *,
    market: str,
    run_id: str,
    attempt_id: str,
    trial_fingerprint: str,
    status: str,
    net_cagr: Optional[float],
    net_sharpe: Optional[float],
    max_drawdown: Optional[float],
    deflated_sharpe: Optional[float],
) -> str:
    """
    Deterministic cooperative intent identity binding (market, run_id, attempt_id,
    trial_fingerprint, result_sha256). Note: SHA-256 is content/identity binding only,
    NOT cryptographic authentication against a malicious direct database writer.
    """
    clean_market = _require_nonempty_str(market, "market")
    if clean_market not in SUPPORTED_INTENT_MARKETS:
        raise ValueError(
            f"FAIL_CLOSED: Unsupported market {clean_market!r} "
            f"(expected one of {sorted(SUPPORTED_INTENT_MARKETS)})."
        )
    clean_run_id = _require_nonempty_str(run_id, "run_id")
    clean_attempt_id = _require_nonempty_str(attempt_id, "attempt_id")
    clean_fp = _validate_sha256_hex(trial_fingerprint, "trial_fingerprint")
    result_sha256 = compute_trial_result_sha256(
        status=status,
        net_cagr=net_cagr,
        net_sharpe=net_sharpe,
        max_drawdown=max_drawdown,
        deflated_sharpe=deflated_sharpe,
    )
    payload = {
        "schema": "finalization_intent_v1",
        "market": clean_market,
        "run_id": clean_run_id,
        "attempt_id": clean_attempt_id,
        "trial_fingerprint": clean_fp,
        "result_sha256": result_sha256,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _require_nonempty_str(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"FAIL_CLOSED: {label} must be a non-empty string (got {value!r}).")
    return value.strip()


def _require_verified_commit_hash(value: Any) -> str:
    cleaned = _require_nonempty_str(value, "commit_hash")
    if cleaned.lower() in _PLACEHOLDER_COMMIT_HASHES:
        raise ValueError(f"FAIL_CLOSED: Placeholder/unknown commit_hash is not allowed: {value!r}.")
    return cleaned


def _require_full_commit_sha(value: Any) -> str:
    cleaned = _require_verified_commit_hash(value)
    if len(cleaned) != 40 or any(c not in "0123456789abcdef" for c in cleaned):
        raise ValueError(
            f"FAIL_CLOSED: commit_hash must be a full 40-char lowercase hexadecimal Git SHA (got {value!r})."
        )
    return cleaned


def _verify_git_commit_exists(commit_sha: Any, repo_dir: Optional[str] = None) -> str:
    """
    Validates that `commit_sha` is a full 40-char lowercase hex SHA AND resolves to
    an actual Git commit object in `repo_dir` (refusing shallow-clone downgrades).
    """
    sha = _require_full_commit_sha(commit_sha)
    target_dir = repo_dir or os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
    try:
        proc = subprocess.run(
            ["git", "-C", target_dir, "cat-file", "-t", sha],
            capture_output=True,
            text=True,
            timeout=10,
        )
    except Exception as exc:
        raise ValueError(f"FAIL_CLOSED: Unable to verify commit_hash {sha} in Git repository: {exc}") from exc

    if proc.returncode == 0:
        obj_type = proc.stdout.strip()
        if obj_type != "commit":
            raise ValueError(
                f"FAIL_CLOSED: commit_hash {sha} resolves to Git object type {obj_type!r}, not 'commit'."
            )
        return sha

    # Check explicitly for shallow clone; never silently downgrade to format-only verification.
    try:
        sh = subprocess.run(
            ["git", "-C", target_dir, "rev-parse", "--is-shallow-repository"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        is_shallow = sh.returncode == 0 and sh.stdout.strip().lower() == "true"
    except Exception:
        is_shallow = False
    if is_shallow:
        raise ValueError(
            f"FAIL_CLOSED: Commit {sha} could not be resolved in shallow Git repository ({target_dir}); "
            "refusing to downgrade to format-only verification."
        )
    raise ValueError(f"FAIL_CLOSED: Commit {sha} does not exist in Git repository ({target_dir}).")


def _require_finite_float(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(float(value)):
        raise ValueError(f"FAIL_CLOSED: {label} must be a finite number (got {value!r}).")
    return float(value)


def compute_order_costs_sha256(order_costs: Optional[pd.Series]) -> Optional[str]:
    """Deterministic SHA-256 hash binding an order-cost series' exact dates and finite values."""
    if order_costs is None:
        return None
    if not isinstance(order_costs, pd.Series):
        raise ValueError(f"FAIL_CLOSED: order_costs must be a pandas Series or None (got {type(order_costs).__name__}).")
    if order_costs.index.has_duplicates:
        raise ValueError("FAIL_CLOSED: order_costs index contains duplicate timestamps.")
    ordered = order_costs.sort_index()
    entries = []
    for ts, val in ordered.items():
        if pd.isna(val) or isinstance(val, bool) or not math.isfinite(float(val)):
            raise ValueError(f"FAIL_CLOSED: order_costs contains missing or non-finite value at {ts!r}: {val!r}")
        entries.append([str(ts), float(val)])
    payload = json.dumps(entries, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def validate_evaluation_config(eval_cfg: Any) -> Dict[str, Any]:
    """Validates the complete mandatory evaluation configuration schema."""
    if not isinstance(eval_cfg, dict):
        raise ValueError(f"FAIL_CLOSED: evaluation_config must be a dict (got {type(eval_cfg).__name__}).")
    missing = [k for k in REQUIRED_EVALUATION_CONFIG_KEYS if k not in eval_cfg]
    if missing:
        raise ValueError(f"FAIL_CLOSED: evaluation_config missing mandatory keys: {missing}.")

    annual_turnover = _require_finite_float(eval_cfg["annual_turnover"], "evaluation_config.annual_turnover")
    if annual_turnover < 0.0:
        raise ValueError("FAIL_CLOSED: evaluation_config.annual_turnover must be >= 0.")
    cost_bps = _require_finite_float(eval_cfg["cost_bps_one_way"], "evaluation_config.cost_bps_one_way")
    if cost_bps < 0.0:
        raise ValueError("FAIL_CLOSED: evaluation_config.cost_bps_one_way must be >= 0.")
    slippage_mult = _require_finite_float(
        eval_cfg["slippage_stress_multiplier"], "evaluation_config.slippage_stress_multiplier"
    )
    if slippage_mult < 1.0:
        raise ValueError("FAIL_CLOSED: evaluation_config.slippage_stress_multiplier must be >= 1.0.")

    mc_paths = eval_cfg["mc_paths"]
    if isinstance(mc_paths, bool) or not isinstance(mc_paths, int) or mc_paths < 1:
        raise ValueError(f"FAIL_CLOSED: evaluation_config.mc_paths must be int >= 1 (got {mc_paths!r}).")

    block_size = eval_cfg["block_size"]
    if isinstance(block_size, bool) or not isinstance(block_size, int) or block_size < 2:
        raise ValueError(f"FAIL_CLOSED: evaluation_config.block_size must be int >= 2 (got {block_size!r}).")

    block_sizes_raw = eval_cfg["block_sizes"]
    if block_sizes_raw is not None:
        if not isinstance(block_sizes_raw, (list, tuple)) or len(block_sizes_raw) == 0:
            raise ValueError("FAIL_CLOSED: evaluation_config.block_sizes must be None or a non-empty list/tuple of ints.")
        norm_bs = []
        for b in block_sizes_raw:
            if isinstance(b, bool) or not isinstance(b, int) or b < 2:
                raise ValueError(f"FAIL_CLOSED: evaluation_config.block_sizes contains invalid entry: {b!r}.")
            norm_bs.append(int(b))
        block_sizes_norm: Optional[List[int]] = norm_bs
    else:
        block_sizes_norm = None

    seed_val = eval_cfg["seed"]
    if isinstance(seed_val, bool) or not isinstance(seed_val, int):
        raise ValueError(f"FAIL_CLOSED: evaluation_config.seed must be an int (got {seed_val!r}).")

    oc_hash = eval_cfg["order_costs_sha256"]
    if oc_hash is not None:
        oc_hash = _validate_sha256_hex(oc_hash, "evaluation_config.order_costs_sha256")

    return {
        **eval_cfg,
        "annual_turnover": annual_turnover,
        "cost_bps_one_way": cost_bps,
        "slippage_stress_multiplier": slippage_mult,
        "mc_paths": int(mc_paths),
        "block_size": int(block_size),
        "block_sizes": block_sizes_norm,
        "seed": int(seed_val),
        "order_costs_sha256": oc_hash,
    }


def _validate_sha256_hex(fp: Any, label: str = "trial_fingerprint") -> str:
    if not isinstance(fp, str) or len(fp) != 64 or any(c not in "0123456789abcdef" for c in fp):
        raise ValueError(f"FAIL_CLOSED: Malformed {label} (expected 64-char lowercase hex SHA-256, got {fp!r}).")
    return fp


def _atomic_write_json(path: str, payload: Dict[str, Any]) -> None:
    """Crash-safe JSON persistence via sibling temp file, fsync, and atomic os.replace()."""
    parent = os.path.dirname(os.path.abspath(path))
    os.makedirs(parent, exist_ok=True)
    data = json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("utf-8")
    tmp_path = f"{path}.tmp.{os.getpid()}"
    try:
        with open(tmp_path, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, path)
    except Exception:
        try:
            if os.path.exists(tmp_path):
                os.unlink(tmp_path)
        except OSError:
            pass
        raise


class FinalizationIntentStore:
    """
    Minimal durable write-ahead intent store for cooperative finalization recovery.

    Records an immutable pending finalization intent to disk BEFORE calling
    ExperimentRegistry.finalize_trial(), and marks it COMMITTED only after the
    SQLite transaction commits. Does NOT claim cross-store atomicity between the
    JSON file and SQLite; instead, reconcile_with_registry() deterministically
    classifies crash windows and fails closed on conflicting/ambiguous states.
    """

    def __init__(self, path: str):
        self.path = os.path.abspath(path)

    def _load(self) -> Dict[str, Any]:
        if not os.path.exists(self.path):
            return {"schema": "finalization_intent_store_v1", "pending": {}, "committed": {}}
        with open(self.path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if (
            not isinstance(data, dict)
            or data.get("schema") != "finalization_intent_store_v1"
            or not isinstance(data.get("pending"), dict)
            or not isinstance(data.get("committed"), dict)
        ):
            raise ValueError(f"FAIL_CLOSED: Malformed finalization intent store at {self.path!r}.")
        return data

    def record_pending_intent(
        self,
        *,
        market: str,
        run_id: str,
        attempt_id: str,
        trial_fingerprint: str,
        status: str,
        net_cagr: Optional[float],
        net_sharpe: Optional[float],
        max_drawdown: Optional[float],
        deflated_sharpe: Optional[float],
    ) -> str:
        """Durably persists the pending intent BEFORE finalize_trial() is attempted."""
        fp = _validate_sha256_hex(trial_fingerprint, "trial_fingerprint")
        cagr_v, sr_v, dd_v, dsr_v = _validate_trial_status_and_metrics(
            status, net_cagr, net_sharpe, max_drawdown, deflated_sharpe,
            allowed_statuses=TERMINAL_TRIAL_STATUSES,
        )
        intent_id = compute_finalization_intent_id(
            market=market,
            run_id=run_id,
            attempt_id=attempt_id,
            trial_fingerprint=fp,
            status=status,
            net_cagr=cagr_v,
            net_sharpe=sr_v,
            max_drawdown=dd_v,
            deflated_sharpe=dsr_v,
        )
        entry = {
            "intent_id": intent_id,
            "market": market.strip(),
            "run_id": run_id.strip(),
            "attempt_id": attempt_id.strip(),
            "trial_fingerprint": fp,
            "status": status.strip(),
            "metrics": [cagr_v, sr_v, dd_v, dsr_v],
        }
        store = self._load()
        if fp in store["committed"]:
            if store["committed"][fp] != entry:
                raise ValueError(
                    f"FAIL_CLOSED: Conflicting committed intent already exists for {fp}."
                )
            return intent_id
        if fp in store["pending"] and store["pending"][fp] != entry:
            raise ValueError(
                f"FAIL_CLOSED: Conflicting pending intent already exists for {fp}."
            )
        store["pending"][fp] = entry
        _atomic_write_json(self.path, store)
        return intent_id

    def mark_committed(self, trial_fingerprint: str, intent_id: str) -> None:
        """Moves a matching pending intent to committed after DB commit succeeds."""
        fp = _validate_sha256_hex(trial_fingerprint, "trial_fingerprint")
        iid = _validate_sha256_hex(intent_id, "intent_id")
        store = self._load()
        if fp in store["committed"]:
            if store["committed"][fp]["intent_id"] != iid:
                raise ValueError(f"FAIL_CLOSED: Conflicting committed intent for {fp}.")
            return
        if fp not in store["pending"] or store["pending"][fp]["intent_id"] != iid:
            raise ValueError(f"FAIL_CLOSED: Missing or mismatched pending intent for {fp}.")
        store["committed"][fp] = store["pending"].pop(fp)
        _atomic_write_json(self.path, store)

    def get_entry(self, trial_fingerprint: str) -> Tuple[Optional[str], Optional[Dict[str, Any]]]:
        fp = _validate_sha256_hex(trial_fingerprint, "trial_fingerprint")
        store = self._load()
        if fp in store["pending"]:
            return ("PENDING", dict(store["pending"][fp]))
        if fp in store["committed"]:
            return ("COMMITTED", dict(store["committed"][fp]))
        return (None, None)

    def reconcile_with_registry(
        self,
        registry: "ExperimentRegistry",
        trial_fingerprint: str,
    ) -> str:
        """
        Deterministically classifies crash/restart state for a trial:
        - 'NO_INTENT': no intent recorded.
        - 'PENDING_DB_NOT_COMMITTED': intent persisted, DB still STARTED (never auto-FAILED).
        - 'COMMITTED_MANIFEST_CLOSURE_INCOMPLETE': DB finalized with exact matching intent_id,
          but manifest still shows pending (safe to call mark_committed()).
        - 'COMMITTED_CLOSED': both DB and manifest agree on committed intent_id.
        Raises ValueError('FAIL_CLOSED: ...') on external finalization or conflicting state.
        """
        state_kind, entry = self.get_entry(trial_fingerprint)
        if state_kind is None or entry is None:
            return "NO_INTENT"
        metrics = tuple(entry["metrics"])
        db_state = registry.recover_finalization_state(
            trial_fingerprint,
            expected_intent_id=entry["intent_id"],
            expected_status=entry["status"],
            expected_metrics=(metrics[0], metrics[1], metrics[2], metrics[3]),
        )
        if state_kind == "PENDING":
            if db_state == "PENDING_STARTED":
                return "PENDING_DB_NOT_COMMITTED"
            return "COMMITTED_MANIFEST_CLOSURE_INCOMPLETE"
        if db_state != "COMMITTED_RUNNER_OWNED":
            raise ValueError(
                f"FAIL_CLOSED: Manifest marks {trial_fingerprint} COMMITTED but DB is {db_state!r}."
            )
        return "COMMITTED_CLOSED"


class ExperimentRegistry:
    """SQLite-backed reproducible experiment and append-only research trial ledger."""

    def __init__(self, db_path: str, repo_dir: Optional[str] = None):
        self.db_path = db_path
        self.repo_dir = repo_dir
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=DELETE;")
        conn.execute("PRAGMA synchronous=FULL;")
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS experiments (
                    experiment_id TEXT PRIMARY KEY,
                    fingerprint TEXT NOT NULL,
                    hypothesis TEXT NOT NULL,
                    strategy_family TEXT NOT NULL,
                    params_json TEXT NOT NULL,
                    seed INTEGER NOT NULL,
                    data_vintage_hash TEXT NOT NULL,
                    train_start TEXT NOT NULL,
                    train_end TEXT NOT NULL,
                    oos_start TEXT NOT NULL,
                    oos_end TEXT NOT NULL,
                    net_cagr REAL NOT NULL,
                    net_sharpe REAL NOT NULL,
                    max_drawdown REAL NOT NULL,
                    deflated_sharpe REAL NOT NULL,
                    status TEXT NOT NULL,
                    commit_hash TEXT NOT NULL,
                    approved_by TEXT,
                    created_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS promotions (
                    promotion_id TEXT PRIMARY KEY,
                    experiment_id TEXT NOT NULL,
                    signal_id TEXT NOT NULL,
                    signal_version TEXT NOT NULL,
                    signal_fingerprint TEXT NOT NULL,
                    evidence_hash TEXT NOT NULL,
                    token_id TEXT NOT NULL UNIQUE,
                    approver_id TEXT NOT NULL,
                    requester_id TEXT NOT NULL,
                    benchmark_name TEXT NOT NULL,
                    state TEXT NOT NULL,
                    last_error TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            conn.execute(
                f"""
                CREATE TABLE IF NOT EXISTS research_trials ({_RESEARCH_TRIALS_V2_COLUMNS_SQL});
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS research_trial_events (
                    event_id INTEGER PRIMARY KEY AUTOINCREMENT,
                    trial_fingerprint TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    previous_status TEXT,
                    new_status TEXT NOT NULL,
                    net_cagr REAL,
                    net_sharpe REAL,
                    max_drawdown REAL,
                    deflated_sharpe REAL,
                    created_at TEXT NOT NULL,
                    finalization_intent_id TEXT
                );
                """
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS trg_research_trial_events_no_update
                BEFORE UPDATE ON research_trial_events
                BEGIN
                    SELECT RAISE(ABORT, 'FAIL_CLOSED: research_trial_events is append-only (UPDATE forbidden).');
                END;
                """
            )
            conn.execute(
                """
                CREATE TRIGGER IF NOT EXISTS trg_research_trial_events_no_delete
                BEFORE DELETE ON research_trial_events
                BEGIN
                    SELECT RAISE(ABORT, 'FAIL_CLOSED: research_trial_events is append-only (DELETE forbidden).');
                END;
                """
            )
            # Idempotent migration: add provenance_quality to pre-existing research_trials table.
            rt_cols = {r["name"] for r in conn.execute("PRAGMA table_info(research_trials)").fetchall()}
            if "provenance_quality" not in rt_cols:
                conn.execute(
                    "ALTER TABLE research_trials ADD COLUMN provenance_quality TEXT NOT NULL DEFAULT 'LEGACY_UNVERIFIED';"
                )
            # Idempotent migration: add trial_fingerprint column to legacy experiments table if missing.
            exp_cols = {r["name"] for r in conn.execute("PRAGMA table_info(experiments)").fetchall()}
            if "trial_fingerprint" not in exp_cols:
                conn.execute("ALTER TABLE experiments ADD COLUMN trial_fingerprint TEXT;")

            # Detect v2 schema state from ACTUAL database structure (never user_version alone).
            rt_info = conn.execute("PRAGMA table_info(research_trials)").fetchall()
            rt_sql_row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name='research_trials'"
            ).fetchone()
            rt_sql = rt_sql_row["sql"] if rt_sql_row and rt_sql_row["sql"] else ""
            has_v2_rt = (
                "chk_research_trials_status_and_metrics" in rt_sql
                and all(r["notnull"] == 0 for r in rt_info if r["name"] in _TRIAL_METRIC_COLS)
                and all(r["notnull"] == 1 for r in rt_info if r["name"] in ("trial_fingerprint", "experiment_id"))
            )
            ev_cols = {r["name"] for r in conn.execute("PRAGMA table_info(research_trial_events)").fetchall()}
            has_intent_col = "finalization_intent_id" in ev_cols
            has_intent_idx = (
                conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type='index' AND name=?",
                    (_FINALIZATION_INTENT_INDEX_NAME,),
                ).fetchone()
                is not None
            )

            # Complete READ-ONLY preflight BEFORE any DDL rebuild or backfill mutation.
            self._run_migration_preflight(conn)

            if not (has_v2_rt and has_intent_col and has_intent_idx):
                self._migrate_to_v2_schema(
                    conn,
                    has_v2_rt=has_v2_rt,
                    has_intent_col=has_intent_col,
                    has_intent_idx=has_intent_idx,
                )

            # Idempotently backfill ONLY eligible legacy experiments rows missing a stored trial_fingerprint.
            legacy_rows = conn.execute(
                "SELECT * FROM experiments WHERE trial_fingerprint IS NULL OR trial_fingerprint = ''"
            ).fetchall()
            for row in legacy_rows:
                row_status = str(row["status"]).strip() if isinstance(row["status"], str) else ""
                if row_status in PROMOTION_ONLY_EXPERIMENT_STATUSES:
                    # Preserve promotion-only PAPER_SHADOW rows untouched in experiments;
                    # do not fabricate research_trials or research_trial_events rows.
                    continue
                if row_status == "FAILED":
                    raise ValueError(
                        f"FAIL_CLOSED: Legacy experiments row experiment_id={row['experiment_id']!r} "
                        "has status='FAILED' with non-NULL metrics; explicit human remediation required."
                    )
                if row_status not in PERMITTED_TRIAL_STATUSES:
                    raise ValueError(
                        f"FAIL_CLOSED: Legacy experiments row experiment_id={row['experiment_id']!r} "
                        f"has unsupported status={row['status']!r}."
                    )
                try:
                    params = json.loads(row["params_json"])
                    commit_val = (row["commit_hash"] or "").strip() or "legacy-unknown"
                    trial_fp = self.compute_trial_fingerprint(
                        strategy_family=row["strategy_family"],
                        hypothesis=row["hypothesis"],
                        params=params,
                        seed=int(row["seed"]),
                        data_vintage_hash=row["data_vintage_hash"],
                        commit_hash=commit_val,
                        train_start=row["train_start"],
                        train_end=row["train_end"],
                        oos_start=row["oos_start"],
                        oos_end=row["oos_end"],
                        evaluation_config={},
                    )
                except Exception:
                    continue
                exp_id_exact = row["experiment_id"]
                self._verify_existing_trial_association(
                    conn,
                    experiment_id=exp_id_exact,
                    trial_fp=trial_fp,
                    legacy_fp=row["fingerprint"],
                    hypothesis=row["hypothesis"],
                    strategy_family=row["strategy_family"],
                    params_json=row["params_json"],
                    eval_cfg_json="{}",
                    seed=int(row["seed"]),
                    data_vintage_hash=row["data_vintage_hash"],
                    commit_hash=commit_val,
                    train_start=row["train_start"],
                    train_end=row["train_end"],
                    oos_start=row["oos_start"],
                    oos_end=row["oos_end"],
                )
                if not row["trial_fingerprint"]:
                    conn.execute(
                        "UPDATE experiments SET trial_fingerprint = ? WHERE experiment_id = ?",
                        (trial_fp, exp_id_exact),
                    )
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO research_trials (
                        trial_fingerprint, legacy_fingerprint, experiment_id, hypothesis,
                        strategy_family, params_json, evaluation_config_json, seed,
                        data_vintage_hash, commit_hash, train_start, train_end,
                        oos_start, oos_end, status, net_cagr, net_sharpe,
                        max_drawdown, deflated_sharpe, created_at, provenance_quality
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        trial_fp,
                        row["fingerprint"],
                        exp_id_exact,
                        row["hypothesis"],
                        row["strategy_family"],
                        row["params_json"],
                        "{}",
                        int(row["seed"]),
                        row["data_vintage_hash"],
                        commit_val,
                        row["train_start"],
                        row["train_end"],
                        row["oos_start"],
                        row["oos_end"],
                        row_status,
                        float(row["net_cagr"]),
                        float(row["net_sharpe"]),
                        float(row["max_drawdown"]),
                        float(row["deflated_sharpe"]),
                        row["created_at"],
                        "LEGACY_UNVERIFIED",
                    ),
                )
                if cur.rowcount == 1:
                    conn.execute(
                        """
                        INSERT INTO research_trial_events (
                            trial_fingerprint, event_type, previous_status, new_status,
                            net_cagr, net_sharpe, max_drawdown, deflated_sharpe,
                            created_at, finalization_intent_id
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                        """,
                        (
                            trial_fp,
                            "LEGACY_IMPORTED",
                            None,
                            row_status,
                            float(row["net_cagr"]),
                            float(row["net_sharpe"]),
                            float(row["max_drawdown"]),
                            float(row["deflated_sharpe"]),
                            row["created_at"],
                        ),
                    )
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    @staticmethod
    def _run_migration_preflight(conn: sqlite3.Connection) -> None:
        """
        Read-only preflight executed inside BEGIN IMMEDIATE before any DDL or backfill write.
        Never normalizes, rewrites, fabricates, or deletes historical records.
        """
        # 1. Exact Python canonical experiment_id check (Policy A: reject NULL, empty,
        #    all-whitespace including Unicode, and leading/trailing whitespace; preserve internal).
        for table_name in ("experiments", "research_trials"):
            for (exp_id,) in conn.execute(f"SELECT experiment_id FROM {table_name}").fetchall():
                cleaned = _require_nonempty_str(exp_id, f"{table_name}.experiment_id")
                if exp_id != cleaned:
                    raise ValueError(
                        f"FAIL_CLOSED: Non-canonical surrounding whitespace in "
                        f"{table_name}.experiment_id: {exp_id!r}."
                    )

        # 2. Global 1-to-1 association checks (preserving valid one-sided legacy & trial-only rows).
        dup_exp_fp = conn.execute(
            """
            SELECT trial_fingerprint, COUNT(*) AS c
            FROM experiments
            WHERE trial_fingerprint IS NOT NULL AND trial_fingerprint != ''
            GROUP BY trial_fingerprint HAVING c > 1
            """
        ).fetchall()
        if dup_exp_fp:
            raise ValueError(
                f"FAIL_CLOSED: Duplicate non-empty trial_fingerprint in experiments: "
                f"{[r['trial_fingerprint'] for r in dup_exp_fp]}."
            )

        dup_rt_exp = conn.execute(
            """
            SELECT experiment_id, COUNT(*) AS c
            FROM research_trials
            GROUP BY experiment_id HAVING c > 1
            """
        ).fetchall()
        if dup_rt_exp:
            raise ValueError(
                f"FAIL_CLOSED: Duplicate experiment_id in research_trials: "
                f"{[r['experiment_id'] for r in dup_rt_exp]}."
            )

        bad_rt_fp = conn.execute(
            """
            SELECT experiment_id, trial_fingerprint
            FROM research_trials
            WHERE trial_fingerprint IS NULL OR trial_fingerprint = ''
            """
        ).fetchall()
        if bad_rt_fp:
            raise ValueError(
                f"FAIL_CLOSED: NULL or empty trial_fingerprint in research_trials: "
                f"{[r['experiment_id'] for r in bad_rt_fp]}."
            )

        dup_rt_fp = conn.execute(
            """
            SELECT trial_fingerprint, COUNT(*) AS c
            FROM research_trials
            WHERE trial_fingerprint IS NOT NULL AND trial_fingerprint != ''
            GROUP BY trial_fingerprint HAVING c > 1
            """
        ).fetchall()
        if dup_rt_fp:
            raise ValueError(
                f"FAIL_CLOSED: Duplicate non-empty trial_fingerprint in research_trials: "
                f"{[r['trial_fingerprint'] for r in dup_rt_fp]}."
            )

        mismatch_fp_to_exp = conn.execute(
            """
            SELECT e.trial_fingerprint, e.experiment_id AS exp_id, r.experiment_id AS trial_exp_id
            FROM experiments e
            JOIN research_trials r ON r.trial_fingerprint = e.trial_fingerprint
            WHERE e.trial_fingerprint IS NOT NULL AND e.trial_fingerprint != ''
              AND e.experiment_id IS NOT r.experiment_id
            """
        ).fetchall()
        if mismatch_fp_to_exp:
            r0 = mismatch_fp_to_exp[0]
            raise ValueError(
                f"FAIL_CLOSED: Cross-table trial_fingerprint mismatch for {r0['trial_fingerprint']}: "
                f"experiments.experiment_id={r0['exp_id']!r}, research_trials.experiment_id={r0['trial_exp_id']!r}."
            )

        mismatch_exp_to_fp = conn.execute(
            """
            SELECT e.experiment_id, e.trial_fingerprint AS exp_fp, r.trial_fingerprint AS trial_fp
            FROM experiments e
            JOIN research_trials r ON r.experiment_id = e.experiment_id
            WHERE e.trial_fingerprint IS NOT NULL AND e.trial_fingerprint != ''
              AND e.trial_fingerprint IS NOT r.trial_fingerprint
            """
        ).fetchall()
        if mismatch_exp_to_fp:
            r0 = mismatch_exp_to_fp[0]
            raise ValueError(
                f"FAIL_CLOSED: Cross-table experiment_id mismatch for {r0['experiment_id']!r}: "
                f"experiments.trial_fingerprint={r0['exp_fp']!r}, "
                f"research_trials.trial_fingerprint={r0['trial_fp']!r}."
            )

        # 3. Validate all existing research_trials rows against v2 status & metric contract.
        rt_rows = conn.execute(
            "SELECT trial_fingerprint, status, net_cagr, net_sharpe, max_drawdown, deflated_sharpe "
            "FROM research_trials"
        ).fetchall()
        for row in rt_rows:
            status_val = row["status"]
            if not isinstance(status_val, str) or status_val != status_val.strip() or status_val not in PERMITTED_TRIAL_STATUSES:
                raise ValueError(
                    f"FAIL_CLOSED: Unsupported status {status_val!r} in research_trials "
                    f"for trial_fingerprint={row['trial_fingerprint']!r}."
                )
            _validate_trial_status_and_metrics(
                status_val,
                row["net_cagr"],
                row["net_sharpe"],
                row["max_drawdown"],
                row["deflated_sharpe"],
                allowed_statuses=PERMITTED_TRIAL_STATUSES,
            )

        # 4. Validate all unbackfilled legacy experiments rows before DDL or backfill.
        exp_legacy_rows = conn.execute(
            "SELECT experiment_id, status, net_cagr, net_sharpe, max_drawdown, deflated_sharpe "
            "FROM experiments WHERE trial_fingerprint IS NULL OR trial_fingerprint = ''"
        ).fetchall()
        for row in exp_legacy_rows:
            status_val = row["status"]
            if not isinstance(status_val, str) or status_val != status_val.strip():
                raise ValueError(
                    f"FAIL_CLOSED: Invalid status {status_val!r} in legacy experiments row "
                    f"experiment_id={row['experiment_id']!r}."
                )
            if status_val in PROMOTION_ONLY_EXPERIMENT_STATUSES:
                # Legitimate promotion-only row; preserved untouched in experiments and skipped by backfill.
                continue
            if status_val == "FAILED":
                raise ValueError(
                    f"FAIL_CLOSED: Legacy experiments row experiment_id={row['experiment_id']!r} "
                    "has status='FAILED'; explicit human remediation required before migration."
                )
            if status_val not in PERMITTED_TRIAL_STATUSES:
                raise ValueError(
                    f"FAIL_CLOSED: Unsupported status {status_val!r} in legacy experiments row "
                    f"experiment_id={row['experiment_id']!r}."
                )
            _validate_trial_status_and_metrics(
                status_val,
                row["net_cagr"],
                row["net_sharpe"],
                row["max_drawdown"],
                row["deflated_sharpe"],
                allowed_statuses=PERMITTED_TRIAL_STATUSES,
            )

    @staticmethod
    def _migrate_to_v2_schema(
        conn: sqlite3.Connection,
        *,
        has_v2_rt: bool,
        has_intent_col: bool,
        has_intent_idx: bool,
    ) -> None:
        """
        Atomic v2 schema migration inside an active BEGIN IMMEDIATE transaction.
        Preserves all rows bit-for-bit (typed IEEE-754 snapshot), other tables, and
        append-only event triggers.
        """
        other_objects_before = conn.execute(
            """
            SELECT type, name, tbl_name, sql
            FROM sqlite_master
            WHERE name != 'research_trials'
              AND name != ?
              AND name NOT LIKE 'sqlite_%'
            ORDER BY type ASC, name ASC
            """,
            (_FINALIZATION_INTENT_INDEX_NAME,),
        ).fetchall()
        other_master_before = [tuple(r) for r in other_objects_before]

        col_list_sql = ", ".join(_TRIAL_COLUMNS)
        rt_before_rows = conn.execute(
            f"SELECT {col_list_sql} FROM research_trials ORDER BY trial_fingerprint ASC"
        ).fetchall()
        rt_before_snap = _typed_row_snapshot(rt_before_rows, _TRIAL_COLUMNS)

        ev_base_cols = (
            "event_id",
            "trial_fingerprint",
            "event_type",
            "previous_status",
            "new_status",
            "net_cagr",
            "net_sharpe",
            "max_drawdown",
            "deflated_sharpe",
            "created_at",
        )
        ev_before_rows = conn.execute(
            f"SELECT {', '.join(ev_base_cols)} FROM research_trial_events ORDER BY event_id ASC"
        ).fetchall()
        ev_before_snap = _typed_row_snapshot(ev_before_rows, ev_base_cols)

        if not has_v2_rt:
            conn.execute("DROP TABLE IF EXISTS research_trials_new;")
            conn.execute(f"CREATE TABLE research_trials_new ({_RESEARCH_TRIALS_V2_COLUMNS_SQL});")
            conn.execute(
                f"INSERT INTO research_trials_new ({col_list_sql}) "
                f"SELECT {col_list_sql} FROM research_trials;"
            )
            rt_new_rows = conn.execute(
                f"SELECT {col_list_sql} FROM research_trials_new ORDER BY trial_fingerprint ASC"
            ).fetchall()
            if _typed_row_snapshot(rt_new_rows, _TRIAL_COLUMNS) != rt_before_snap:
                raise RuntimeError("FAIL_CLOSED: research_trials_new typed snapshot mismatch before swap.")
            conn.execute("DROP TABLE research_trials;")
            conn.execute("ALTER TABLE research_trials_new RENAME TO research_trials;")

        if not has_intent_col:
            # ALTER TABLE ADD COLUMN preserves existing rows as NULL without firing UPDATE/DELETE triggers.
            conn.execute("ALTER TABLE research_trial_events ADD COLUMN finalization_intent_id TEXT;")

        if not has_intent_idx:
            conn.execute(_FINALIZATION_INTENT_INDEX_DDL)

        # Post-migration verification before COMMIT.
        rt_after_rows = conn.execute(
            f"SELECT {col_list_sql} FROM research_trials ORDER BY trial_fingerprint ASC"
        ).fetchall()
        if _typed_row_snapshot(rt_after_rows, _TRIAL_COLUMNS) != rt_before_snap:
            raise RuntimeError("FAIL_CLOSED: research_trials typed snapshot mismatch after migration.")

        ev_after_rows = conn.execute(
            f"SELECT {', '.join(ev_base_cols)} FROM research_trial_events ORDER BY event_id ASC"
        ).fetchall()
        if _typed_row_snapshot(ev_after_rows, ev_base_cols) != ev_before_snap:
            raise RuntimeError("FAIL_CLOSED: research_trial_events snapshot mismatch after migration.")

        if not has_intent_col:
            non_null_new = conn.execute(
                "SELECT COUNT(*) AS c FROM research_trial_events WHERE finalization_intent_id IS NOT NULL"
            ).fetchone()["c"]
            if non_null_new != 0:
                raise RuntimeError("FAIL_CLOSED: Existing event rows unexpectedly received non-NULL intent IDs.")

        other_objects_after = conn.execute(
            """
            SELECT type, name, tbl_name, sql
            FROM sqlite_master
            WHERE name != 'research_trials'
              AND name != ?
              AND name NOT LIKE 'sqlite_%'
            ORDER BY type ASC, name ASC
            """,
            (_FINALIZATION_INTENT_INDEX_NAME,),
        ).fetchall()
        # Allow the expected table-DDL change when finalization_intent_id was newly added.
        if has_intent_col:
            if [tuple(r) for r in other_objects_after] != other_master_before:
                raise RuntimeError("FAIL_CLOSED: Unexpected sqlite_master change during migration.")
        else:
            before_non_ev = [tuple(r) for r in other_objects_before if r["name"] != "research_trial_events"]
            after_non_ev = [tuple(r) for r in other_objects_after if r["name"] != "research_trial_events"]
            if after_non_ev != before_non_ev:
                raise RuntimeError("FAIL_CLOSED: Unexpected sqlite_master change to non-migrated objects/triggers.")

        # Explicitly verify both append-only triggers remain intact.
        trigs = {
            r["name"]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='research_trial_events'"
            ).fetchall()
        }
        expected_trigs = {"trg_research_trial_events_no_update", "trg_research_trial_events_no_delete"}
        if not expected_trigs.issubset(trigs):
            raise RuntimeError(
                f"FAIL_CLOSED: Missing append-only triggers after migration: {sorted(expected_trigs - trigs)}."
            )

        fk_issues = conn.execute("PRAGMA foreign_key_check;").fetchall()
        if fk_issues:
            raise RuntimeError(f"FAIL_CLOSED: PRAGMA foreign_key_check failed: {fk_issues}.")

        integrity = conn.execute("PRAGMA integrity_check;").fetchall()
        if [tuple(r) for r in integrity] != [("ok",)]:
            raise RuntimeError(f"FAIL_CLOSED: PRAGMA integrity_check failed: {[tuple(r) for r in integrity]}.")

        conn.execute(f"PRAGMA user_version = {_RESEARCH_TRIALS_SCHEMA_VERSION};")

    @staticmethod
    def compute_fingerprint(
        strategy_family: str,
        params: Dict[str, Any],
        seed: int,
        data_vintage_hash: str,
    ) -> str:
        """Legacy 16-char experiment fingerprint preserved for backward compatibility."""
        payload = json.dumps(
            {
                "strategy_family": strategy_family,
                "params": params,
                "seed": int(seed),
                "data_vintage_hash": data_vintage_hash,
            },
            sort_keys=True,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    @staticmethod
    def compute_trial_fingerprint(
        *,
        strategy_family: str,
        hypothesis: str,
        params: Dict[str, Any],
        seed: int,
        data_vintage_hash: str,
        commit_hash: str,
        train_start: str,
        train_end: str,
        oos_start: str,
        oos_end: str,
        evaluation_config: Optional[Dict[str, Any]] = None,
    ) -> str:
        """Full 64-char SHA-256 trial fingerprint over all material research provenance inputs."""
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise ValueError(f"FAIL_CLOSED: seed must be an integer (got {seed!r}).")
        eval_cfg = {} if evaluation_config is None else evaluation_config
        payload = json.dumps(
            {
                "strategy_family": _require_nonempty_str(strategy_family, "strategy_family"),
                "hypothesis": _require_nonempty_str(hypothesis, "hypothesis"),
                "params": json.loads(_canonical_json_strict(params, "params")),
                "evaluation_config": json.loads(_canonical_json_strict(eval_cfg, "evaluation_config")),
                "seed": int(seed),
                "data_vintage_hash": _require_nonempty_str(data_vintage_hash, "data_vintage_hash"),
                "commit_hash": _require_nonempty_str(commit_hash, "commit_hash"),
                "train_start": _require_nonempty_str(train_start, "train_start"),
                "train_end": _require_nonempty_str(train_end, "train_end"),
                "oos_start": _require_nonempty_str(oos_start, "oos_start"),
                "oos_end": _require_nonempty_str(oos_end, "oos_end"),
            },
            sort_keys=True,
            separators=(",", ":"),
            allow_nan=False,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def _validate_and_fingerprint_exp(
        self,
        exp: ExperimentRecord,
        *,
        require_evaluation_config: bool = False,
        require_full_commit_sha: bool = False,
        verify_git_commit: bool = False,
    ) -> Tuple[str, str, str, str, str]:
        _require_nonempty_str(exp.experiment_id, "experiment_id")
        _require_nonempty_str(exp.status, "status")
        raw_commit = exp.commit_hash or get_current_commit_hash() or ""
        if verify_git_commit:
            commit = _verify_git_commit_exists(raw_commit, repo_dir=self.repo_dir)
        elif require_full_commit_sha:
            commit = _require_full_commit_sha(raw_commit)
        else:
            commit = _require_verified_commit_hash(raw_commit)
        params_json = _canonical_json_strict(exp.params, "params")
        eval_cfg = {} if exp.evaluation_config is None else exp.evaluation_config
        if require_evaluation_config:
            eval_cfg = validate_evaluation_config(eval_cfg)
        eval_cfg_json = _canonical_json_strict(eval_cfg, "evaluation_config")
        trial_fp = self.compute_trial_fingerprint(
            strategy_family=exp.strategy_family,
            hypothesis=exp.hypothesis,
            params=exp.params,
            seed=exp.seed,
            data_vintage_hash=exp.data_vintage_hash,
            commit_hash=commit,
            train_start=exp.train_start,
            train_end=exp.train_end,
            oos_start=exp.oos_start,
            oos_end=exp.oos_end,
            evaluation_config=eval_cfg,
        )
        legacy_fp = self.compute_fingerprint(exp.strategy_family, exp.params, exp.seed, exp.data_vintage_hash)
        return trial_fp, legacy_fp, commit, params_json, eval_cfg_json

    @staticmethod
    def _verify_existing_trial_association(
        conn: sqlite3.Connection,
        *,
        experiment_id: str,
        trial_fp: str,
        legacy_fp: str,
        hypothesis: str,
        strategy_family: str,
        params_json: str,
        eval_cfg_json: str,
        seed: int,
        data_vintage_hash: str,
        commit_hash: str,
        train_start: str,
        train_end: str,
        oos_start: str,
        oos_end: str,
    ) -> Optional[sqlite3.Row]:
        """
        Enforces strict 1-to-1 binding between experiment_id and trial_fingerprint
        and verifies persisted immutable provenance BEFORE treating a write as idempotent.
        Must be called inside an active BEGIN IMMEDIATE transaction.
        """
        by_exp = conn.execute(
            "SELECT trial_fingerprint FROM research_trials WHERE experiment_id = ?",
            (experiment_id,),
        ).fetchall()
        for row in by_exp:
            if row["trial_fingerprint"] != trial_fp:
                raise ValueError(
                    f"FAIL_CLOSED: experiment_id={experiment_id!r} is already bound to a different "
                    f"trial_fingerprint (existing={row['trial_fingerprint']}, new={trial_fp})."
                )

        exp_row = conn.execute(
            "SELECT trial_fingerprint FROM experiments WHERE experiment_id = ?",
            (experiment_id,),
        ).fetchone()
        if exp_row is not None and exp_row["trial_fingerprint"] and exp_row["trial_fingerprint"] != trial_fp:
            raise ValueError(
                f"FAIL_CLOSED: experiment_id={experiment_id!r} is already bound in experiments to a different "
                f"trial_fingerprint (existing={exp_row['trial_fingerprint']}, new={trial_fp})."
            )

        if trial_fp:
            exp_by_fp = conn.execute(
                "SELECT experiment_id FROM experiments WHERE trial_fingerprint = ?",
                (trial_fp,),
            ).fetchall()
            for row in exp_by_fp:
                if row["experiment_id"] != experiment_id:
                    raise ValueError(
                        f"FAIL_CLOSED: trial_fingerprint={trial_fp} is already bound in experiments under a "
                        f"different experiment_id (existing={row['experiment_id']!r}, new={experiment_id!r})."
                    )

        existing_trial = conn.execute(
            "SELECT * FROM research_trials WHERE trial_fingerprint = ?",
            (trial_fp,),
        ).fetchone()
        if existing_trial is not None:
            if existing_trial["experiment_id"] != experiment_id:
                raise ValueError(
                    f"FAIL_CLOSED: trial_fingerprint={trial_fp} is already registered under a different "
                    f"experiment_id (existing={existing_trial['experiment_id']!r}, new={experiment_id!r})."
                )
            immutable_checks = (
                ("legacy_fingerprint", legacy_fp, existing_trial["legacy_fingerprint"]),
                ("hypothesis", hypothesis, existing_trial["hypothesis"]),
                ("strategy_family", strategy_family, existing_trial["strategy_family"]),
                ("params_json", params_json, existing_trial["params_json"]),
                ("evaluation_config_json", eval_cfg_json, existing_trial["evaluation_config_json"]),
                ("seed", int(seed), int(existing_trial["seed"])),
                ("data_vintage_hash", data_vintage_hash, existing_trial["data_vintage_hash"]),
                ("commit_hash", commit_hash, existing_trial["commit_hash"]),
                ("train_start", train_start, existing_trial["train_start"]),
                ("train_end", train_end, existing_trial["train_end"]),
                ("oos_start", oos_start, existing_trial["oos_start"]),
                ("oos_end", oos_end, existing_trial["oos_end"]),
            )
            for field_name, supplied_val, stored_val in immutable_checks:
                if supplied_val != stored_val:
                    raise ValueError(
                        f"FAIL_CLOSED: Persisted immutable provenance mismatch for '{field_name}' "
                        f"on trial_fingerprint={trial_fp}: supplied={supplied_val!r}, persisted={stored_val!r}."
                    )
        return existing_trial

    def register_trial(self, exp: ExperimentRecord, *, require_evaluation_config: bool = True) -> str:
        """
        Registers a distinct trial BEFORE evaluation (idempotent on trial_fingerprint).
        Enforces initial status == 'STARTED', full 40-char commit SHA, and complete
        mandatory evaluation_config schema.
        """
        if str(exp.status).strip() != "STARTED":
            raise ValueError(
                f"FAIL_CLOSED: New trials must be registered with status='STARTED' (got {exp.status!r})."
            )
        trial_fp, legacy_fp, commit, params_json, eval_cfg_json = self._validate_and_fingerprint_exp(
            exp,
            require_evaluation_config=require_evaluation_config,
            require_full_commit_sha=True,
            verify_git_commit=True,
        )
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            existing_trial = self._verify_existing_trial_association(
                conn,
                experiment_id=exp.experiment_id.strip(),
                trial_fp=trial_fp,
                legacy_fp=legacy_fp,
                hypothesis=exp.hypothesis.strip(),
                strategy_family=exp.strategy_family.strip(),
                params_json=params_json,
                eval_cfg_json=eval_cfg_json,
                seed=int(exp.seed),
                data_vintage_hash=exp.data_vintage_hash.strip(),
                commit_hash=commit,
                train_start=exp.train_start.strip(),
                train_end=exp.train_end.strip(),
                oos_start=exp.oos_start.strip(),
                oos_end=exp.oos_end.strip(),
            )
            if existing_trial is not None and existing_trial["provenance_quality"] != "VERIFIED":
                conn.execute("ROLLBACK;")
                raise ValueError(
                    f"FAIL_CLOSED: Trial {trial_fp} already exists with provenance_quality="
                    f"{existing_trial['provenance_quality']!r}; refusing silent upgrade to 'VERIFIED'."
                )
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO research_trials (
                    trial_fingerprint, legacy_fingerprint, experiment_id, hypothesis,
                    strategy_family, params_json, evaluation_config_json, seed,
                    data_vintage_hash, commit_hash, train_start, train_end,
                    oos_start, oos_end, status, net_cagr, net_sharpe,
                    max_drawdown, deflated_sharpe, created_at, provenance_quality
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    trial_fp,
                    legacy_fp,
                    exp.experiment_id.strip(),
                    exp.hypothesis.strip(),
                    exp.strategy_family.strip(),
                    params_json,
                    eval_cfg_json,
                    int(exp.seed),
                    exp.data_vintage_hash.strip(),
                    commit,
                    exp.train_start.strip(),
                    exp.train_end.strip(),
                    exp.oos_start.strip(),
                    exp.oos_end.strip(),
                    "STARTED",
                    float(exp.net_cagr),
                    float(exp.net_sharpe),
                    float(exp.max_drawdown),
                    float(exp.deflated_sharpe),
                    exp.created_at,
                    "VERIFIED",
                ),
            )
            if cur.rowcount == 1:
                conn.execute(
                    """
                    INSERT INTO research_trial_events (
                        trial_fingerprint, event_type, previous_status, new_status,
                        net_cagr, net_sharpe, max_drawdown, deflated_sharpe, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        trial_fp,
                        "REGISTERED",
                        None,
                        "STARTED",
                        float(exp.net_cagr),
                        float(exp.net_sharpe),
                        float(exp.max_drawdown),
                        float(exp.deflated_sharpe),
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )
            conn.execute("COMMIT;")
            return trial_fp
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def finalize_trial(
        self,
        trial_fingerprint: str,
        *,
        status: str,
        net_cagr: Optional[float],
        net_sharpe: Optional[float],
        max_drawdown: Optional[float],
        deflated_sharpe: Optional[float],
        finalization_intent_id: Optional[str] = None,
    ) -> None:
        """
        Transitions a registered 'STARTED' trial to a terminal outcome status.
        - FAILED requires all four metrics to be None (SQL NULL).
        - COMPLETED, PASSED_WFA, and REJECTED require four finite non-NULL floats.
        - Optional finalization_intent_id binds the runner-owned FINALIZED event
          atomically in the same SQLite transaction (legacy callers omit -> NULL).
        - Repeated finalization is idempotent only if status, metrics, and intent ID
          match identically; any conflicting re-finalization or intent reuse fails closed.
        """
        fp = _validate_sha256_hex(trial_fingerprint, "trial_fingerprint")
        clean_status = _require_nonempty_str(status, "status")
        cagr_v, sr_v, dd_v, dsr_v = _validate_trial_status_and_metrics(
            clean_status,
            net_cagr,
            net_sharpe,
            max_drawdown,
            deflated_sharpe,
            allowed_statuses=TERMINAL_TRIAL_STATUSES,
        )
        intent_id: Optional[str] = None
        if finalization_intent_id is not None:
            intent_id = _validate_sha256_hex(finalization_intent_id, "finalization_intent_id")
        supplied_metrics = (cagr_v, sr_v, dd_v, dsr_v)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            if intent_id is not None:
                prior_intent = conn.execute(
                    """
                    SELECT trial_fingerprint, event_type, new_status,
                           net_cagr, net_sharpe, max_drawdown, deflated_sharpe
                    FROM research_trial_events
                    WHERE finalization_intent_id = ?
                    """,
                    (intent_id,),
                ).fetchone()
                if prior_intent is not None:
                    same_intent = (
                        prior_intent["trial_fingerprint"] == fp
                        and prior_intent["event_type"] == "FINALIZED"
                        and prior_intent["new_status"] == clean_status
                        and _metrics_equal(
                            clean_status,
                            (
                                prior_intent["net_cagr"],
                                prior_intent["net_sharpe"],
                                prior_intent["max_drawdown"],
                                prior_intent["deflated_sharpe"],
                            ),
                            supplied_metrics,
                        )
                    )
                    if not same_intent:
                        conn.execute("ROLLBACK;")
                        raise ValueError(
                            f"FAIL_CLOSED: finalization_intent_id={intent_id} was already used "
                            "with different trial data, status, or metrics."
                        )
            existing = conn.execute(
                "SELECT status, net_cagr, net_sharpe, max_drawdown, deflated_sharpe "
                "FROM research_trials WHERE trial_fingerprint = ?",
                (fp,),
            ).fetchone()
            if existing is None:
                conn.execute("ROLLBACK;")
                raise ValueError(f"FAIL_CLOSED: Cannot finalize unknown trial_fingerprint={fp}.")
            if existing["status"] != "STARTED":
                same = existing["status"] == clean_status and _metrics_equal(
                    clean_status,
                    (
                        existing["net_cagr"],
                        existing["net_sharpe"],
                        existing["max_drawdown"],
                        existing["deflated_sharpe"],
                    ),
                    supplied_metrics,
                )
                if same:
                    if intent_id is not None:
                        ev_rows = conn.execute(
                            "SELECT finalization_intent_id FROM research_trial_events "
                            "WHERE trial_fingerprint = ? AND event_type = 'FINALIZED' "
                            "ORDER BY event_id ASC",
                            (fp,),
                        ).fetchall()
                        if len(ev_rows) != 1 or ev_rows[0]["finalization_intent_id"] != intent_id:
                            conn.execute("ROLLBACK;")
                            raise ValueError(
                                f"FAIL_CLOSED: Trial {fp} is already finalized with a different or "
                                f"missing finalization_intent_id (expected {intent_id})."
                            )
                    conn.execute("COMMIT;")
                    return
                conn.execute("ROLLBACK;")
                raise ValueError(
                    f"FAIL_CLOSED: Trial {fp} is already finalized with status={existing['status']!r}; "
                    f"refusing conflicting re-finalization to {clean_status!r}."
                )
            conn.execute(
                """
                UPDATE research_trials
                SET status = ?, net_cagr = ?, net_sharpe = ?, max_drawdown = ?, deflated_sharpe = ?
                WHERE trial_fingerprint = ?
                """,
                (clean_status, cagr_v, sr_v, dd_v, dsr_v, fp),
            )
            conn.execute(
                """
                INSERT INTO research_trial_events (
                    trial_fingerprint, event_type, previous_status, new_status,
                    net_cagr, net_sharpe, max_drawdown, deflated_sharpe,
                    created_at, finalization_intent_id
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fp,
                    "FINALIZED",
                    existing["status"],
                    clean_status,
                    cagr_v,
                    sr_v,
                    dd_v,
                    dsr_v,
                    datetime.now(timezone.utc).isoformat(),
                    intent_id,
                ),
            )
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def recover_finalization_state(
        self,
        trial_fingerprint: str,
        *,
        expected_intent_id: str,
        expected_status: str,
        expected_metrics: Tuple[Optional[float], Optional[float], Optional[float], Optional[float]],
    ) -> str:
        """
        Read-only recovery classifier distinguishing:
        - 'COMMITTED_RUNNER_OWNED': terminal row + single FINALIZED event with exact intent_id,
          status, and metrics.
        - 'PENDING_STARTED': trial is still STARTED with zero FINALIZED events (never auto-converts
          ambiguous STARTED trials to FAILED).
        Raises ValueError('FAIL_CLOSED: ...') on external finalization, missing/mismatched intent,
        duplicate FINALIZED events, or metric/status mismatch.
        """
        fp = _validate_sha256_hex(trial_fingerprint, "trial_fingerprint")
        intent_id = _validate_sha256_hex(expected_intent_id, "expected_intent_id")
        clean_status = _require_nonempty_str(expected_status, "expected_status")
        norm_expected = _validate_trial_status_and_metrics(
            clean_status,
            expected_metrics[0],
            expected_metrics[1],
            expected_metrics[2],
            expected_metrics[3],
            allowed_statuses=TERMINAL_TRIAL_STATUSES,
        )
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT status, net_cagr, net_sharpe, max_drawdown, deflated_sharpe "
                "FROM research_trials WHERE trial_fingerprint = ?",
                (fp,),
            ).fetchone()
            if row is None:
                raise ValueError(f"FAIL_CLOSED: Unknown trial_fingerprint={fp} during recovery.")
            fin_events = conn.execute(
                "SELECT event_id, new_status, net_cagr, net_sharpe, max_drawdown, "
                "deflated_sharpe, finalization_intent_id "
                "FROM research_trial_events WHERE trial_fingerprint = ? AND event_type = 'FINALIZED' "
                "ORDER BY event_id ASC",
                (fp,),
            ).fetchall()
            if row["status"] == "STARTED":
                if fin_events:
                    raise ValueError(
                        f"FAIL_CLOSED: Trial {fp} is STARTED yet has {len(fin_events)} FINALIZED event(s)."
                    )
                return "PENDING_STARTED"
            if len(fin_events) != 1:
                raise ValueError(
                    f"FAIL_CLOSED: Expected exactly 1 FINALIZED event for {fp}, found {len(fin_events)}."
                )
            ev = fin_events[0]
            if ev["finalization_intent_id"] != intent_id:
                raise ValueError(
                    f"FAIL_CLOSED: External or mismatched finalization detected for {fp} "
                    f"(persisted intent={ev['finalization_intent_id']!r}, expected={intent_id!r})."
                )
            row_metrics = (row["net_cagr"], row["net_sharpe"], row["max_drawdown"], row["deflated_sharpe"])
            ev_metrics = (ev["net_cagr"], ev["net_sharpe"], ev["max_drawdown"], ev["deflated_sharpe"])
            if (
                row["status"] != clean_status
                or ev["new_status"] != clean_status
                or not _metrics_equal(clean_status, row_metrics, norm_expected)
                or not _metrics_equal(clean_status, ev_metrics, norm_expected)
            ):
                raise ValueError(f"FAIL_CLOSED: Finalized row/event state mismatch for {fp}.")
            return "COMMITTED_RUNNER_OWNED"
        finally:
            conn.close()

    def update_experiment_outcome(
        self,
        experiment_id: str,
        *,
        status: Optional[str] = None,
        net_cagr: Optional[float] = None,
        net_sharpe: Optional[float] = None,
        max_drawdown: Optional[float] = None,
        deflated_sharpe: Optional[float] = None,
        approved_by: Optional[str] = None,
    ) -> None:
        """
        Updates mutable outcome/approval metadata on `experiments` without
        rewriting immutable trial provenance in `research_trials`.
        """
        exp_id = _require_nonempty_str(experiment_id, "experiment_id")
        updates: List[str] = []
        values: List[Any] = []
        if status is not None:
            updates.append("status = ?")
            values.append(_require_nonempty_str(status, "status"))
        if net_cagr is not None:
            updates.append("net_cagr = ?")
            values.append(_require_finite_float(net_cagr, "net_cagr"))
        if net_sharpe is not None:
            updates.append("net_sharpe = ?")
            values.append(_require_finite_float(net_sharpe, "net_sharpe"))
        if max_drawdown is not None:
            updates.append("max_drawdown = ?")
            values.append(_require_finite_float(max_drawdown, "max_drawdown"))
        if deflated_sharpe is not None:
            updates.append("deflated_sharpe = ?")
            values.append(_require_finite_float(deflated_sharpe, "deflated_sharpe"))
        if approved_by is not None:
            updates.append("approved_by = ?")
            values.append(_require_nonempty_str(approved_by, "approved_by"))
        if not updates:
            return
        values.append(exp_id)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            cur = conn.execute(
                f"UPDATE experiments SET {', '.join(updates)} WHERE experiment_id = ?",
                tuple(values),
            )
            if cur.rowcount != 1:
                conn.execute("ROLLBACK;")
                raise ValueError(f"FAIL_CLOSED: Cannot update unknown experiment_id={exp_id!r}.")
            conn.execute("COMMIT;")
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def get_trial(self, trial_fingerprint: str) -> Optional[Dict[str, Any]]:
        fp = _validate_sha256_hex(trial_fingerprint, "trial_fingerprint")
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM research_trials WHERE trial_fingerprint = ?", (fp,)).fetchone()
            return dict(row) if row is not None else None
        finally:
            conn.close()

    def record_trial(self, exp: ExperimentRecord) -> str:
        """Append-only recording of a distinct research trial (including REJECTED trials)."""
        clean_status = _require_nonempty_str(exp.status, "status")
        cagr_v, sr_v, dd_v, dsr_v = _validate_trial_status_and_metrics(
            clean_status,
            exp.net_cagr,
            exp.net_sharpe,
            exp.max_drawdown,
            exp.deflated_sharpe,
            allowed_statuses=PERMITTED_TRIAL_STATUSES,
        )
        trial_fp, legacy_fp, commit, params_json, eval_cfg_json = self._validate_and_fingerprint_exp(exp)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            self._verify_existing_trial_association(
                conn,
                experiment_id=exp.experiment_id.strip(),
                trial_fp=trial_fp,
                legacy_fp=legacy_fp,
                hypothesis=exp.hypothesis.strip(),
                strategy_family=exp.strategy_family.strip(),
                params_json=params_json,
                eval_cfg_json=eval_cfg_json,
                seed=int(exp.seed),
                data_vintage_hash=exp.data_vintage_hash.strip(),
                commit_hash=commit,
                train_start=exp.train_start.strip(),
                train_end=exp.train_end.strip(),
                oos_start=exp.oos_start.strip(),
                oos_end=exp.oos_end.strip(),
            )
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO research_trials (
                    trial_fingerprint, legacy_fingerprint, experiment_id, hypothesis,
                    strategy_family, params_json, evaluation_config_json, seed,
                    data_vintage_hash, commit_hash, train_start, train_end,
                    oos_start, oos_end, status, net_cagr, net_sharpe,
                    max_drawdown, deflated_sharpe, created_at, provenance_quality
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'LEGACY_UNVERIFIED')
                """,
                (
                    trial_fp,
                    legacy_fp,
                    exp.experiment_id.strip(),
                    exp.hypothesis.strip(),
                    exp.strategy_family.strip(),
                    params_json,
                    eval_cfg_json,
                    int(exp.seed),
                    exp.data_vintage_hash.strip(),
                    commit,
                    exp.train_start.strip(),
                    exp.train_end.strip(),
                    exp.oos_start.strip(),
                    exp.oos_end.strip(),
                    clean_status,
                    cagr_v,
                    sr_v,
                    dd_v,
                    dsr_v,
                    exp.created_at,
                ),
            )
            if cur.rowcount == 1:
                conn.execute(
                    """
                    INSERT INTO research_trial_events (
                        trial_fingerprint, event_type, previous_status, new_status,
                        net_cagr, net_sharpe, max_drawdown, deflated_sharpe,
                        created_at, finalization_intent_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        trial_fp,
                        "LEGACY_IMPORTED",
                        None,
                        clean_status,
                        cagr_v,
                        sr_v,
                        dd_v,
                        dsr_v,
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )
            conn.execute("COMMIT;")
            return trial_fp
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def record(self, exp: ExperimentRecord) -> str:
        clean_status = _require_nonempty_str(exp.status, "status")
        cagr_v, sr_v, dd_v, dsr_v = _validate_trial_status_and_metrics(
            clean_status,
            exp.net_cagr,
            exp.net_sharpe,
            exp.max_drawdown,
            exp.deflated_sharpe,
            allowed_statuses=PERMITTED_TRIAL_STATUSES,
        )
        trial_fp, legacy_fp, commit, params_json, eval_cfg_json = self._validate_and_fingerprint_exp(exp)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            existing = conn.execute(
                "SELECT trial_fingerprint, fingerprint FROM experiments WHERE experiment_id = ?",
                (exp.experiment_id.strip(),),
            ).fetchone()
            if existing is not None:
                existing_tfp = existing["trial_fingerprint"]
                if existing_tfp and existing_tfp != trial_fp:
                    conn.execute("ROLLBACK;")
                    raise ValueError(
                        f"FAIL_CLOSED: Cannot overwrite experiment_id={exp.experiment_id!r} with a different "
                        f"trial fingerprint (existing={existing_tfp}, new={trial_fp})."
                    )
            self._verify_existing_trial_association(
                conn,
                experiment_id=exp.experiment_id.strip(),
                trial_fp=trial_fp,
                legacy_fp=legacy_fp,
                hypothesis=exp.hypothesis.strip(),
                strategy_family=exp.strategy_family.strip(),
                params_json=params_json,
                eval_cfg_json=eval_cfg_json,
                seed=int(exp.seed),
                data_vintage_hash=exp.data_vintage_hash.strip(),
                commit_hash=commit,
                train_start=exp.train_start.strip(),
                train_end=exp.train_end.strip(),
                oos_start=exp.oos_start.strip(),
                oos_end=exp.oos_end.strip(),
            )
            # Always append to immutable research_trials ledger (idempotent on trial_fingerprint).
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO research_trials (
                    trial_fingerprint, legacy_fingerprint, experiment_id, hypothesis,
                    strategy_family, params_json, evaluation_config_json, seed,
                    data_vintage_hash, commit_hash, train_start, train_end,
                    oos_start, oos_end, status, net_cagr, net_sharpe,
                    max_drawdown, deflated_sharpe, created_at, provenance_quality
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'LEGACY_UNVERIFIED')
                """,
                (
                    trial_fp,
                    legacy_fp,
                    exp.experiment_id.strip(),
                    exp.hypothesis.strip(),
                    exp.strategy_family.strip(),
                    params_json,
                    eval_cfg_json,
                    int(exp.seed),
                    exp.data_vintage_hash.strip(),
                    commit,
                    exp.train_start.strip(),
                    exp.train_end.strip(),
                    exp.oos_start.strip(),
                    exp.oos_end.strip(),
                    clean_status,
                    cagr_v,
                    sr_v,
                    dd_v,
                    dsr_v,
                    exp.created_at,
                ),
            )
            if cur.rowcount == 1:
                conn.execute(
                    """
                    INSERT INTO research_trial_events (
                        trial_fingerprint, event_type, previous_status, new_status,
                        net_cagr, net_sharpe, max_drawdown, deflated_sharpe,
                        created_at, finalization_intent_id
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                    """,
                    (
                        trial_fp,
                        "LEGACY_IMPORTED",
                        None,
                        clean_status,
                        cagr_v,
                        sr_v,
                        dd_v,
                        dsr_v,
                        datetime.now(timezone.utc).isoformat(),
                    ),
                )
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO experiments (
                        experiment_id, fingerprint, trial_fingerprint, hypothesis, strategy_family,
                        params_json, seed, data_vintage_hash, train_start, train_end, oos_start,
                        oos_end, net_cagr, net_sharpe, max_drawdown, deflated_sharpe, status,
                        commit_hash, approved_by, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        exp.experiment_id.strip(),
                        legacy_fp,
                        trial_fp,
                        exp.hypothesis.strip(),
                        exp.strategy_family.strip(),
                        params_json,
                        int(exp.seed),
                        exp.data_vintage_hash.strip(),
                        exp.train_start.strip(),
                        exp.train_end.strip(),
                        exp.oos_start.strip(),
                        exp.oos_end.strip(),
                        float(exp.net_cagr),
                        float(exp.net_sharpe),
                        float(exp.max_drawdown),
                        float(exp.deflated_sharpe),
                        exp.status.strip(),
                        commit,
                        exp.approved_by,
                        exp.created_at,
                    ),
                )
            conn.execute("COMMIT;")
            return legacy_fp
        except Exception:
            try:
                conn.execute("ROLLBACK;")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    def unique_trial_count(self) -> int:
        """Authoritative count of distinct research trials (including REJECTED and LEGACY_UNVERIFIED trials)."""
        conn = self._connect()
        try:
            return int(conn.execute("SELECT COUNT(*) AS c FROM research_trials").fetchone()["c"])
        finally:
            conn.close()

    def verified_trial_count(self) -> int:
        """Count of distinct research trials with verified provenance (excludes LEGACY_UNVERIFIED)."""
        conn = self._connect()
        try:
            return int(
                conn.execute(
                    "SELECT COUNT(*) AS c FROM research_trials WHERE provenance_quality = 'VERIFIED'"
                ).fetchone()["c"]
            )
        finally:
            conn.close()

    def list_trial_events(self, trial_fingerprint: Optional[str] = None) -> List[Dict[str, Any]]:
        conn = self._connect()
        try:
            if trial_fingerprint is not None:
                fp = _validate_sha256_hex(trial_fingerprint, "trial_fingerprint")
                rows = conn.execute(
                    "SELECT * FROM research_trial_events WHERE trial_fingerprint = ? ORDER BY event_id ASC",
                    (fp,),
                ).fetchall()
            else:
                rows = conn.execute("SELECT * FROM research_trial_events ORDER BY event_id ASC").fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def has_trial(self, trial_fingerprint: str) -> bool:
        fp = _validate_sha256_hex(trial_fingerprint, "trial_fingerprint")
        conn = self._connect()
        try:
            row = conn.execute(
                "SELECT 1 FROM research_trials WHERE trial_fingerprint = ?", (fp,)
            ).fetchone()
            return row is not None
        finally:
            conn.close()

    def list_trials(self) -> List[Dict[str, Any]]:
        conn = self._connect()
        try:
            rows = conn.execute("SELECT * FROM research_trials ORDER BY created_at ASC, trial_fingerprint ASC").fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()

    def total_trials(self) -> int:
        """Returns the authoritative unique-trial count from the append-only trial ledger."""
        return self.unique_trial_count()

    def get(self, experiment_id: str) -> Optional[Dict[str, Any]]:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM experiments WHERE experiment_id = ?", (experiment_id,)).fetchone()
            return dict(row) if row is not None else None
        finally:
            conn.close()

    def get_promotion(self, promotion_id: str) -> Optional[Dict[str, Any]]:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM promotions WHERE promotion_id = ?", (promotion_id,)).fetchone()
            return dict(row) if row is not None else None
        finally:
            conn.close()

    def get_promotion_by_token(self, token_id: str) -> Optional[Dict[str, Any]]:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM promotions WHERE token_id = ?", (token_id,)).fetchone()
            return dict(row) if row is not None else None
        finally:
            conn.close()

    def _update_promotion_state(
        self,
        promotion_id: str,
        state: str,
        last_error: Optional[str] = None,
    ) -> None:
        now_iso = datetime.now(timezone.utc).isoformat()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            cur = conn.execute(
                "UPDATE promotions SET state = ?, last_error = ?, updated_at = ? WHERE promotion_id = ?",
                (state, last_error, now_iso, promotion_id),
            )
            if cur.rowcount != 1:
                conn.execute("ROLLBACK;")
                raise RuntimeError(
                    f"FAIL_CLOSED: Promotion state update affected {cur.rowcount} rows "
                    f"(expected 1) for promotion_id={promotion_id}."
                )
            conn.execute("COMMIT;")
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Task 8: Purged Walk-Forward & Out-of-Sample Validation (Holdout Guard)
# ---------------------------------------------------------------------------

class PurgedWalkForwardValidator:
    """
    Splits a return/price series into purged Train/OOS windows and enforces
    a strict locked holdout period (default: most recent 2 years untouched).
    """

    def __init__(
        self,
        holdout_start: pd.Timestamp,
        embargo_days: int = 5,
        label_horizon_bars: int = 1,
        feature_lookback_bars: int = 0,
    ):
        self.holdout_start = pd.Timestamp(holdout_start)
        if int(embargo_days) < 0 or int(label_horizon_bars) < 0 or int(feature_lookback_bars) < 0:
            raise ValueError(
                f"FAIL_CLOSED: embargo_days ({embargo_days}), label_horizon_bars ({label_horizon_bars}), "
                f"and feature_lookback_bars ({feature_lookback_bars}) must be >= 0."
            )
        self.embargo_days = int(embargo_days)
        self.label_horizon_bars = int(label_horizon_bars)
        self.feature_lookback_bars = int(feature_lookback_bars)

    def generate_splits(
        self,
        index: pd.DatetimeIndex,
        train_bars: int = 252,
        oos_bars: int = 63,
    ) -> List[Tuple[pd.DatetimeIndex, pd.DatetimeIndex]]:
        if not isinstance(index, pd.DatetimeIndex) or len(index) == 0:
            raise ValueError("FAIL_CLOSED: index must be a non-empty DatetimeIndex.")
        if index.has_duplicates:
            raise ValueError("FAIL_CLOSED: index contains duplicate timestamps.")
        if not index.is_monotonic_increasing:
            raise ValueError("FAIL_CLOSED: index must be strictly chronologically ordered.")
        if int(train_bars) <= 0 or int(oos_bars) <= 0:
            raise ValueError("FAIL_CLOSED: train_bars and oos_bars must be positive.")
        eligible = index[index < self.holdout_start]
        purge_gap = self.label_horizon_bars + self.embargo_days
        effective_train_bars = max(int(train_bars), self.feature_lookback_bars)
        if len(eligible) < effective_train_bars + purge_gap + oos_bars:
            raise ValueError("FAIL_CLOSED: Insufficient pre-holdout bars for purged walk-forward validation.")
        splits: List[Tuple[pd.DatetimeIndex, pd.DatetimeIndex]] = []
        pos = effective_train_bars
        while pos + purge_gap + oos_bars <= len(eligible):
            train_idx = eligible[:pos]
            oos_start_pos = pos + purge_gap
            oos_idx = eligible[oos_start_pos : oos_start_pos + oos_bars]
            if oos_idx.max() >= self.holdout_start:
                raise RuntimeError("FAIL_CLOSED: OOS split overlapped locked holdout window.")
            splits.append((train_idx, oos_idx))
            pos += oos_bars
        return splits

    def assert_not_holdout(self, window_end: pd.Timestamp) -> None:
        if pd.Timestamp(window_end) >= self.holdout_start:
            raise RuntimeError(
                f"FAIL_CLOSED: Attempted to touch locked holdout window (>= {self.holdout_start.date()})."
            )

    def run_walk_forward_backtest(
        self,
        index: pd.DatetimeIndex,
        param_grid: List[Dict[str, Any]],
        evaluate_window_fn: Callable[[pd.DatetimeIndex, Dict[str, Any]], pd.Series],
        train_bars: int = 252,
        oos_bars: int = 63,
    ) -> Dict[str, Any]:
        """
        Complete Train-window parameter selection and strict Out-of-Sample evaluation loop.
        Returns concatenated pure-OOS returns and per-window parameter selections.
        """
        if not param_grid:
            raise ValueError("FAIL_CLOSED: param_grid cannot be empty.")
        splits = self.generate_splits(index, train_bars=train_bars, oos_bars=oos_bars)
        oos_segments: List[pd.Series] = []
        windows: List[Dict[str, Any]] = []

        for w_idx, (tr_idx, oos_idx) in enumerate(splits, start=1):
            self.assert_not_holdout(oos_idx.max())
            if tr_idx.max() >= oos_idx.min():
                raise RuntimeError("FAIL_CLOSED: Train window leaked into OOS window.")
            best_params = None
            best_train_sharpe = -float("inf")
            for params in param_grid:
                tr_rets = evaluate_window_fn(tr_idx, params).dropna().astype(float)
                if tr_rets.index.has_duplicates:
                    raise RuntimeError("FAIL_CLOSED: Train evaluation returned duplicate timestamps.")
                if len(tr_rets) > 0 and (not tr_rets.index.isin(tr_idx).all() or tr_rets.index.max() > tr_idx.max()):
                    raise RuntimeError("FAIL_CLOSED: Train evaluation accessed timestamps outside train window.")
                std = float(tr_rets.std()) if len(tr_rets) > 1 else 0.0
                sr = float((tr_rets.mean() / std) * math.sqrt(252.0)) if std > 1e-9 else -float("inf")
                if sr > best_train_sharpe:
                    best_train_sharpe = sr
                    best_params = params

            if best_params is None:
                raise RuntimeError(f"FAIL_CLOSED: No valid parameter set on train window {w_idx}.")
            oos_rets = evaluate_window_fn(oos_idx, best_params).dropna().astype(float)
            if oos_rets.index.has_duplicates:
                raise RuntimeError(f"FAIL_CLOSED: Duplicate timestamps in OOS window {w_idx}.")
            if not oos_rets.index.equals(oos_idx):
                raise RuntimeError(f"FAIL_CLOSED: Incomplete or mismatched OOS coverage in window {w_idx}.")
            if oos_rets.index.max() >= self.holdout_start:
                raise RuntimeError("FAIL_CLOSED: OOS evaluation leaked into holdout.")
            oos_segments.append(oos_rets)
            windows.append(
                {
                    "window": w_idx,
                    "train_start": str(tr_idx.min().date()),
                    "train_end": str(tr_idx.max().date()),
                    "oos_start": str(oos_idx.min().date()),
                    "oos_end": str(oos_idx.max().date()),
                    "selected_params": best_params,
                    "train_sharpe": round(best_train_sharpe, 4),
                }
            )

        combined_oos = pd.concat(oos_segments).sort_index()
        if combined_oos.index.has_duplicates:
            raise RuntimeError("FAIL_CLOSED: Overlapping OOS timestamps across walk-forward windows.")
        return {"oos_returns": combined_oos, "windows": windows}


# ---------------------------------------------------------------------------
# Task 9: Preserve Current Strategies as Benchmarks
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class BenchmarkSpec:
    name: str
    sleeve: str
    baseline_cagr: float
    baseline_sharpe: float
    baseline_max_dd: float
    description: str


BENCHMARK_SUITE: Dict[str, BenchmarkSpec] = {
    "ETF_AND_GOLD": BenchmarkSpec(
        name="ETF_AND_GOLD",
        sleeve="INDIA_CORE",
        baseline_cagr=0.1515,
        baseline_sharpe=0.75,
        baseline_max_dd=-0.2559,
        description="Static 25% Gold / 25% Nasdaq100 / 15% Nifty50 / 15% Midcap150 / 20% 10Y Gilt",
    ),
    "BOND_AND_CASH": BenchmarkSpec(
        name="BOND_AND_CASH",
        sleeve="INDIA_RESERVE",
        baseline_cagr=0.058,
        baseline_sharpe=1.50,
        baseline_max_dd=-0.015,
        description="LIQUIDBEES + LTGILTBEES reserve sleeve with CRO duration scaling",
    ),
    "NSE_S2": BenchmarkSpec(
        name="NSE_S2",
        sleeve="INDIA_SHADOW",
        baseline_cagr=0.0556,
        baseline_sharpe=0.58,
        baseline_max_dd=-0.2043,
        description="NSE cash equity momentum/quality shadow pod",
    ),
    "US_QC_LONG6": BenchmarkSpec(
        name="US_QC_LONG6",
        sleeve="US_PAPER",
        baseline_cagr=0.105,
        baseline_sharpe=0.23,
        baseline_max_dd=-0.32,
        description="US quality-momentum low-volatility rotation on Alpaca paper",
    ),
}


def compare_against_benchmark(
    candidate_cagr: float,
    candidate_sharpe: float,
    candidate_max_dd: float,
    benchmark_name: str,
) -> Tuple[bool, str]:
    """Checks whether a challenger improves on (or diversifies with better risk-adjusted profile than) the benchmark."""
    if benchmark_name not in BENCHMARK_SUITE:
        return False, f"UNKNOWN_BENCHMARK_{benchmark_name}"
    bm = BENCHMARK_SUITE[benchmark_name]
    if candidate_sharpe <= bm.baseline_sharpe:
        return False, f"SHARPE_BELOW_BENCHMARK ({candidate_sharpe:.2f} <= {bm.baseline_sharpe:.2f})"
    if candidate_max_dd < bm.baseline_max_dd:
        return False, f"DRAWDOWN_WORSE_THAN_BENCHMARK ({candidate_max_dd:.2%} < {bm.baseline_max_dd:.2%})"
    return True, f"BEATS_{benchmark_name}_SHARPE_{candidate_sharpe:.2f}_DD_{candidate_max_dd:.2%}"


# ---------------------------------------------------------------------------
# Task 10: Established Strategy Families (6 Families)
# ---------------------------------------------------------------------------

class DonchianBreakoutStrategy(StrategyInterface):
    """Family 3: Breakout strategy using N-day high/low channel with inverse-vol sizing."""

    def __init__(self, entry_window: int = 20, exit_window: int = 10):
        self.entry_window = int(entry_window)
        self.exit_window = int(exit_window)

    def evaluate_allocations(
        self,
        current_date: pd.Timestamp,
        market_data: Dict[str, pd.DataFrame],
        portfolio_state: Dict[str, Any],
    ) -> Dict[str, float]:
        active: List[str] = []
        for sym, df in market_data.items():
            hist = df[df.index <= current_date]
            if len(hist) < max(self.entry_window, self.exit_window) + 1:
                continue
            close = float(hist["Close"].iloc[-1])
            prior_high = float(hist["High"].iloc[-(self.entry_window + 1) : -1].max())
            prior_low = float(hist["Low"].iloc[-(self.exit_window + 1) : -1].min())
            held = portfolio_state.get("positions", {}).get(sym, {}).get("shares", 0) > 0
            if close > prior_high or (held and close >= prior_low):
                active.append(sym)
        if not active:
            return {}
        w = round(1.0 / len(active), 6)
        return {sym: w for sym in active}

    def get_risk_status(self, portfolio_state: Dict[str, Any]) -> Dict[str, Any]:
        return {"strategy": "DonchianBreakout", "entry_window": self.entry_window, "exit_window": self.exit_window}


class VolatilityTargetingOverlay(StrategyInterface):
    """Family 5: Volatility targeting strategy scaling gross exposure to `target_vol`."""

    def __init__(self, target_vol: float = 0.12, lookback: int = 20, max_leverage: float = 1.0):
        self.target_vol = float(target_vol)
        self.lookback = int(lookback)
        self.max_leverage = float(max_leverage)

    def evaluate_allocations(
        self,
        current_date: pd.Timestamp,
        market_data: Dict[str, pd.DataFrame],
        portfolio_state: Dict[str, Any],
    ) -> Dict[str, float]:
        weights: Dict[str, float] = {}
        vols: Dict[str, float] = {}
        for sym, df in market_data.items():
            hist = df[df.index <= current_date]
            if len(hist) < self.lookback + 1:
                continue
            rets = hist["Close"].pct_change().dropna().iloc[-self.lookback :]
            ann_vol = float(rets.std() * math.sqrt(252.0))
            if ann_vol > 1e-6:
                vols[sym] = ann_vol
        if not vols:
            return {}
        n = len(vols)
        for sym, v in vols.items():
            raw_w = (self.target_vol / v) / n
            weights[sym] = round(min(self.max_leverage / n, raw_w), 6)
        total = sum(weights.values())
        if total > self.max_leverage and total > 0:
            scale = self.max_leverage / total
            weights = {k: round(v * scale, 6) for k, v in weights.items()}
        return weights

    def get_risk_status(self, portfolio_state: Dict[str, Any]) -> Dict[str, Any]:
        return {"strategy": "VolatilityTargetingOverlay", "target_vol": self.target_vol}


class MacroRiskParityAllocation(StrategyInterface):
    """Family 6: Macro & cross-asset inverse-volatility risk parity across equities, gold, and bonds."""

    def __init__(self, lookback: int = 60):
        self.lookback = int(lookback)

    def evaluate_allocations(
        self,
        current_date: pd.Timestamp,
        market_data: Dict[str, pd.DataFrame],
        portfolio_state: Dict[str, Any],
    ) -> Dict[str, float]:
        inv_vols: Dict[str, float] = {}
        for sym, df in market_data.items():
            hist = df[df.index <= current_date]
            if len(hist) < self.lookback + 1:
                continue
            rets = hist["Close"].pct_change().dropna().iloc[-self.lookback :]
            vol = float(rets.std() * math.sqrt(252.0))
            if vol > 1e-6:
                inv_vols[sym] = 1.0 / vol
        total = sum(inv_vols.values())
        if total <= 0:
            return {}
        return {sym: round(iv / total, 6) for sym, iv in inv_vols.items()}

    def get_risk_status(self, portfolio_state: Dict[str, Any]) -> Dict[str, Any]:
        return {"strategy": "MacroRiskParityAllocation", "lookback": self.lookback}


STRATEGY_FAMILY_CATALOG: Dict[str, str] = {
    "trend_momentum": "trading_system.app.strategies.library.m001_momentum_6m.M001Momentum6M",
    "mean_reversion": "trading_system.app.strategies.library.mr001_rsi_bollinger.MR001RSIBollinger",
    "breakout": "trading_system.app.research.research_lab.DonchianBreakoutStrategy",
    "relative_value_pairs": "trading_system.app.strategies.library.stat_arb_pairs.StatArbPairsStrategy",
    "volatility_risk_premia": "trading_system.app.research.research_lab.VolatilityTargetingOverlay",
    "macro_asset_allocation": "trading_system.app.research.research_lab.MacroRiskParityAllocation",
}


# ---------------------------------------------------------------------------
# Task 11: Net Performance & Robustness Evaluator
# ---------------------------------------------------------------------------

@dataclass
class RobustnessReport:
    net_cagr: float
    net_sharpe: float
    net_sortino: float
    max_drawdown: float
    stressed_cagr: float
    mc_5th_pct_dd: float
    deflated_sharpe: float
    passed: bool
    reasons: List[str] = field(default_factory=list)
    mc_block_sensitivity: Dict[int, float] = field(default_factory=dict)
    effective_trial_count: int = 1
    is_authoritative_dsr: bool = False


def compute_deflated_sharpe_ratio(daily_returns: pd.Series, trial_count: int = 1) -> float:
    """
    Bailey & López de Prado (2014) Deflated Sharpe Ratio (DSR):
    Computes probability that the observed Sharpe exceeds the expected maximum
    false-discovery Sharpe SR_0 across `trial_count` independent trials, accounting
    for sample skewness and excess kurtosis.
    """
    rets = daily_returns.dropna().astype(float)
    n = len(rets)
    if n < 10:
        return 0.0
    std = float(rets.std())
    if std <= 1e-12:
        return 0.0
    sr_obs = float(rets.mean() / std)  # per-period Sharpe

    skew = float(rets.skew()) if n > 2 else 0.0
    kurt = float(rets.kurt()) + 3.0 if n > 3 else 3.0  # pandas .kurt() is excess kurtosis; Pearson = +3
    if not (math.isfinite(skew) and math.isfinite(kurt)):
        skew, kurt = 0.0, 3.0

    # Expected maximum Sharpe under null across M trials (Euler-Mascheroni ~ 0.5772)
    m = max(1, int(trial_count))
    if m == 1:
        sr_0 = 0.0
    else:
        from statistics import NormalDist
        emc = 0.5772156649
        nd = NormalDist()
        z1 = nd.inv_cdf(1.0 - 1.0 / m)
        z2 = nd.inv_cdf(1.0 - 1.0 / (m * math.e))
        # Daily null variance scaling (~ 1 / sqrt(n))
        sr_0 = ((1.0 - emc) * z1 + emc * z2) / math.sqrt(n)

    denom_sq = 1.0 - skew * sr_obs + ((kurt - 1.0) / 4.0) * (sr_obs ** 2)
    if denom_sq <= 1e-12:
        return 0.0
    z_stat = ((sr_obs - sr_0) * math.sqrt(max(1, n - 1))) / math.sqrt(denom_sq)
    return float(0.5 * (1.0 + math.erf(z_stat / math.sqrt(2.0))))


def evaluate_net_robustness(
    daily_returns: pd.Series,
    annual_turnover: float = 1.0,
    cost_bps_one_way: float = 15.0,
    trial_count: int = 1,
    registry: Optional[ExperimentRegistry] = None,
    current_trial_fingerprint: Optional[str] = None,
    trial_provenance: Optional[ExperimentRecord] = None,
    mc_paths: int = 500,
    block_size: int = 10,
    block_sizes: Optional[Tuple[int, ...]] = None,
    order_costs: Optional[pd.Series] = None,
    seed: int = 42,
    slippage_stress_multiplier: float = 1.5,
    require_authoritative: bool = False,
) -> RobustnessReport:
    """
    Evaluates net-of-cost performance (failing closed on incomplete `order_costs`),
    slippage stress, Bailey-López de Prado Deflated Sharpe Ratio (strictly bound to
    a registered trial and persisted provenance in `registry` when provided), and
    block-length sensitivity Monte Carlo.

    Standalone calls (`registry=None`) always return `is_authoritative_dsr=False`
    so exploratory calculations cannot be mistaken for authoritative approval results.
    """
    slip_mult = _require_finite_float(slippage_stress_multiplier, "slippage_stress_multiplier")
    if slip_mult < 1.0:
        raise ValueError(f"FAIL_CLOSED: slippage_stress_multiplier must be >= 1.0 (got {slip_mult!r}).")

    if require_authoritative and registry is None:
        raise ValueError(
            "FAIL_CLOSED: Authoritative DSR evaluation requires a persisted ExperimentRegistry."
        )

    is_authoritative = registry is not None
    registry_trials = 0
    if registry is not None:
        if current_trial_fingerprint is None:
            raise ValueError(
                "FAIL_CLOSED: current_trial_fingerprint is required when registry is provided."
            )
        if trial_provenance is None:
            raise ValueError(
                "FAIL_CLOSED: trial_provenance is required when registry is provided."
            )
        current_trial_fingerprint = _validate_sha256_hex(current_trial_fingerprint, "current_trial_fingerprint")
        prov_commit = _verify_git_commit_exists(
            trial_provenance.commit_hash or get_current_commit_hash() or "",
            repo_dir=getattr(registry, "repo_dir", None),
        )
        prov_eval_cfg = validate_evaluation_config(trial_provenance.evaluation_config)
        prov_params_json = _canonical_json_strict(trial_provenance.params, "params")
        prov_eval_cfg_json = _canonical_json_strict(prov_eval_cfg, "evaluation_config")

        expected_fp = ExperimentRegistry.compute_trial_fingerprint(
            strategy_family=trial_provenance.strategy_family,
            hypothesis=trial_provenance.hypothesis,
            params=trial_provenance.params,
            seed=trial_provenance.seed,
            data_vintage_hash=trial_provenance.data_vintage_hash,
            commit_hash=prov_commit,
            train_start=trial_provenance.train_start,
            train_end=trial_provenance.train_end,
            oos_start=trial_provenance.oos_start,
            oos_end=trial_provenance.oos_end,
            evaluation_config=prov_eval_cfg,
        )
        if expected_fp != current_trial_fingerprint:
            raise ValueError(
                f"FAIL_CLOSED: Supplied trial_fingerprint ({current_trial_fingerprint}) does not match "
                f"trial_provenance fingerprint ({expected_fp})."
            )

        # Verify the trial is already persisted and compare provenance field-by-field against DB.
        trial_row = registry.get_trial(current_trial_fingerprint)
        if trial_row is None:
            raise ValueError(
                f"FAIL_CLOSED: Trial {current_trial_fingerprint} is not registered in ExperimentRegistry. "
                "Call registry.register_trial() before DSR evaluation."
            )
        if str(trial_row.get("provenance_quality")) != "VERIFIED":
            raise ValueError(
                f"FAIL_CLOSED: Trial {current_trial_fingerprint} has provenance_quality="
                f"{trial_row.get('provenance_quality')!r}; only 'VERIFIED' trials may be used "
                "for authoritative DSR evaluation."
            )
        persisted_checks = (
            ("strategy_family", trial_provenance.strategy_family.strip(), trial_row["strategy_family"]),
            ("hypothesis", trial_provenance.hypothesis.strip(), trial_row["hypothesis"]),
            ("params_json", prov_params_json, trial_row["params_json"]),
            ("evaluation_config_json", prov_eval_cfg_json, trial_row["evaluation_config_json"]),
            ("seed", int(trial_provenance.seed), int(trial_row["seed"])),
            ("data_vintage_hash", trial_provenance.data_vintage_hash.strip(), trial_row["data_vintage_hash"]),
            ("commit_hash", prov_commit, trial_row["commit_hash"]),
            ("train_start", trial_provenance.train_start.strip(), trial_row["train_start"]),
            ("train_end", trial_provenance.train_end.strip(), trial_row["train_end"]),
            ("oos_start", trial_provenance.oos_start.strip(), trial_row["oos_start"]),
            ("oos_end", trial_provenance.oos_end.strip(), trial_row["oos_end"]),
        )
        for field_name, supplied_val, stored_val in persisted_checks:
            if supplied_val != stored_val:
                raise ValueError(
                    f"FAIL_CLOSED: Provenance mismatch against persisted trial record for '{field_name}': "
                    f"supplied={supplied_val!r}, persisted={stored_val!r}."
                )

        # Compare EVERY actual evaluation setting and order_costs provenance against registered config.
        persisted_cfg = validate_evaluation_config(json.loads(trial_row["evaluation_config_json"]))
        actual_numeric = (
            ("annual_turnover", float(annual_turnover)),
            ("cost_bps_one_way", float(cost_bps_one_way)),
            ("slippage_stress_multiplier", float(slip_mult)),
            ("mc_paths", float(mc_paths)),
            ("block_size", float(block_size)),
            ("seed", float(seed)),
        )
        for key, actual_val in actual_numeric:
            if not math.isclose(float(persisted_cfg[key]), actual_val, rel_tol=0.0, abs_tol=1e-9):
                raise ValueError(
                    f"FAIL_CLOSED: Evaluation setting mismatch for '{key}': "
                    f"registered={persisted_cfg[key]!r}, actual={actual_val!r}."
                )
        actual_block_sizes = list(block_sizes) if block_sizes is not None else None
        if persisted_cfg["block_sizes"] != actual_block_sizes:
            raise ValueError(
                f"FAIL_CLOSED: Evaluation setting mismatch for 'block_sizes': "
                f"registered={persisted_cfg['block_sizes']!r}, actual={actual_block_sizes!r}."
            )
        actual_oc_hash = compute_order_costs_sha256(order_costs)
        if persisted_cfg["order_costs_sha256"] != actual_oc_hash:
            raise ValueError(
                f"FAIL_CLOSED: order_costs provenance mismatch: "
                f"registered={persisted_cfg['order_costs_sha256']!r}, actual={actual_oc_hash!r}."
            )

        # Let registry access errors propagate (never silently fall back to a smaller count).
        registry_trials = registry.unique_trial_count()
        if registry_trials < 1:
            raise RuntimeError("FAIL_CLOSED: Registered trial present yet unique_trial_count() < 1.")

    eff_trials = max(1, int(trial_count), registry_trials)

    rets = daily_returns.dropna().astype(float)
    if len(rets) < 60:
        return RobustnessReport(
            0.0, 0.0, 0.0, -1.0, 0.0, -1.0, 0.0, False, ["INSUFFICIENT_SAMPLE"],
            effective_trial_count=eff_trials, is_authoritative_dsr=is_authoritative,
        )

    if order_costs is not None:
        aligned_costs = order_costs.reindex(rets.index)
        if aligned_costs.isna().any() or not np.isfinite(aligned_costs.to_numpy(dtype=float)).all():
            raise ValueError("FAIL_CLOSED: order_costs contains missing or non-finite values for return dates.")
        aligned_costs = aligned_costs.astype(float)
        net_rets = rets - aligned_costs
        stressed_rets = rets - (aligned_costs * slip_mult)
    else:
        daily_cost = (annual_turnover * 2.0 * (cost_bps_one_way / 10000.0)) / 252.0
        net_rets = rets - daily_cost
        stressed_rets = rets - (daily_cost * slip_mult)

    n_years = len(net_rets) / 252.0
    cum = float((1.0 + net_rets).prod())
    net_cagr = (cum ** (1.0 / n_years) - 1.0) if cum > 0 and n_years > 0 else -1.0

    cum_stress = float((1.0 + stressed_rets).prod())
    stressed_cagr = (cum_stress ** (1.0 / n_years) - 1.0) if cum_stress > 0 and n_years > 0 else -1.0

    std = float(net_rets.std())
    net_sharpe = float((net_rets.mean() / std) * math.sqrt(252.0)) if std > 1e-9 else 0.0

    down = net_rets[net_rets < 0]
    down_std = float(down.std()) if len(down) > 1 else std
    net_sortino = float((net_rets.mean() / down_std) * math.sqrt(252.0)) if down_std > 1e-9 else 0.0

    equity = (1.0 + net_rets).cumprod()
    dd_series = (equity / equity.cummax()) - 1.0
    max_dd = float(dd_series.min())

    dsr = compute_deflated_sharpe_ratio(net_rets, trial_count=eff_trials)

    # Moving-block bootstrap with block-length sensitivity
    rng = np.random.default_rng(seed)
    arr = net_rets.to_numpy()
    n_obs = len(arr)
    candidate_blocks = block_sizes if block_sizes is not None else (max(2, block_size // 2), block_size, block_size * 2)
    sensitivity: Dict[int, float] = {}
    for bs in candidate_blocks:
        b_len = max(2, min(int(bs), n_obs))
        n_blocks = max(1, math.ceil(n_obs / b_len))
        mc_dds: List[float] = []
        for _ in range(mc_paths):
            starts = rng.integers(0, n_obs - b_len + 1, size=n_blocks)
            sample = np.concatenate([arr[s : s + b_len] for s in starts])[:n_obs]
            eq = np.cumprod(1.0 + sample)
            peak = np.maximum.accumulate(eq)
            mc_dds.append(float(np.min((eq / peak) - 1.0)))
        sensitivity[int(bs)] = round(float(np.percentile(mc_dds, 5)), 4)
    mc_5th_dd = min(sensitivity.values())

    reasons: List[str] = []
    if net_sharpe < 0.5:
        reasons.append(f"LOW_NET_SHARPE ({net_sharpe:.2f} < 0.50)")
    if max_dd < -0.25:
        reasons.append(f"MAX_DD_BREACH ({max_dd:.2%} < -25%)")
    if mc_5th_dd < -0.35:
        reasons.append(f"MC_5TH_DD_BREACH ({mc_5th_dd:.2%} < -35%)")
    if stressed_cagr <= 0.0:
        reasons.append(f"STRESSED_CAGR_NON_POSITIVE ({stressed_cagr:.2%})")

    return RobustnessReport(
        net_cagr=round(net_cagr, 4),
        net_sharpe=round(net_sharpe, 4),
        net_sortino=round(net_sortino, 4),
        max_drawdown=round(max_dd, 4),
        stressed_cagr=round(stressed_cagr, 4),
        mc_5th_pct_dd=round(mc_5th_dd, 4),
        deflated_sharpe=round(dsr, 4),
        passed=len(reasons) == 0,
        reasons=reasons,
        mc_block_sensitivity=sensitivity,
        effective_trial_count=eff_trials,
        is_authoritative_dsr=is_authoritative,
    )


# ---------------------------------------------------------------------------
# Task 12: Paper-Test Candidate Promotion Pipeline
# ---------------------------------------------------------------------------

PROMOTION_EVIDENCE_SCHEMA_VERSION = 1


def build_promotion_evidence(
    exp: Dict[str, Any],
    robustness: RobustnessReport,
    benchmark_name: str,
) -> Dict[str, Any]:
    """
    Versioned canonical validation evidence schema (v1) bound into approval tokens.
    Covers experiment provenance, all material robustness metrics, and benchmark inputs.
    """
    if benchmark_name not in BENCHMARK_SUITE:
        raise ValueError(f"FAIL_CLOSED: Unknown benchmark_name={benchmark_name!r}.")
    bm = BENCHMARK_SUITE[benchmark_name]
    mc_sens = {
        str(k): round(float(v), 6)
        for k, v in sorted((robustness.mc_block_sensitivity or {}).items(), key=lambda kv: int(kv[0]))
    }
    return {
        "schema_version": PROMOTION_EVIDENCE_SCHEMA_VERSION,
        "experiment_id": str(exp["experiment_id"]),
        "experiment_fingerprint": str(exp["fingerprint"]),
        "strategy_family": str(exp["strategy_family"]),
        "seed": int(exp["seed"]),
        "data_vintage_hash": str(exp["data_vintage_hash"]),
        "commit_hash": str(exp["commit_hash"]),
        "train_start": str(exp["train_start"]),
        "train_end": str(exp["train_end"]),
        "oos_start": str(exp["oos_start"]),
        "oos_end": str(exp["oos_end"]),
        "benchmark_name": str(bm.name),
        "benchmark_baseline_cagr": round(float(bm.baseline_cagr), 6),
        "benchmark_baseline_sharpe": round(float(bm.baseline_sharpe), 6),
        "benchmark_baseline_max_dd": round(float(bm.baseline_max_dd), 6),
        "net_cagr": round(float(robustness.net_cagr), 6),
        "net_sharpe": round(float(robustness.net_sharpe), 6),
        "net_sortino": round(float(robustness.net_sortino), 6),
        "max_drawdown": round(float(robustness.max_drawdown), 6),
        "deflated_sharpe": round(float(robustness.deflated_sharpe), 6),
        "stressed_cagr": round(float(robustness.stressed_cagr), 6),
        "mc_5th_pct_dd": round(float(robustness.mc_5th_pct_dd), 6),
        "mc_block_sensitivity": mc_sens,
    }


def _verify_signal_promoted_for_token(
    signal_registry: Any,
    signal_id: str,
    signal_version: str,
    token_id: str,
    approver_id: str,
    *,
    requester_id: str,
    signal_fingerprint: str,
    experiment_id: str,
    evidence_hash: str,
) -> bool:
    expected_scope = f"{signal_id}@{signal_version}:paper"
    consumed = signal_registry.get_consumed_token(token_id)
    if consumed is None:
        return False
    for claim_name, expected_val in (
        ("token_id", token_id),
        ("approver_id", approver_id),
        ("requester_id", requester_id),
        ("scope", expected_scope),
        ("signal_fingerprint", signal_fingerprint),
        ("experiment_id", experiment_id),
        ("evidence_hash", evidence_hash),
    ):
        actual_val = consumed.get(claim_name)
        if actual_val is None or not str(actual_val).strip():
            raise PermissionError(
                f"FAIL_CLOSED: Consumed token {token_id!r} missing required immutable claim {claim_name!r}."
            )
        if str(actual_val).strip() != str(expected_val).strip():
            raise PermissionError(
                f"FAIL_CLOSED: Consumed token {token_id!r} {claim_name} mismatch "
                f"(consumed={actual_val!r}, promotion={expected_val!r})."
            )
    # Cryptographically reverify the reconstructed signed approval envelope at as_of=used_at.
    signal_registry.verify_consumed_token_envelope(
        token_id=token_id,
        signal_id=signal_id,
        version=signal_version,
        target_stage="paper",
        requester_id=requester_id,
        signal_fingerprint=signal_fingerprint,
        experiment_id=experiment_id,
        evidence_hash=evidence_hash,
    )
    sig_row = signal_registry.get(signal_id, signal_version)
    if sig_row is None or str(sig_row.get("stage")) != "paper":
        raise RuntimeError(
            f"FAIL_CLOSED: Token {token_id!r} consumed but signal {signal_id}@{signal_version} is not in 'paper' stage."
        )
    if str(sig_row.get("fingerprint") or "").strip() != str(signal_fingerprint).strip():
        raise PermissionError(
            f"FAIL_CLOSED: Persisted signal_fingerprint mismatch for {signal_id}@{signal_version}."
        )
    return True


def reconcile_promotion(
    registry: ExperimentRegistry,
    signal_registry: Any,
    promotion_id: str,
) -> Tuple[bool, str]:
    """
    Idempotently reconciles an interrupted or FAILED_RECOVERABLE promotion using
    persisted intent and SignalRegistry's authoritative consumed-token state.
    Never consumes a second approval token.
    """
    prom = registry.get_promotion(promotion_id)
    if prom is None:
        return False, f"FAIL_CLOSED: Unknown promotion_id={promotion_id}"

    exp_id = str(prom["experiment_id"])
    sig_id = str(prom["signal_id"])
    sig_ver = str(prom["signal_version"])
    token_id = str(prom["token_id"])
    approver_id = str(prom["approver_id"])
    state = str(prom["state"])

    prom_fp = str(prom.get("signal_fingerprint") or "").strip()
    prom_ev_hash = str(prom.get("evidence_hash") or "").strip()
    prom_requester = str(prom.get("requester_id") or "").strip()
    if not prom_fp or not prom_ev_hash or not prom_requester:
        msg = "FAIL_CLOSED: Promotion record missing required signal_fingerprint, evidence_hash, or requester_id."
        registry._update_promotion_state(promotion_id, "FAILED_RECOVERABLE", msg)
        return False, msg

    sig_check = signal_registry.get(sig_id, sig_ver)
    if sig_check is None:
        msg = f"FAIL_CLOSED: Signal {sig_id}@{sig_ver} missing during reconciliation."
        registry._update_promotion_state(promotion_id, "FAILED_RECOVERABLE", msg)
        return False, msg
    if str(sig_check.get("fingerprint") or "").strip() != prom_fp:
        msg = f"FAIL_CLOSED: Persisted signal_fingerprint mismatch for {sig_id}@{sig_ver}."
        registry._update_promotion_state(promotion_id, "FAILED_RECOVERABLE", msg)
        return False, msg

    try:
        sig_done = _verify_signal_promoted_for_token(
            signal_registry,
            sig_id,
            sig_ver,
            token_id,
            approver_id,
            requester_id=prom_requester,
            signal_fingerprint=prom_fp,
            experiment_id=exp_id,
            evidence_hash=prom_ev_hash,
        )
    except Exception as exc:
        registry._update_promotion_state(promotion_id, "FAILED_RECOVERABLE", str(exc))
        return False, f"FAIL_CLOSED: Reconciliation failed: {exc}"

    if not sig_done:
        msg = "FAIL_CLOSED: Approval token was not consumed in SignalRegistry; retry with original valid approval token."
        registry._update_promotion_state(promotion_id, "FAILED_RECOVERABLE", msg)
        return False, msg

    if state in ("PENDING", "FAILED_RECOVERABLE"):
        registry._update_promotion_state(promotion_id, "SIGNAL_PROMOTED", None)

    exp = registry.get(exp_id)
    if exp is None:
        msg = f"FAIL_CLOSED: Experiment {exp_id} missing during reconciliation."
        registry._update_promotion_state(promotion_id, "FAILED_RECOVERABLE", msg)
        return False, msg
    if str(exp.get("experiment_id") or "") != exp_id:
        msg = f"FAIL_CLOSED: Experiment identity mismatch for {exp_id}."
        registry._update_promotion_state(promotion_id, "FAILED_RECOVERABLE", msg)
        return False, msg

    if exp.get("status") in ("PASSED_WFA", "PAPER_SHADOW"):
        try:
            conn = registry._connect()
            try:
                conn.execute("BEGIN IMMEDIATE;")
                cur_exp = conn.execute(
                    "SELECT status, approved_by FROM experiments WHERE experiment_id = ?",
                    (exp_id,),
                ).fetchone()
                if cur_exp is None:
                    conn.execute("ROLLBACK;")
                    raise RuntimeError(f"FAIL_CLOSED: Experiment {exp_id} missing during reconciliation.")
                if cur_exp["status"] == "PASSED_WFA":
                    cur = conn.execute(
                        "UPDATE experiments SET status = 'PAPER_SHADOW', approved_by = ? WHERE experiment_id = ? AND status = 'PASSED_WFA'",
                        (approver_id, exp_id),
                    )
                    if cur.rowcount != 1:
                        conn.execute("ROLLBACK;")
                        raise RuntimeError(f"FAIL_CLOSED: Experiment update affected {cur.rowcount} rows (expected 1).")
                    did_update = True
                elif cur_exp["status"] == "PAPER_SHADOW" and str(cur_exp["approved_by"] or "") == approver_id:
                    did_update = False
                else:
                    conn.execute("ROLLBACK;")
                    raise RuntimeError(
                        f"FAIL_CLOSED: Conflicting experiment state status={cur_exp['status']!r}, "
                        f"approved_by={cur_exp['approved_by']!r}."
                    )
                conn.execute("COMMIT;")
            finally:
                conn.close()
            if did_update:
                registry._update_promotion_state(promotion_id, "EXPERIMENT_PROMOTED", None)
        except Exception as exc:
            registry._update_promotion_state(promotion_id, "FAILED_RECOVERABLE", str(exc))
            return False, f"FAIL_CLOSED: Experiment update failed during reconciliation: {exc}"
    else:
        msg = f"FAIL_CLOSED: Conflicting experiment state status={exp.get('status')!r}, approved_by={exp.get('approved_by')!r}."
        registry._update_promotion_state(promotion_id, "FAILED_RECOVERABLE", msg)
        return False, msg

    # Final consistency verification before reporting COMPLETED
    exp_final = registry.get(exp_id)
    sig_final = signal_registry.get(sig_id, sig_ver)
    if (
        exp_final is None
        or sig_final is None
        or exp_final.get("status") != "PAPER_SHADOW"
        or str(exp_final.get("approved_by") or "") != approver_id
        or sig_final.get("stage") != "paper"
        or str(sig_final.get("fingerprint") or "").strip() != prom_fp
    ):
        msg = "FAIL_CLOSED: Final cross-registry consistency check failed."
        registry._update_promotion_state(promotion_id, "FAILED_RECOVERABLE", msg)
        return False, msg

    try:
        registry._update_promotion_state(promotion_id, "COMPLETED", None)
    except Exception as exc:
        return False, f"FAIL_CLOSED: Finalization failed (promotion_id={promotion_id}): {exc}"
    return True, f"PROMOTED_TO_PAPER_SHADOW (RECONCILED, promotion_id={promotion_id}, approved_by={approver_id})"


def promote_candidate_to_paper_shadow(
    registry: ExperimentRegistry,
    experiment_id: str,
    robustness: RobustnessReport,
    benchmark_name: str,
    approved_by: Optional[str] = None,
    authorized_approvers: Optional[set] = None,
    *,
    signal_registry: Optional[Any] = None,
    signal_id: Optional[str] = None,
    version: Optional[str] = None,
    requester_identity: Optional[str] = None,
    approval_token: Optional[Any] = None,
    as_of: Optional[datetime] = None,
) -> Tuple[bool, str]:
    """
    Durable, recoverable, idempotent promotion protocol:
      PENDING -> SIGNAL_PROMOTED -> EXPERIMENT_PROMOTED -> COMPLETED
      (with FAILED_RECOVERABLE on any mid-flight interruption).

    Bare-string `approved_by` / `authorized_approvers` arguments are NOT accepted
    as authentication and always fail closed.
    """
    from trading_system.app.research.signal_registry import compute_evidence_hash

    if signal_registry is None or not signal_id or not version or not requester_identity or approval_token is None:
        return (
            False,
            "FAIL_CLOSED: SignalRegistry, signal_id, version, requester_identity JWT, and signed "
            "approval_token bound to fingerprint/experiment_id/evidence_hash are required for paper promotion.",
        )
    if not robustness.passed:
        return False, f"REJECTED_ROBUSTNESS: {'; '.join(robustness.reasons)}"
    if not getattr(robustness, "is_authoritative_dsr", False):
        return (
            False,
            "FAIL_CLOSED: Authoritative registry-backed DSR evidence (is_authoritative_dsr=True) "
            "is required before promotion to PAPER_SHADOW.",
        )

    beats, bm_msg = compare_against_benchmark(
        robustness.net_cagr, robustness.net_sharpe, robustness.max_drawdown, benchmark_name
    )
    if not beats:
        return False, f"REJECTED_BENCHMARK: {bm_msg}"

    exp = registry.get(experiment_id)
    if exp is None:
        return False, f"FAIL_CLOSED: Unknown experiment_id={experiment_id}"
    for k in ("net_cagr", "net_sharpe", "max_drawdown"):
        val = exp.get(k)
        if val is None or not math.isfinite(float(val)):
            return False, f"FAIL_CLOSED: Experiment {experiment_id} has invalid stored metric {k}={val}."

    sig_existing = signal_registry.get(signal_id, version)
    if sig_existing is None:
        return False, f"FAIL_CLOSED: Unknown signal {signal_id}@{version}."

    evidence = build_promotion_evidence(exp, robustness, benchmark_name)
    ev_hash = compute_evidence_hash(evidence)

    # Pre-verify identity, signature, scope, and evidence binding without consuming the token yet.
    try:
        requester, persisted_fp = signal_registry.verify_transition_authorization(
            signal_id=signal_id,
            version=version,
            target_stage="paper",
            requester_identity=requester_identity,
            approval_token=approval_token,
            validation_metrics=evidence,
            as_of=as_of,
            experiment_id=experiment_id,
            require_evidence_binding=True,
        )
    except Exception as exc:
        return False, f"FAIL_CLOSED: SignalRegistry promotion denied: {exc}"

    token_id = str(approval_token.token_id).strip()
    approver = str(approval_token.approver_id).strip()
    now_iso = datetime.now(timezone.utc).isoformat()

    # Check/create durable write-ahead promotion intent inside BEGIN IMMEDIATE.
    existing_prom = registry.get_promotion_by_token(token_id)
    if existing_prom is not None:
        # Enforce strict intent identity on retry; reject token reuse against different parameters.
        for field_name, expected_val in (
            ("experiment_id", experiment_id),
            ("signal_id", signal_id),
            ("signal_version", version),
            ("signal_fingerprint", persisted_fp),
            ("evidence_hash", ev_hash),
            ("approver_id", approver),
            ("requester_id", requester),
        ):
            if str(existing_prom.get(field_name) or "") != str(expected_val):
                return False, f"FAIL_CLOSED: Approval token replay/mismatch on {field_name}."
        promotion_id = str(existing_prom["promotion_id"])
        if existing_prom["state"] == "COMPLETED":
            sig_check = signal_registry.get(signal_id, version)
            try:
                consumed_ok = _verify_signal_promoted_for_token(
                    signal_registry,
                    signal_id,
                    version,
                    token_id,
                    approver,
                    requester_id=requester,
                    signal_fingerprint=persisted_fp,
                    experiment_id=experiment_id,
                    evidence_hash=ev_hash,
                )
            except Exception as exc:
                return False, f"FAIL_CLOSED: Completed promotion integrity check failed: {exc}"
            if (
                consumed_ok
                and exp.get("status") == "PAPER_SHADOW"
                and str(exp.get("approved_by") or "") == approver
                and sig_check is not None
                and sig_check.get("stage") == "paper"
            ):
                return True, f"PROMOTED_TO_PAPER_SHADOW (IDEMPOTENT_ALREADY_COMPLETED, promotion_id={promotion_id})"
            return reconcile_promotion(registry, signal_registry, promotion_id)
        # Check whether the original single-use token was already consumed in SignalRegistry.
        try:
            sig_already = _verify_signal_promoted_for_token(
                signal_registry,
                signal_id,
                version,
                token_id,
                approver,
                requester_id=requester,
                signal_fingerprint=persisted_fp,
                experiment_id=experiment_id,
                evidence_hash=ev_hash,
            )
        except Exception as exc:
            registry._update_promotion_state(promotion_id, "FAILED_RECOVERABLE", str(exc))
            return False, f"FAIL_CLOSED: SignalRegistry reconciliation check failed: {exc}"
        if sig_already:
            return reconcile_promotion(registry, signal_registry, promotion_id)
        # Unconsumed original token: safely resume Step A using this exact pre-verified token.
        try:
            signal_registry.transition_stage(
                signal_id=signal_id,
                version=version,
                target_stage="paper",
                requester_identity=requester_identity,
                approval_token=approval_token,
                validation_metrics=evidence,
                experiment_id=experiment_id,
                require_evidence_binding=True,
                reason=f"PROMOTE_TO_PAPER_SHADOW:{experiment_id}",
                as_of=as_of,
            )
            registry._update_promotion_state(promotion_id, "SIGNAL_PROMOTED", None)
        except Exception as exc:
            registry._update_promotion_state(promotion_id, "FAILED_RECOVERABLE", str(exc))
            return False, f"FAIL_CLOSED: SignalRegistry transition retry failed (promotion_id={promotion_id}): {exc}"
        ok_rec, rec_msg = reconcile_promotion(registry, signal_registry, promotion_id)
        if not ok_rec:
            return False, rec_msg
        return True, f"PROMOTED_TO_PAPER_SHADOW ({bm_msg}, RECOVERED_PRE_TRANSITION, approved_by={approver}, signal={signal_id}@{version}, promotion_id={promotion_id})"

    if exp.get("status") != "PASSED_WFA":
        return False, f"FAIL_CLOSED: Experiment {experiment_id} status={exp.get('status')} is not PASSED_WFA."

    promotion_id = hashlib.sha256(f"{experiment_id}:{signal_id}:{version}:{token_id}".encode("utf-8")).hexdigest()[:24]
    conn = registry._connect()
    try:
        conn.execute("BEGIN IMMEDIATE;")
        conflict = conn.execute(
            "SELECT promotion_id, state FROM promotions WHERE experiment_id = ? AND state != 'COMPLETED'",
            (experiment_id,),
        ).fetchone()
        if conflict is not None:
            conn.execute("ROLLBACK;")
            return (
                False,
                f"FAIL_CLOSED: Conflicting active promotion {conflict['promotion_id']} (state={conflict['state']}) "
                f"exists for experiment {experiment_id}.",
            )
        conn.execute(
            """
            INSERT INTO promotions (
                promotion_id, experiment_id, signal_id, signal_version, signal_fingerprint,
                evidence_hash, token_id, approver_id, requester_id, benchmark_name,
                state, last_error, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'PENDING', NULL, ?, ?);
            """,
            (
                promotion_id, experiment_id, signal_id, version, persisted_fp,
                ev_hash, token_id, approver, requester, benchmark_name, now_iso, now_iso,
            ),
        )
        conn.execute("COMMIT;")
    except sqlite3.IntegrityError as exc:
        try:
            conn.execute("ROLLBACK;")
        except Exception:
            pass
        return False, f"FAIL_CLOSED: Concurrent promotion conflict: {exc}"
    finally:
        conn.close()

    # Step A: Commit SignalRegistry transition (consumes single-use token atomically).
    try:
        sig_already = _verify_signal_promoted_for_token(
            signal_registry,
            signal_id,
            version,
            token_id,
            approver,
            requester_id=requester,
            signal_fingerprint=persisted_fp,
            experiment_id=experiment_id,
            evidence_hash=ev_hash,
        )
        if not sig_already:
            signal_registry.transition_stage(
                signal_id=signal_id,
                version=version,
                target_stage="paper",
                requester_identity=requester_identity,
                approval_token=approval_token,
                validation_metrics=evidence,
                experiment_id=experiment_id,
                require_evidence_binding=True,
                reason=f"PROMOTE_TO_PAPER_SHADOW:{experiment_id}",
                as_of=as_of,
            )
        registry._update_promotion_state(promotion_id, "SIGNAL_PROMOTED", None)
    except Exception as exc:
        registry._update_promotion_state(promotion_id, "FAILED_RECOVERABLE", str(exc))
        return False, f"FAIL_CLOSED: SignalRegistry transition failed (promotion_id={promotion_id}): {exc}"

    # Step B & C: Update ExperimentRegistry and verify final cross-registry consistency.
    ok_rec, rec_msg = reconcile_promotion(registry, signal_registry, promotion_id)
    if not ok_rec:
        return False, rec_msg
    return True, f"PROMOTED_TO_PAPER_SHADOW ({bm_msg}, approved_by={approver}, signal={signal_id}@{version}, promotion_id={promotion_id})"
