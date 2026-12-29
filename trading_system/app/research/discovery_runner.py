"""
Discovery Runner — Stage A: Immutable Contracts & Pure Bounded Helpers
=======================================================================
Defines validated, immutable research-discovery specifications, deterministic
bounded parameter-grid expansion (with pre-materialization cardinality checks),
full-fingerprint experiment identity, canonical spec hashing, pre-holdout data
slicing, and cost-evidence labeling.

Stage A strictly EXCLUDES:
- Registration loops and ExperimentRegistry mutations
- Evaluation / WFA / backtester execution
- DSR computation
- Run-manifest persistence, restart recovery, and file/DB locks
- Ranking and promotion
- Broker, live execution, bot-runner, and CRO imports
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal, Inexact, InvalidOperation, Rounded, localcontext
import hashlib
import itertools
import json
import math
from typing import Any, Dict, List, Optional, Tuple

import pandas as pd

from trading_system.app.research.research_lab import (
    BENCHMARK_SUITE,
    ExperimentRegistry,
    STRATEGY_FAMILY_CATALOG,
    TERMINAL_TRIAL_STATUSES,
    validate_evaluation_config,
)

SUPPORTED_MARKETS = frozenset({"US", "INDIA"})
MARKET_BENCHMARK_SLEEVE_PREFIX: Dict[str, str] = {
    "US": "US_",
    "INDIA": "INDIA_",
}
SUPPORTED_PURGE_UNITS = frozenset({"trading_bars"})
COST_EVIDENCE_STATIC = "STATIC_SCHEDULE_ESTIMATE"
COST_EVIDENCE_DECLARED_SERIES = "DECLARED_ORDER_COST_SERIES"
SUPPORTED_COST_EVIDENCE_KINDS = frozenset({COST_EVIDENCE_STATIC, COST_EVIDENCE_DECLARED_SERIES})

# Hard bounds sized generously for quantitative research parameters (lookbacks,
# weights, thresholds, bps, multipliers) while preventing memory/CPU exhaustion
# from adversarial Decimal exponents or multi-thousand-digit coefficients.
_DECIMAL_PRECISION = 50
_MAX_DECIMAL_DIGITS = 64
_MAX_INT_ABS_EXCLUSIVE = 10 ** _MAX_DECIMAL_DIGITS
_MAX_ABS_DECIMAL_EXPONENT = 40
_MAX_DECIMAL_PRECISION = 160
_MAX_DECIMAL_EXPONENT_SPAN = 30


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"FAIL_CLOSED: Non-standard JSON constant is forbidden: {token!r}.")


def _require_nonempty_str(value: Any, label: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"FAIL_CLOSED: {label} must be a non-empty string (got {value!r}).")
    return value.strip()


def _require_sha256_hex(value: Any, label: str) -> str:
    if not isinstance(value, str) or len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        raise ValueError(
            f"FAIL_CLOSED: {label} must be a full 64-char lowercase hex SHA-256 string (got {value!r})."
        )
    return value


def _require_full_commit_sha(value: Any) -> str:
    if not isinstance(value, str) or len(value) != 40 or any(c not in "0123456789abcdef" for c in value):
        raise ValueError(
            f"FAIL_CLOSED: commit_hash must be a full 40-char lowercase hex Git SHA (got {value!r})."
        )
    return value


def _require_finite_number(value: Any, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"FAIL_CLOSED: {label} must be a finite number (got {value!r}).")
    try:
        f = float(value)
    except OverflowError as exc:
        raise ValueError(
            f"FAIL_CLOSED: {label} overflows finite float representation (got {value!r})."
        ) from exc
    if not math.isfinite(f):
        raise ValueError(f"FAIL_CLOSED: {label} must be a finite number (got {value!r}).")
    return f


def _validate_decimal_bounds(d: Decimal, label: str) -> Decimal:
    """Enforces explicit coefficient-digit and exponent magnitude bounds."""
    if not d.is_finite():
        raise ValueError(f"FAIL_CLOSED: {label} must be finite (got {d!r}).")
    tup = d.as_tuple()
    if len(tup.digits) > _MAX_DECIMAL_DIGITS:
        raise ValueError(
            f"FAIL_CLOSED: {label} coefficient length ({len(tup.digits)}) exceeds "
            f"maximum allowed {_MAX_DECIMAL_DIGITS} digits."
        )
    if not isinstance(tup.exponent, int) or abs(tup.exponent) > _MAX_ABS_DECIMAL_EXPONENT:
        raise ValueError(
            f"FAIL_CLOSED: {label} exponent ({tup.exponent!r}) exceeds maximum allowed "
            f"magnitude {_MAX_ABS_DECIMAL_EXPONENT}."
        )
    return d


def _exact_decimal_prec(*values: Decimal) -> int:
    for v in values:
        _validate_decimal_bounds(v, "Decimal operand")
    max_digits = max((len(v.as_tuple().digits) for v in values), default=1)
    max_exp_span = max((abs(v.as_tuple().exponent) for v in values), default=0)
    needed = max(_DECIMAL_PRECISION, max_digits + max_exp_span + 32)
    if needed > _MAX_DECIMAL_PRECISION:
        raise ValueError(
            f"FAIL_CLOSED: Requested Decimal precision ({needed}) exceeds hard limit {_MAX_DECIMAL_PRECISION}."
        )
    return needed


def _require_finite_decimal(value: Any, label: str) -> Decimal:
    """
    Converts int/float/Decimal to an exact finite Decimal WITHOUT calling
    Decimal.normalize() under an uncontrolled context. Rejects bool, non-finite,
    and out-of-bounds coefficient/exponent inputs.
    """
    if isinstance(value, bool):
        raise ValueError(f"FAIL_CLOSED: {label} must be a finite numeric value (got bool {value!r}).")
    try:
        if isinstance(value, Decimal):
            d = value
        elif isinstance(value, int):
            d = Decimal(value)
        elif isinstance(value, float):
            if not math.isfinite(value):
                raise ValueError(f"FAIL_CLOSED: {label} must be finite (got {value!r}).")
            d = Decimal(str(value))
        else:
            raise ValueError(
                f"FAIL_CLOSED: {label} must be int, float, or Decimal (got {type(value).__name__})."
            )
    except InvalidOperation as exc:
        raise ValueError(f"FAIL_CLOSED: Invalid decimal value for {label}: {value!r}.") from exc
    _validate_decimal_bounds(d, label)
    if d == 0:
        return Decimal(0)
    return d


def _decimal_to_canonical_scalar(d: Decimal, *, as_int: bool = False) -> Any:
    """
    Canonical JSON-compatible numeric representation preserving exact Decimal semantics:
    - Zero normalizes to 0 (int) or 0.0 (float).
    - When as_int=True, requires exact mathematical integer and returns Python int.
    - Otherwise converts to float ONLY when Decimal(str(float(d))) == d under exact
      mathematical comparison (never silently rounding); otherwise fails closed.
    """
    _validate_decimal_bounds(d, "Decimal value")
    if d == 0:
        return 0 if as_int else 0.0
    if as_int:
        with localcontext() as ctx:
            ctx.prec = _exact_decimal_prec(d)
            ctx.traps[Inexact] = True
            ctx.traps[Rounded] = True
            if d != d.to_integral_value():
                raise ValueError(f"FAIL_CLOSED: Decimal value {d!r} is not an exact integer.")
            return int(d)
    f = float(d)
    if not math.isfinite(f):
        raise ValueError(f"FAIL_CLOSED: Decimal value {d!r} overflows finite float representation.")
    # Exact mathematical equality in Python Decimal avoids context-dependent rounding.
    if Decimal(str(f)) != d:
        raise ValueError(
            f"FAIL_CLOSED: Decimal value {d!r} cannot be represented as float without precision loss."
        )
    return 0.0 if f == 0.0 else f


def _require_pos_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"FAIL_CLOSED: {label} must be an int >= 1 (got {value!r}).")
    return int(value)


def _require_nonneg_int(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ValueError(f"FAIL_CLOSED: {label} must be an int >= 0 (got {value!r}).")
    return int(value)


def _validate_int_bounds(value: int, label: str) -> int:
    """Enforces the 64-digit symmetric integer bound without converting to float or str."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f"FAIL_CLOSED: {label} must be an int (got {type(value).__name__}).")
    if value >= _MAX_INT_ABS_EXCLUSIVE or value <= -_MAX_INT_ABS_EXCLUSIVE:
        raise ValueError(
            f"FAIL_CLOSED: {label} integer magnitude exceeds maximum allowed {_MAX_DECIMAL_DIGITS} digits."
        )
    return value


def _normalize_param_value(value: Any, label: str) -> Any:
    if isinstance(value, bool) or isinstance(value, str) or value is None:
        return value
    if isinstance(value, int):
        return _validate_int_bounds(value, label)
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError(f"FAIL_CLOSED: {label} contains non-finite float: {value!r}.")
        return 0.0 if value == 0.0 else float(value)
    if isinstance(value, Decimal):
        d = _require_finite_decimal(value, label)
        return _decimal_to_canonical_scalar(d, as_int=False)
    raise ValueError(f"FAIL_CLOSED: {label} contains unsupported parameter value type ({type(value).__name__}).")


def _parse_strict_timestamp(value: Any, label: str) -> pd.Timestamp:
    if isinstance(value, (bool, int, float)) or value is None:
        raise ValueError(f"FAIL_CLOSED: {label} must be an ISO timestamp string or datetime/Timestamp (got {value!r}).")
    if isinstance(value, str):
        cleaned = value.strip()
        if not cleaned:
            raise ValueError(f"FAIL_CLOSED: {label} cannot be empty.")
        try:
            ts = pd.Timestamp(cleaned)
        except Exception as exc:
            raise ValueError(f"FAIL_CLOSED: Invalid {label} timestamp: {value!r}.") from exc
    elif isinstance(value, (pd.Timestamp, datetime)):
        ts = pd.Timestamp(value)
    else:
        raise ValueError(f"FAIL_CLOSED: Unsupported {label} type ({type(value).__name__}): {value!r}.")
    if pd.isna(ts):
        raise ValueError(f"FAIL_CLOSED: {label} cannot be NaT.")
    return ts


def _canonical_timestamp_str(ts: pd.Timestamp) -> str:
    if ts.tzinfo is not None:
        return ts.tz_convert(timezone.utc).isoformat()
    return ts.isoformat()


def _canonical_json_strict(payload: Any, label: str) -> str:
    try:
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"FAIL_CLOSED: {label} is not canonically JSON-serializable: {exc}") from exc


def classify_cost_evidence(order_costs_sha256: Optional[str]) -> str:
    """
    Distinguishes predeclared static cost schedules from hash-bound order-cost series.
    Neither mode is ever classified as realized live execution costs.
    """
    if order_costs_sha256 is None:
        return COST_EVIDENCE_STATIC
    _require_sha256_hex(order_costs_sha256, "order_costs_sha256")
    return COST_EVIDENCE_DECLARED_SERIES


def build_experiment_id(market: str, strategy_family: str, trial_fingerprint: str) -> str:
    """
    Constructs a deterministic, collision-free experiment_id using the COMPLETE
    64-character lowercase hex trial_fingerprint (zero truncation).
    """
    clean_market = _require_nonempty_str(market, "market")
    if clean_market not in SUPPORTED_MARKETS:
        raise ValueError(f"FAIL_CLOSED: Unsupported market {clean_market!r} (expected one of {sorted(SUPPORTED_MARKETS)}).")
    clean_family = _require_nonempty_str(strategy_family, "strategy_family")
    if clean_family not in STRATEGY_FAMILY_CATALOG:
        raise ValueError(
            f"FAIL_CLOSED: Strategy family {clean_family!r} is not in STRATEGY_FAMILY_CATALOG allowlist."
        )
    full_fp = _require_sha256_hex(trial_fingerprint, "trial_fingerprint")
    return f"EXP__{clean_market}__{clean_family}__{full_fp}"


@dataclass(frozen=True)
class NumericGridSpec:
    """Bounded numeric parameter grid with exact Decimal cardinality checking."""

    start: Any
    stop: Any
    step: Any
    as_int: bool = False

    def __post_init__(self) -> None:
        d_start = _require_finite_decimal(self.start, "NumericGridSpec.start")
        d_stop = _require_finite_decimal(self.stop, "NumericGridSpec.stop")
        d_step = _require_finite_decimal(self.step, "NumericGridSpec.step")
        if d_step <= 0:
            raise ValueError(f"FAIL_CLOSED: NumericGridSpec.step must be > 0 (got {d_step!r}).")
        if d_start > d_stop:
            raise ValueError(f"FAIL_CLOSED: NumericGridSpec.start ({d_start}) must be <= stop ({d_stop}).")
        with localcontext() as ctx:
            ctx.prec = _exact_decimal_prec(d_start, d_stop, d_step)
            ctx.traps[Inexact] = True
            ctx.traps[Rounded] = True
            if self.as_int:
                if not (
                    d_start == d_start.to_integral_value()
                    and d_stop == d_stop.to_integral_value()
                    and d_step == d_step.to_integral_value()
                ):
                    raise ValueError("FAIL_CLOSED: NumericGridSpec with as_int=True requires integer start/stop/step.")
            span = d_stop - d_start
            if span > 0 and (span.adjusted() - d_step.adjusted() > _MAX_DECIMAL_EXPONENT_SPAN):
                raise ValueError(
                    f"FAIL_CLOSED: NumericGridSpec span/step ratio is pathologically large "
                    f"(start={d_start}, stop={d_stop}, step={d_step})."
                )
        object.__setattr__(self, "start", d_start)
        object.__setattr__(self, "stop", d_stop)
        object.__setattr__(self, "step", d_step)

    def cardinality(self) -> int:
        """Calculates exact grid value count using Decimal arithmetic without materializing values."""
        with localcontext() as ctx:
            ctx.prec = _exact_decimal_prec(self.start, self.stop, self.step)
            ctx.traps[Inexact] = True
            ctx.traps[Rounded] = True
            try:
                span = self.stop - self.start
                if span == 0:
                    return 1
                steps = span // self.step
                return int(steps) + 1
            except (InvalidOperation, Inexact, Rounded, OverflowError, ValueError) as exc:
                raise ValueError(
                    f"FAIL_CLOSED: Cannot safely compute NumericGridSpec cardinality "
                    f"(start={self.start}, stop={self.stop}, step={self.step}): {exc}"
                ) from exc

    def expand(self, *, max_values: int) -> Tuple[Any, ...]:
        """Materializes grid values ONLY after verifying cardinality against mandatory `max_values`."""
        limit = _require_pos_int(max_values, "max_values")
        count = self.cardinality()
        if count > limit:
            raise ValueError(
                f"FAIL_CLOSED: NumericGridSpec cardinality ({count}) exceeds budget limit ({limit})."
            )
        with localcontext() as ctx:
            ctx.prec = _exact_decimal_prec(self.start, self.stop, self.step) + 16
            ctx.traps[Inexact] = True
            ctx.traps[Rounded] = True
            values: List[Any] = []
            for i in range(count):
                cur = self.start + (self.step * i)
                values.append(_decimal_to_canonical_scalar(cur, as_int=self.as_int))
        return tuple(values)


@dataclass(frozen=True)
class ParameterSpaceSpec:
    """Declarative, bounded parameter space for one allowlisted strategy family."""

    strategy_family: str
    hypothesis: str
    choices: Tuple[Tuple[str, Tuple[Any, ...]], ...] = ()
    numeric_ranges: Tuple[Tuple[str, NumericGridSpec], ...] = ()

    def __post_init__(self) -> None:
        family = _require_nonempty_str(self.strategy_family, "strategy_family")
        if family not in STRATEGY_FAMILY_CATALOG:
            raise ValueError(
                f"FAIL_CLOSED: strategy_family {family!r} is not in STRATEGY_FAMILY_CATALOG allowlist."
            )
        _require_nonempty_str(self.hypothesis, "hypothesis")

        seen_keys = set()
        norm_choices: List[Tuple[str, Tuple[Any, ...]]] = []
        for k, vals in self.choices:
            key = _require_nonempty_str(k, "choices key")
            if key in seen_keys:
                raise ValueError(f"FAIL_CLOSED: Duplicate parameter key {key!r} in ParameterSpaceSpec.")
            seen_keys.add(key)
            if not vals:
                raise ValueError(f"FAIL_CLOSED: choices for parameter {key!r} must be non-empty.")
            norm_vals = tuple(_normalize_param_value(v, f"choices[{key!r}]") for v in vals)
            norm_choices.append((key, norm_vals))

        norm_ranges: List[Tuple[str, NumericGridSpec]] = []
        for k, rspec in self.numeric_ranges:
            key = _require_nonempty_str(k, "numeric_ranges key")
            if key in seen_keys:
                raise ValueError(f"FAIL_CLOSED: Duplicate parameter key {key!r} in ParameterSpaceSpec.")
            seen_keys.add(key)
            if not isinstance(rspec, NumericGridSpec):
                raise ValueError(
                    f"FAIL_CLOSED: numeric_ranges[{key!r}] must be a NumericGridSpec (got {type(rspec).__name__})."
                )
            norm_ranges.append((key, rspec))

        if not norm_choices and not norm_ranges:
            raise ValueError(f"FAIL_CLOSED: ParameterSpaceSpec for {family!r} must define at least one parameter.")

        object.__setattr__(self, "strategy_family", family)
        object.__setattr__(self, "hypothesis", self.hypothesis.strip())
        object.__setattr__(self, "choices", tuple(sorted(norm_choices, key=lambda x: x[0])))
        object.__setattr__(self, "numeric_ranges", tuple(sorted(norm_ranges, key=lambda x: x[0])))


@dataclass(frozen=True)
class CandidateSpec:
    """Immutable specification of a single bounded discovery candidate."""

    experiment_id: str
    trial_fingerprint: str
    market: str
    strategy_family: str
    hypothesis: str
    params_json: str
    seed: int

    def __post_init__(self) -> None:
        if self.market not in SUPPORTED_MARKETS:
            raise ValueError(f"FAIL_CLOSED: Unsupported market {self.market!r}.")
        if self.strategy_family not in STRATEGY_FAMILY_CATALOG:
            raise ValueError(f"FAIL_CLOSED: Unsupported strategy_family {self.strategy_family!r}.")
        clean_hyp = _require_nonempty_str(self.hypothesis, "CandidateSpec.hypothesis")
        fp = _require_sha256_hex(self.trial_fingerprint, "CandidateSpec.trial_fingerprint")
        expected_id = build_experiment_id(self.market, self.strategy_family, fp)
        if self.experiment_id != expected_id:
            raise ValueError(
                f"FAIL_CLOSED: CandidateSpec.experiment_id ({self.experiment_id!r}) does not match "
                f"expected deterministic identity ({expected_id!r})."
            )
        if not isinstance(self.params_json, str):
            raise ValueError("FAIL_CLOSED: CandidateSpec.params_json must be a str.")
        try:
            parsed = json.loads(self.params_json, parse_constant=_reject_json_constant)
        except ValueError:
            raise
        except Exception as exc:
            raise ValueError(f"FAIL_CLOSED: CandidateSpec.params_json is invalid JSON: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("FAIL_CLOSED: CandidateSpec.params_json must encode a JSON object.")
        normalized_params = {
            _require_nonempty_str(k, "CandidateSpec.params key"): _normalize_param_value(v, f"params[{k!r}]")
            for k, v in parsed.items()
        }
        canonical = _canonical_json_strict(normalized_params, "CandidateSpec.params_json")
        if self.params_json != canonical:
            raise ValueError(
                f"FAIL_CLOSED: CandidateSpec.params_json must be canonically serialized "
                f"(expected {canonical!r}, got {self.params_json!r})."
            )
        if isinstance(self.seed, bool) or not isinstance(self.seed, int):
            raise ValueError(f"FAIL_CLOSED: CandidateSpec.seed must be an int (got {self.seed!r}).")
        object.__setattr__(self, "hypothesis", clean_hyp)


@dataclass(frozen=True)
class TrialOutcomeRecord:
    """
    Explicit validity-aware outcome representation for discovery reporting.

    Status / metric contract:
    - FAILED: evaluation did not complete cleanly; metrics_valid=False, all 4 metrics
      MUST be None, and failure_reason MUST be non-empty.
    - PASSED_WFA: evaluation completed cleanly and passed robustness checks;
      metrics_valid=True and all 4 metrics MUST be finite floats.
    - REJECTED: evaluation completed cleanly and failed robustness checks;
      metrics_valid=True and all 4 metrics MUST be finite floats (use FAILED if
      evaluation aborted before producing valid metrics).
    - COMPLETED: evaluation completed cleanly with measured metrics;
      metrics_valid=True and all 4 metrics MUST be finite floats.
    """

    experiment_id: str
    trial_fingerprint: str
    status: str
    metrics_valid: bool
    cost_evidence_kind: str
    net_cagr: Optional[float] = None
    net_sharpe: Optional[float] = None
    max_drawdown: Optional[float] = None
    deflated_sharpe: Optional[float] = None
    failure_stage: Optional[str] = None
    failure_reason: Optional[str] = None

    def __post_init__(self) -> None:
        _require_nonempty_str(self.experiment_id, "TrialOutcomeRecord.experiment_id")
        _require_sha256_hex(self.trial_fingerprint, "TrialOutcomeRecord.trial_fingerprint")
        if self.status not in TERMINAL_TRIAL_STATUSES:
            raise ValueError(f"FAIL_CLOSED: Invalid terminal status {self.status!r}.")
        if self.cost_evidence_kind not in SUPPORTED_COST_EVIDENCE_KINDS:
            raise ValueError(
                f"FAIL_CLOSED: Invalid cost_evidence_kind {self.cost_evidence_kind!r} "
                f"(expected one of {sorted(SUPPORTED_COST_EVIDENCE_KINDS)})."
            )
        if not isinstance(self.metrics_valid, bool):
            raise ValueError("FAIL_CLOSED: metrics_valid must be a bool.")

        metrics = (
            ("net_cagr", self.net_cagr),
            ("net_sharpe", self.net_sharpe),
            ("max_drawdown", self.max_drawdown),
            ("deflated_sharpe", self.deflated_sharpe),
        )
        if self.status == "FAILED":
            if self.metrics_valid:
                raise ValueError("FAIL_CLOSED: FAILED trials must have metrics_valid=False.")
            if any(v is not None for _, v in metrics):
                raise ValueError("FAIL_CLOSED: FAILED trials must use None for all performance metrics.")
            _require_nonempty_str(self.failure_reason, "failure_reason")
        else:
            # PASSED_WFA, REJECTED, and COMPLETED all require completed valid measured metrics.
            if not self.metrics_valid:
                raise ValueError(
                    f"FAIL_CLOSED: Status {self.status!r} requires metrics_valid=True "
                    "(use status='FAILED' when evaluation did not produce valid metrics)."
                )
            for name, v in metrics:
                if v is None:
                    raise ValueError(f"FAIL_CLOSED: Status {self.status!r} requires finite {name} (got None).")
                _require_finite_number(v, name)


@dataclass(frozen=True)
class DiscoveryRunSpec:
    """Immutable, strictly validated specification for a bounded discovery run."""

    run_id: str
    market: str
    benchmark_name: str
    strategy_families: Tuple[str, ...]
    parameter_spaces: Tuple[ParameterSpaceSpec, ...]
    commit_hash: str
    data_vintage_hash: str
    train_start: str
    train_end: str
    oos_start: str
    oos_end: str
    holdout_start: str
    embargo_bars: int
    label_horizon_bars: int
    feature_lookback_bars: int
    seed: int
    evaluation_config_json: str
    max_candidates_per_family: int
    max_total_candidates: int
    max_new_trials: int
    max_cumulative_trials: int
    max_wall_seconds_per_trial: float
    max_total_wall_seconds: float
    purge_unit: str = "trading_bars"
    cost_evidence_kind: str = field(init=False)

    def __post_init__(self) -> None:
        _require_nonempty_str(self.run_id, "run_id")
        market = _require_nonempty_str(self.market, "market")
        if market not in SUPPORTED_MARKETS:
            raise ValueError(f"FAIL_CLOSED: Unsupported market {market!r} (expected one of {sorted(SUPPORTED_MARKETS)}).")
        bm_name = _require_nonempty_str(self.benchmark_name, "benchmark_name")
        if bm_name not in BENCHMARK_SUITE:
            raise ValueError(f"FAIL_CLOSED: Unknown benchmark_name {bm_name!r}.")
        expected_prefix = MARKET_BENCHMARK_SLEEVE_PREFIX[market]
        bm_sleeve = BENCHMARK_SUITE[bm_name].sleeve
        if not bm_sleeve.startswith(expected_prefix):
            raise ValueError(
                f"FAIL_CLOSED: Benchmark {bm_name!r} (sleeve={bm_sleeve!r}) is incompatible with market {market!r}."
            )

        if not isinstance(self.strategy_families, (tuple, list)) or not self.strategy_families:
            raise ValueError("FAIL_CLOSED: strategy_families must be a non-empty tuple or list.")
        families_tuple = tuple(self.strategy_families)
        seen_fams = set()
        for fam in families_tuple:
            if not isinstance(fam, str) or fam not in STRATEGY_FAMILY_CATALOG:
                raise ValueError(f"FAIL_CLOSED: strategy_family {fam!r} is not in STRATEGY_FAMILY_CATALOG allowlist.")
            if fam in seen_fams:
                raise ValueError(f"FAIL_CLOSED: Duplicate strategy_family {fam!r} in strategy_families.")
            seen_fams.add(fam)

        if not isinstance(self.parameter_spaces, (tuple, list)) or not self.parameter_spaces:
            raise ValueError("FAIL_CLOSED: parameter_spaces must be a non-empty tuple or list.")
        spaces_tuple = tuple(self.parameter_spaces)
        seen_ps = set()
        for ps in spaces_tuple:
            if not isinstance(ps, ParameterSpaceSpec):
                raise ValueError("FAIL_CLOSED: parameter_spaces entries must be ParameterSpaceSpec.")
            if ps.strategy_family not in seen_fams:
                raise ValueError(
                    f"FAIL_CLOSED: ParameterSpaceSpec family {ps.strategy_family!r} is not in strategy_families allowlist."
                )
            if ps.strategy_family in seen_ps:
                raise ValueError(f"FAIL_CLOSED: Duplicate ParameterSpaceSpec for family {ps.strategy_family!r}.")
            seen_ps.add(ps.strategy_family)

        if seen_ps != seen_fams:
            missing = sorted(seen_fams - seen_ps)
            extra = sorted(seen_ps - seen_fams)
            raise ValueError(
                f"FAIL_CLOSED: strategy_families and parameter_spaces must match exactly "
                f"(missing={missing}, extra={extra})."
            )

        _require_full_commit_sha(self.commit_hash)
        _require_sha256_hex(self.data_vintage_hash, "data_vintage_hash")

        ts_train_start = _parse_strict_timestamp(self.train_start, "train_start")
        ts_train_end = _parse_strict_timestamp(self.train_end, "train_end")
        ts_oos_start = _parse_strict_timestamp(self.oos_start, "oos_start")
        ts_oos_end = _parse_strict_timestamp(self.oos_end, "oos_end")
        ts_holdout = _parse_strict_timestamp(self.holdout_start, "holdout_start")

        tz_modes = {
            (t.tzinfo is not None, str(t.tzinfo) if t.tzinfo is not None else None)
            for t in (ts_train_start, ts_train_end, ts_oos_start, ts_oos_end, ts_holdout)
        }
        if len(tz_modes) > 1:
            raise ValueError(
                f"FAIL_CLOSED: Inconsistent timezone conventions across run window boundaries: {sorted(tz_modes)!r}."
            )
        if not (ts_train_start < ts_train_end < ts_oos_start < ts_oos_end < ts_holdout):
            raise ValueError(
                "FAIL_CLOSED: Window boundaries must satisfy "
                "train_start < train_end < oos_start < oos_end < holdout_start."
            )

        if self.purge_unit not in SUPPORTED_PURGE_UNITS:
            raise ValueError(
                f"FAIL_CLOSED: purge_unit must be one of {sorted(SUPPORTED_PURGE_UNITS)} (got {self.purge_unit!r})."
            )
        _require_nonneg_int(self.embargo_bars, "embargo_bars")
        _require_nonneg_int(self.label_horizon_bars, "label_horizon_bars")
        _require_nonneg_int(self.feature_lookback_bars, "feature_lookback_bars")

        if isinstance(self.seed, bool) or not isinstance(self.seed, int):
            raise ValueError(f"FAIL_CLOSED: seed must be an int (got {self.seed!r}).")

        raw_cfg = json.loads(self.evaluation_config_json, parse_constant=_reject_json_constant)
        validated_cfg = validate_evaluation_config(raw_cfg)
        canonical_cfg_json = _canonical_json_strict(validated_cfg, "evaluation_config_json")

        _require_pos_int(self.max_candidates_per_family, "max_candidates_per_family")
        _require_pos_int(self.max_total_candidates, "max_total_candidates")
        _require_pos_int(self.max_new_trials, "max_new_trials")
        _require_pos_int(self.max_cumulative_trials, "max_cumulative_trials")
        if self.max_cumulative_trials < self.max_new_trials:
            raise ValueError("FAIL_CLOSED: max_cumulative_trials must be >= max_new_trials.")

        w_trial = _require_finite_number(self.max_wall_seconds_per_trial, "max_wall_seconds_per_trial")
        w_total = _require_finite_number(self.max_total_wall_seconds, "max_total_wall_seconds")
        if w_trial <= 0.0 or w_total <= 0.0:
            raise ValueError("FAIL_CLOSED: Compute wall-clock budgets must be > 0.")
        if w_total < w_trial:
            raise ValueError("FAIL_CLOSED: max_total_wall_seconds must be >= max_wall_seconds_per_trial.")

        object.__setattr__(self, "run_id", self.run_id.strip())
        object.__setattr__(self, "market", market)
        object.__setattr__(self, "benchmark_name", bm_name)
        object.__setattr__(self, "strategy_families", families_tuple)
        object.__setattr__(self, "parameter_spaces", spaces_tuple)
        object.__setattr__(self, "train_start", _canonical_timestamp_str(ts_train_start))
        object.__setattr__(self, "train_end", _canonical_timestamp_str(ts_train_end))
        object.__setattr__(self, "oos_start", _canonical_timestamp_str(ts_oos_start))
        object.__setattr__(self, "oos_end", _canonical_timestamp_str(ts_oos_end))
        object.__setattr__(self, "holdout_start", _canonical_timestamp_str(ts_holdout))
        object.__setattr__(self, "evaluation_config_json", canonical_cfg_json)
        object.__setattr__(self, "max_wall_seconds_per_trial", w_trial)
        object.__setattr__(self, "max_total_wall_seconds", w_total)
        object.__setattr__(self, "cost_evidence_kind", classify_cost_evidence(validated_cfg["order_costs_sha256"]))


def expand_parameter_grid(spec: DiscoveryRunSpec) -> Tuple[CandidateSpec, ...]:
    """
    Deterministically expands all bounded parameter spaces in `spec`.

    - Computes exact grid and Cartesian-product cardinalities BEFORE materializing values.
    - Enforces `max_candidates_per_family`, `max_total_candidates`, AND `max_new_trials`.
    - Rejects duplicate canonical parameter combinations within a family (fail closed).
    - Delegates fingerprint calculation strictly to `ExperimentRegistry.compute_trial_fingerprint()`.
    """
    if not isinstance(spec, DiscoveryRunSpec):
        raise ValueError("FAIL_CLOSED: spec must be a DiscoveryRunSpec.")

    eval_cfg = json.loads(spec.evaluation_config_json, parse_constant=_reject_json_constant)
    sorted_spaces = sorted(spec.parameter_spaces, key=lambda p: p.strategy_family)

    # Pre-check cardinalities across ALL families BEFORE materializing any axis or product.
    total_expected = 0
    for ps in sorted_spaces:
        family_expected = 1
        for k, vals in ps.choices:
            axis_len = len(vals)
            if axis_len > spec.max_candidates_per_family:
                raise ValueError(
                    f"FAIL_CLOSED: Strategy family {ps.strategy_family!r} axis {k!r} cardinality "
                    f"({axis_len}) exceeds max_candidates_per_family={spec.max_candidates_per_family}."
                )
            family_expected *= axis_len
            if family_expected > spec.max_candidates_per_family:
                raise ValueError(
                    f"FAIL_CLOSED: Strategy family {ps.strategy_family!r} Cartesian cardinality "
                    f"exceeds max_candidates_per_family={spec.max_candidates_per_family}."
                )
        for k, rspec in ps.numeric_ranges:
            axis_len = rspec.cardinality()
            if axis_len > spec.max_candidates_per_family:
                raise ValueError(
                    f"FAIL_CLOSED: Strategy family {ps.strategy_family!r} grid {k!r} cardinality "
                    f"({axis_len}) exceeds max_candidates_per_family={spec.max_candidates_per_family}."
                )
            family_expected *= axis_len
            if family_expected > spec.max_candidates_per_family:
                raise ValueError(
                    f"FAIL_CLOSED: Strategy family {ps.strategy_family!r} Cartesian cardinality "
                    f"exceeds max_candidates_per_family={spec.max_candidates_per_family}."
                )
        total_expected += family_expected
        if total_expected > spec.max_total_candidates:
            raise ValueError(
                f"FAIL_CLOSED: Total candidate cardinality ({total_expected}) exceeds "
                f"max_total_candidates={spec.max_total_candidates}."
            )
        if total_expected > spec.max_new_trials:
            raise ValueError(
                f"FAIL_CLOSED: Total candidate cardinality ({total_expected}) exceeds "
                f"max_new_trials={spec.max_new_trials}."
            )

    all_candidates: List[CandidateSpec] = []
    for ps in sorted_spaces:
        axes: List[Tuple[str, Tuple[Any, ...]]] = []
        for k, vals in ps.choices:
            axes.append((k, vals))
        for k, rspec in ps.numeric_ranges:
            axes.append((k, rspec.expand(max_values=spec.max_candidates_per_family)))
        axes.sort(key=lambda x: x[0])

        axis_names = [a[0] for a in axes]
        axis_values = [a[1] for a in axes]

        seen_params: set[str] = set()
        family_candidates: List[CandidateSpec] = []
        for combo in itertools.product(*axis_values):
            params = {name: val for name, val in zip(axis_names, combo)}
            params_json = _canonical_json_strict(params, f"params[{ps.strategy_family}]")
            if params_json in seen_params:
                raise ValueError(
                    f"FAIL_CLOSED: Duplicate canonical parameter combination for "
                    f"{ps.strategy_family!r}: {params_json}."
                )
            seen_params.add(params_json)

            trial_fp = ExperimentRegistry.compute_trial_fingerprint(
                strategy_family=ps.strategy_family,
                hypothesis=ps.hypothesis,
                params=params,
                seed=spec.seed,
                data_vintage_hash=spec.data_vintage_hash,
                commit_hash=spec.commit_hash,
                train_start=spec.train_start,
                train_end=spec.train_end,
                oos_start=spec.oos_start,
                oos_end=spec.oos_end,
                evaluation_config=eval_cfg,
            )
            exp_id = build_experiment_id(spec.market, ps.strategy_family, trial_fp)
            family_candidates.append(
                CandidateSpec(
                    experiment_id=exp_id,
                    trial_fingerprint=trial_fp,
                    market=spec.market,
                    strategy_family=ps.strategy_family,
                    hypothesis=ps.hypothesis,
                    params_json=params_json,
                    seed=spec.seed,
                )
            )

        family_candidates.sort(key=lambda c: c.params_json)
        all_candidates.extend(family_candidates)

    return tuple(all_candidates)


def compute_spec_sha256(spec: DiscoveryRunSpec, candidates: Tuple[CandidateSpec, ...]) -> str:
    """
    Computes the canonical SHA-256 hash binding the complete DiscoveryRunSpec and
    its exact validated ordered candidate batch. Rejects mismatched, duplicate,
    out-of-market, or incomplete candidate sets.
    """
    if not isinstance(spec, DiscoveryRunSpec):
        raise ValueError("FAIL_CLOSED: spec must be a DiscoveryRunSpec.")
    if not isinstance(candidates, (tuple, list)) or len(candidates) == 0:
        raise ValueError("FAIL_CLOSED: candidates must be a non-empty tuple or list of CandidateSpec.")

    seen_ids: set[str] = set()
    seen_fps: set[str] = set()
    allowed_families = set(spec.strategy_families)
    for c in candidates:
        if not isinstance(c, CandidateSpec):
            raise ValueError(f"FAIL_CLOSED: candidates entries must be CandidateSpec (got {type(c).__name__}).")
        if c.market != spec.market:
            raise ValueError(
                f"FAIL_CLOSED: Candidate market ({c.market!r}) does not match spec market ({spec.market!r})."
            )
        if c.strategy_family not in allowed_families:
            raise ValueError(
                f"FAIL_CLOSED: Candidate strategy_family ({c.strategy_family!r}) is not in spec.strategy_families."
            )
        if c.experiment_id in seen_ids:
            raise ValueError(f"FAIL_CLOSED: Duplicate candidate experiment_id: {c.experiment_id!r}.")
        if c.trial_fingerprint in seen_fps:
            raise ValueError(f"FAIL_CLOSED: Duplicate candidate trial_fingerprint: {c.trial_fingerprint!r}.")
        seen_ids.add(c.experiment_id)
        seen_fps.add(c.trial_fingerprint)

    expected = expand_parameter_grid(spec)
    if tuple(candidates) != expected:
        raise ValueError(
            "FAIL_CLOSED: Supplied candidates do not match the exact validated ordered candidate set "
            "expanded from DiscoveryRunSpec."
        )

    payload = {
        "run_id": spec.run_id,
        "market": spec.market,
        "benchmark_name": spec.benchmark_name,
        "strategy_families": list(spec.strategy_families),
        "commit_hash": spec.commit_hash,
        "data_vintage_hash": spec.data_vintage_hash,
        "train_start": spec.train_start,
        "train_end": spec.train_end,
        "oos_start": spec.oos_start,
        "oos_end": spec.oos_end,
        "holdout_start": spec.holdout_start,
        "purge_unit": spec.purge_unit,
        "embargo_bars": int(spec.embargo_bars),
        "label_horizon_bars": int(spec.label_horizon_bars),
        "feature_lookback_bars": int(spec.feature_lookback_bars),
        "seed": int(spec.seed),
        "evaluation_config": json.loads(spec.evaluation_config_json, parse_constant=_reject_json_constant),
        "cost_evidence_kind": spec.cost_evidence_kind,
        "budgets": {
            "max_candidates_per_family": int(spec.max_candidates_per_family),
            "max_total_candidates": int(spec.max_total_candidates),
            "max_new_trials": int(spec.max_new_trials),
            "max_cumulative_trials": int(spec.max_cumulative_trials),
            "max_wall_seconds_per_trial": float(spec.max_wall_seconds_per_trial),
            "max_total_wall_seconds": float(spec.max_total_wall_seconds),
        },
        "candidates": [
            {
                "experiment_id": c.experiment_id,
                "trial_fingerprint": c.trial_fingerprint,
                "params": json.loads(c.params_json, parse_constant=_reject_json_constant),
                "hypothesis": c.hypothesis,
            }
            for c in expected
        ],
    }
    canonical = _canonical_json_strict(payload, "DiscoveryRunSpec")
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def slice_pre_holdout_dataframe(df: pd.DataFrame, holdout_start: Any) -> pd.DataFrame:
    """
    Returns a deep copy of rows strictly earlier than `holdout_start` without
    mutating the caller's DataFrame.

    IMPORTANT LIMITATIONS (enforced in Stage B):
    - Pre-slicing cannot remove lookahead leakage already embedded in precomputed
      features or globally normalized series.
    - Fold-dependent normalization, scaling, and parameter selection MUST be
      fitted exclusively on each training fold.
    """
    if not isinstance(df, pd.DataFrame):
        raise ValueError(f"FAIL_CLOSED: df must be a pandas DataFrame (got {type(df).__name__}).")
    if not isinstance(df.index, pd.DatetimeIndex):
        raise ValueError(
            f"FAIL_CLOSED: df.index must be a pandas DatetimeIndex (got {type(df.index).__name__})."
        )
    if df.index.isna().any():
        raise ValueError("FAIL_CLOSED: df.index contains missing/NaT timestamps.")
    if not df.index.is_monotonic_increasing:
        raise ValueError("FAIL_CLOSED: df.index must be sorted in non-decreasing chronological order.")

    ts_holdout = _parse_strict_timestamp(holdout_start, "holdout_start")
    idx_tz = df.index.tz
    if (idx_tz is None) != (ts_holdout.tzinfo is None):
        raise ValueError(
            f"FAIL_CLOSED: Timezone awareness mismatch between df.index (tz={idx_tz!r}) "
            f"and holdout_start (tz={ts_holdout.tzinfo!r})."
        )
    if idx_tz is not None and str(idx_tz) != str(ts_holdout.tzinfo):
        raise ValueError(
            f"FAIL_CLOSED: Timezone mismatch between df.index (tz={idx_tz!r}) "
            f"and holdout_start (tz={ts_holdout.tzinfo!r})."
        )

    return df.loc[df.index < ts_holdout].copy(deep=True)
