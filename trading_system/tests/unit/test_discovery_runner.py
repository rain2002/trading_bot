"""Unit tests for Discovery Runner Stage A contracts and pure helpers."""

import ast
from decimal import Decimal
import json
from pathlib import Path

import pandas as pd
import pytest

from trading_system.app.research.discovery_runner import (
    COST_EVIDENCE_DECLARED_SERIES,
    COST_EVIDENCE_STATIC,
    CandidateSpec,
    DiscoveryRunSpec,
    NumericGridSpec,
    ParameterSpaceSpec,
    TrialOutcomeRecord,
    build_experiment_id,
    classify_cost_evidence,
    compute_spec_sha256,
    expand_parameter_grid,
    slice_pre_holdout_dataframe,
)

VALID_COMMIT = "6d5757e3124ef078174bcbd35485d6c444c4f40a"
VALID_VINTAGE = "a" * 64
VALID_OC_HASH = "b" * 64


def _base_eval_cfg(order_costs_sha256=None):
    return {
        "annual_turnover": 2.0,
        "cost_bps_one_way": 15.0,
        "slippage_stress_multiplier": 1.5,
        "mc_paths": 200,
        "block_size": 10,
        "block_sizes": [5, 10, 20],
        "seed": 42,
        "order_costs_sha256": order_costs_sha256,
    }


def _make_spec(**overrides):
    ps = ParameterSpaceSpec(
        strategy_family="trend_momentum",
        hypothesis="6M momentum outperforms static baseline net of costs",
        choices=(("rebalance", ("monthly", "quarterly")),),
        numeric_ranges=(("lookback", NumericGridSpec(60, 120, 60, as_int=True)),),
    )
    kwargs = dict(
        run_id="RUN-STAGE-A-1",
        market="INDIA",
        benchmark_name="ETF_AND_GOLD",
        strategy_families=("trend_momentum",),
        parameter_spaces=(ps,),
        commit_hash=VALID_COMMIT,
        data_vintage_hash=VALID_VINTAGE,
        train_start="2018-01-01T00:00:00+00:00",
        train_end="2022-12-31T00:00:00+00:00",
        oos_start="2023-01-02T00:00:00+00:00",
        oos_end="2024-12-31T00:00:00+00:00",
        holdout_start="2025-01-01T00:00:00+00:00",
        embargo_bars=5,
        label_horizon_bars=1,
        feature_lookback_bars=126,
        seed=42,
        evaluation_config_json=json.dumps(_base_eval_cfg()),
        max_candidates_per_family=10,
        max_total_candidates=20,
        max_new_trials=20,
        max_cumulative_trials=100,
        max_wall_seconds_per_trial=60.0,
        max_total_wall_seconds=600.0,
        purge_unit="trading_bars",
    )
    kwargs.update(overrides)
    return DiscoveryRunSpec(**kwargs)


def test_deterministic_candidate_generation_and_ordering():
    spec1 = _make_spec()
    spec2 = _make_spec()
    c1 = expand_parameter_grid(spec1)
    c2 = expand_parameter_grid(spec2)

    assert len(c1) == 4
    assert c1 == c2
    params_list = [c.params_json for c in c1]
    assert params_list == sorted(params_list)
    for c in c1:
        assert len(c.trial_fingerprint) == 64
        assert c.experiment_id == f"EXP__INDIA__trend_momentum__{c.trial_fingerprint}"


def test_numeric_grid_boundaries_decimal_precision_and_pre_materialization_cap():
    g = NumericGridSpec(Decimal("0.1"), Decimal("0.3"), Decimal("0.1"), as_int=False)
    assert g.cardinality() == 3
    assert g.expand(max_values=3) == (0.1, 0.2, 0.3)

    gi = NumericGridSpec(20, 60, 20, as_int=True)
    assert gi.cardinality() == 3
    assert gi.expand(max_values=3) == (20, 40, 60)

    # Extremely large range rejected by cardinality BEFORE materialization
    huge = NumericGridSpec(0, 10**12, 1, as_int=True)
    assert huge.cardinality() == 10**12 + 1
    with pytest.raises(ValueError, match="exceeds budget limit"):
        huge.expand(max_values=100)

    ps_huge = ParameterSpaceSpec(
        strategy_family="trend_momentum",
        hypothesis="Huge grid must fail without materializing",
        numeric_ranges=(("lookback", huge),),
    )
    with pytest.raises(ValueError, match="max_candidates_per_family"):
        expand_parameter_grid(_make_spec(parameter_spaces=(ps_huge,), max_candidates_per_family=50))

    # Pathological exponent span rejected at spec construction
    with pytest.raises(ValueError, match="exponent .* exceeds maximum allowed magnitude"):
        NumericGridSpec(Decimal("0"), Decimal("1e1000"), Decimal("1"))
    with pytest.raises(ValueError, match="exponent .* exceeds maximum allowed magnitude"):
        NumericGridSpec(Decimal("0"), Decimal("1"), Decimal("1e-1000"))
    # start == stop with an extreme step exponent still fails closed
    with pytest.raises(ValueError, match="exponent .* exceeds maximum allowed magnitude"):
        NumericGridSpec(Decimal("1"), Decimal("1"), Decimal("1e-1000"))
    # Excessive Decimal coefficient length fails closed
    with pytest.raises(ValueError, match="coefficient length .* exceeds maximum allowed"):
        NumericGridSpec(Decimal("1" * 80), Decimal("1" * 80), Decimal("1"))
    # Valid exponent within bounds but pathological span/step ratio rejected
    with pytest.raises(ValueError, match="pathologically large"):
        NumericGridSpec(Decimal("0"), Decimal("1e35"), Decimal("1e-5"))

    # Mandatory max_values prevents unbounded expansion
    with pytest.raises(TypeError):
        gi.expand()  # type: ignore[call-arg]
    with pytest.raises(ValueError, match="max_values must be an int >= 1"):
        gi.expand(max_values=0)

    # Decimal values with > 28 significant digits and large integer ranges with small span
    d_base = Decimal("1" + "0" * 32)
    d_end = Decimal("1" + "0" * 31 + "2")
    g_large_int = NumericGridSpec(d_base, d_end, Decimal(1), as_int=True)
    assert g_large_int.cardinality() == 3
    assert g_large_int.expand(max_values=3) == (int(d_base), int(d_base) + 1, int(d_base) + 2)

    # High-precision Decimal that cannot round-trip through float MUST fail closed
    hp = Decimal("1.00000000000000000000000000001")
    g_hp = NumericGridSpec(hp, hp, Decimal("1"), as_int=False)
    assert g_hp.cardinality() == 1
    with pytest.raises(ValueError, match="without precision loss"):
        g_hp.expand(max_values=1)

    # Equivalent numeric representations produce identical canonical outputs
    g_eq1 = NumericGridSpec(Decimal("0.10"), Decimal("0.30"), Decimal("0.10"), as_int=False)
    g_eq2 = NumericGridSpec(0.1, 0.3, 0.1, as_int=False)
    assert g_eq1.expand(max_values=5) == g_eq2.expand(max_values=5) == (0.1, 0.2, 0.3)

    with pytest.raises(ValueError, match="step must be > 0"):
        NumericGridSpec(1, 5, 0)
    with pytest.raises(ValueError, match="start .* must be <= stop"):
        NumericGridSpec(10, 5, 1)
    with pytest.raises(ValueError, match="as_int=True"):
        NumericGridSpec(1.5, 3.5, 1.0, as_int=True)


def test_duplicate_parameters_and_nan_inf_rejected():
    ps_dup = ParameterSpaceSpec(
        strategy_family="trend_momentum",
        hypothesis="Duplicate choices must fail closed",
        choices=(("lookback", (60, 60)),),
    )
    with pytest.raises(ValueError, match="Duplicate canonical parameter combination"):
        expand_parameter_grid(_make_spec(parameter_spaces=(ps_dup,)))

    for bad_val in (float("nan"), float("inf"), float("-inf"), Decimal("NaN"), Decimal("Infinity")):
        with pytest.raises(ValueError, match="finite"):
            ParameterSpaceSpec(
                strategy_family="trend_momentum",
                hypothesis="Bad float",
                choices=(("alpha", (bad_val,)),),
            )
        with pytest.raises(ValueError, match="finite"):
            NumericGridSpec(0.0, bad_val, 0.1)


def test_all_three_trial_budgets_independently_enforced():
    # 1. max_candidates_per_family
    with pytest.raises(ValueError, match="max_candidates_per_family"):
        expand_parameter_grid(_make_spec(max_candidates_per_family=2, max_total_candidates=10, max_new_trials=10))

    # 2. max_total_candidates
    ps_a = ParameterSpaceSpec(
        strategy_family="trend_momentum",
        hypothesis="Fam A",
        choices=(("lookback", (60, 120)),),
    )
    ps_b = ParameterSpaceSpec(
        strategy_family="breakout",
        hypothesis="Fam B",
        choices=(("entry_window", (20, 40)),),
    )
    with pytest.raises(ValueError, match="max_total_candidates"):
        expand_parameter_grid(
            _make_spec(
                strategy_families=("trend_momentum", "breakout"),
                parameter_spaces=(ps_a, ps_b),
                max_candidates_per_family=2,
                max_total_candidates=3,
                max_new_trials=10,
            )
        )

    # 3. max_new_trials
    with pytest.raises(ValueError, match="max_new_trials"):
        expand_parameter_grid(
            _make_spec(
                strategy_families=("trend_momentum", "breakout"),
                parameter_spaces=(ps_a, ps_b),
                max_candidates_per_family=2,
                max_total_candidates=10,
                max_new_trials=3,
            )
        )


def test_candidate_spec_direct_construction_validation():
    full_fp = "0123456789abcdef" * 4
    exp_id = build_experiment_id("US", "breakout", full_fp)
    assert exp_id == f"EXP__US__breakout__{full_fp}"
    assert full_fp in exp_id

    ok = CandidateSpec(
        experiment_id=exp_id,
        trial_fingerprint=full_fp,
        market="US",
        strategy_family="breakout",
        hypothesis="Valid breakout",
        params_json='{"a":1,"b":2.5}',
        seed=7,
    )
    assert ok.params_json == '{"a":1,"b":2.5}'

    # Rejects NaN / Infinity JSON constants
    for bad_json in ('{"a":NaN}', '{"a":Infinity}', '{"a":-Infinity}'):
        with pytest.raises(ValueError, match="Non-standard JSON constant"):
            CandidateSpec(
                experiment_id=exp_id,
                trial_fingerprint=full_fp,
                market="US",
                strategy_family="breakout",
                hypothesis="Bad JSON",
                params_json=bad_json,
                seed=7,
            )

    # Rejects non-canonical JSON (unsorted keys or extra whitespace)
    for non_canon in ('{"b":2,"a":1}', '{"a": 1, "b": 2}'):
        with pytest.raises(ValueError, match="canonically serialized"):
            CandidateSpec(
                experiment_id=exp_id,
                trial_fingerprint=full_fp,
                market="US",
                strategy_family="breakout",
                hypothesis="Non-canon JSON",
                params_json=non_canon,
                seed=7,
            )

    # Rejects unsupported nested value type
    with pytest.raises(ValueError, match="unsupported parameter value type"):
        CandidateSpec(
            experiment_id=exp_id,
            trial_fingerprint=full_fp,
            market="US",
            strategy_family="breakout",
            hypothesis="Nested JSON",
            params_json='{"a":[1,2]}',
            seed=7,
        )

    # Rejects truncated / invalid fingerprint
    for bad_fp in ("0123456789ab", "Z" * 64, "", "a" * 63):
        with pytest.raises(ValueError, match="64-char lowercase hex"):
            build_experiment_id("US", "breakout", bad_fp)


def test_market_benchmark_isolation_and_purge_unit():
    us_spec = _make_spec(market="US", benchmark_name="US_QC_LONG6")
    assert us_spec.market == "US"

    with pytest.raises(ValueError, match="incompatible with market"):
        _make_spec(market="US", benchmark_name="ETF_AND_GOLD")
    with pytest.raises(ValueError, match="incompatible with market"):
        _make_spec(market="INDIA", benchmark_name="US_QC_LONG6")
    with pytest.raises(ValueError, match="purge_unit"):
        _make_spec(purge_unit="calendar_days")

    # Declaring two families but supplying only one ParameterSpaceSpec fails closed
    with pytest.raises(ValueError, match="must match exactly"):
        _make_spec(strategy_families=("trend_momentum", "breakout"))


def test_spec_sha256_determinism_validation_and_candidate_binding():
    spec_utc = _make_spec(
        train_start="2018-01-01T00:00:00+00:00",
        holdout_start="2025-01-01T00:00:00+00:00",
    )
    spec_z = _make_spec(train_start="2018-01-01T00:00:00Z")
    c_utc = expand_parameter_grid(spec_utc)
    c_z = expand_parameter_grid(spec_z)
    assert compute_spec_sha256(spec_utc, c_utc) == compute_spec_sha256(spec_z, c_z)

    # Meaningful spec change produces a different hash
    spec_other = _make_spec(embargo_bars=10)
    c_other = expand_parameter_grid(spec_other)
    assert compute_spec_sha256(spec_utc, c_utc) != compute_spec_sha256(spec_other, c_other)

    # Rejects incomplete set, duplicate set, wrong market, wrong family
    with pytest.raises(ValueError, match="do not match"):
        compute_spec_sha256(spec_utc, c_utc[:-1])
    with pytest.raises(ValueError, match="Duplicate candidate"):
        compute_spec_sha256(spec_utc, (c_utc[0], c_utc[0]))
    other_market = expand_parameter_grid(_make_spec(market="US", benchmark_name="US_QC_LONG6"))
    with pytest.raises(ValueError, match="Candidate market"):
        compute_spec_sha256(spec_utc, other_market)
    other_fam = CandidateSpec(
        experiment_id=build_experiment_id("INDIA", "breakout", "d" * 64),
        trial_fingerprint="d" * 64,
        market="INDIA",
        strategy_family="breakout",
        hypothesis="Wrong fam",
        params_json='{"x":1}',
        seed=42,
    )
    with pytest.raises(ValueError, match="not in spec.strategy_families"):
        compute_spec_sha256(spec_utc, (other_fam,))

    # Mixed timezone in spec boundaries fails closed
    with pytest.raises(ValueError, match="Inconsistent timezone conventions"):
        _make_spec(train_start="2018-01-01T00:00:00+00:00", holdout_start="2025-01-01")
    with pytest.raises(ValueError, match="Inconsistent timezone conventions"):
        _make_spec(train_start="2018-01-01T05:30:00+05:30", holdout_start="2025-01-01T00:00:00+00:00")


def test_pre_holdout_dataframe_slicing_strict_and_non_mutating():
    idx = pd.to_datetime(["2024-12-30", "2024-12-31", "2025-01-01", "2025-01-02"], utc=True)
    df = pd.DataFrame({"close": [100.0, 101.0, 1e9, 1e9]}, index=idx)
    before = df.copy(deep=True)

    sliced = slice_pre_holdout_dataframe(df, "2025-01-01T00:00:00+00:00")
    assert list(sliced.index) == list(idx[:2])
    assert sliced["close"].max() < 200.0
    pd.testing.assert_frame_equal(df, before)

    with pytest.raises(ValueError, match="Timezone awareness mismatch"):
        slice_pre_holdout_dataframe(df, "2025-01-01")

    df_unsorted = df.iloc[[1, 0, 2, 3]]
    with pytest.raises(ValueError, match="non-decreasing chronological order"):
        slice_pre_holdout_dataframe(df_unsorted, "2025-01-01T00:00:00+00:00")


def test_cost_evidence_labeling_and_trial_outcome_status_matrix():
    assert classify_cost_evidence(None) == COST_EVIDENCE_STATIC
    assert classify_cost_evidence(VALID_OC_HASH) == COST_EVIDENCE_DECLARED_SERIES
    assert "REALIZED" not in COST_EVIDENCE_STATIC
    assert "REALIZED" not in COST_EVIDENCE_DECLARED_SERIES

    spec_static = _make_spec(evaluation_config_json=json.dumps(_base_eval_cfg(None)))
    assert spec_static.cost_evidence_kind == COST_EVIDENCE_STATIC
    spec_series = _make_spec(evaluation_config_json=json.dumps(_base_eval_cfg(VALID_OC_HASH)))
    assert spec_series.cost_evidence_kind == COST_EVIDENCE_DECLARED_SERIES

    fp = "c" * 64
    eid = build_experiment_id("INDIA", "trend_momentum", fp)

    # FAILED requires metrics_valid=False, all metrics None, and non-empty failure_reason
    failed = TrialOutcomeRecord(
        experiment_id=eid, trial_fingerprint=fp, status="FAILED",
        metrics_valid=False, cost_evidence_kind=COST_EVIDENCE_STATIC,
        failure_stage="WFA", failure_reason="insufficient bars",
    )
    assert failed.net_sharpe is None
    with pytest.raises(ValueError, match="FAILED trials must use None"):
        TrialOutcomeRecord(
            experiment_id=eid, trial_fingerprint=fp, status="FAILED",
            metrics_valid=False, cost_evidence_kind=COST_EVIDENCE_STATIC,
            net_sharpe=0.0, failure_reason="fabricated zero",
        )
    with pytest.raises(ValueError, match="FAILED trials must have metrics_valid=False"):
        TrialOutcomeRecord(
            experiment_id=eid, trial_fingerprint=fp, status="FAILED",
            metrics_valid=True, cost_evidence_kind=COST_EVIDENCE_STATIC,
            net_cagr=0.0, net_sharpe=0.0, max_drawdown=0.0, deflated_sharpe=0.0,
            failure_reason="contradictory",
        )

    # PASSED_WFA, REJECTED, and COMPLETED all require metrics_valid=True and finite metrics
    for ok_status in ("PASSED_WFA", "REJECTED", "COMPLETED"):
        rec = TrialOutcomeRecord(
            experiment_id=eid, trial_fingerprint=fp, status=ok_status,
            metrics_valid=True, cost_evidence_kind=COST_EVIDENCE_STATIC,
            net_cagr=0.12, net_sharpe=0.85, max_drawdown=-0.15, deflated_sharpe=0.72,
        )
        assert rec.metrics_valid is True
        with pytest.raises(ValueError, match="requires metrics_valid=True"):
            TrialOutcomeRecord(
                experiment_id=eid, trial_fingerprint=fp, status=ok_status,
                metrics_valid=False, cost_evidence_kind=COST_EVIDENCE_STATIC,
            )


def _check_ast_dependency_isolation(source_text: str, filename: str = "<test>") -> None:
    """
    Statically detects direct, aliased, absolute/relative submodule, and common dynamic
    forbidden imports plus forbidden symbol/attribute references.
    Note: static AST analysis cannot detect every possible runtime-generated import.
    """
    tree = ast.parse(source_text, filename=filename)

    forbidden_modules = (
        "trading_system.app.broker",
        "trading_system.app.execution",
        "trading_system.app.bots",
        "trading_system.app.risk",
        "trading_system.app.research.signal_registry",
    )
    forbidden_dynamic = frozenset({"importlib", "__import__", "import_module"})
    forbidden_names = frozenset({
        "promote_candidate_to_paper_shadow",
        "reconcile_promotion",
        "SignalRegistry",
        "SignalApprovalIssuer",
        "ChiefRiskOfficer",
    })
    forbidden_star_roots = (
        "trading_system",
        "trading_system.app",
        "trading_system.app.research",
    ) + forbidden_modules
    pkg_parts = ["trading_system", "app", "research"]
    module_aliases: dict[str, str] = {}

    def _check_module_path(mod_path: str, kind: str) -> None:
        assert mod_path != "importlib" and not mod_path.startswith("importlib."), (
            f"Dynamic import module forbidden ({kind}): {mod_path}"
        )
        for fm in forbidden_modules:
            assert not (mod_path == fm or mod_path.startswith(fm + ".")), (
                f"Forbidden {kind}: {mod_path}"
            )

    def _resolve_module_expr(node: ast.AST) -> str | None:
        if isinstance(node, ast.Name) and node.id in module_aliases:
            return module_aliases[node.id]
        if isinstance(node, ast.Attribute):
            base = _resolve_module_expr(node.value)
            if base is not None:
                return f"{base}.{node.attr}"
            return None
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "getattr"
            and len(node.args) >= 2
            and isinstance(node.args[1], ast.Constant)
            and isinstance(node.args[1].value, str)
        ):
            base = _resolve_module_expr(node.args[0])
            if base is not None:
                return f"{base}.{node.args[1].value}"
            return None
        return None

    # Pass 1: collect statically imported module aliases and reject ambiguous star imports.
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                _check_module_path(alias.name, "import")
                if alias.asname:
                    module_aliases[alias.asname] = alias.name
                else:
                    root = alias.name.split(".")[0]
                    module_aliases[root] = root
        elif isinstance(node, ast.ImportFrom):
            if node.level and node.level > 0:
                base_len = max(0, len(pkg_parts) - (node.level - 1))
                resolved = ".".join(pkg_parts[:base_len] + ([node.module] if node.module else []))
            else:
                resolved = node.module or ""
            _check_module_path(resolved, "import-from")
            for alias in node.names:
                if alias.name == "*":
                    assert resolved not in forbidden_star_roots and not any(
                        resolved.startswith(fm + ".") for fm in forbidden_modules
                    ), f"Forbidden ambiguous star import from: {resolved}"
                    continue
                assert alias.name not in forbidden_names, f"Forbidden imported symbol: {alias.name}"
                assert alias.name not in forbidden_dynamic, f"Forbidden dynamic import symbol: {alias.name}"
                sub_resolved = f"{resolved}.{alias.name}" if resolved else alias.name
                _check_module_path(sub_resolved, "import-from submodule")
                local_name = alias.asname or alias.name
                module_aliases[local_name] = sub_resolved

    # Pass 2: check references, recursive alias-qualified attribute chains, and nested getattr() access.
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            assert node.id not in forbidden_names, f"Forbidden referenced symbol: {node.id}"
            assert node.id not in forbidden_dynamic, f"Forbidden dynamic import call/ref: {node.id}"
        elif isinstance(node, ast.Attribute):
            assert node.attr not in forbidden_names, f"Forbidden attribute reference: {node.attr}"
            assert node.attr not in forbidden_dynamic, f"Forbidden dynamic import attribute: {node.attr}"
            chain = _resolve_module_expr(node)
            if chain is not None:
                _check_module_path(chain, "aliased attribute chain")
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id == "getattr" and len(node.args) >= 2:
                attr_node = node.args[1]
                if isinstance(attr_node, ast.Constant) and isinstance(attr_node.value, str):
                    attr_name = attr_node.value
                    assert attr_name not in forbidden_names, f"Forbidden getattr symbol: {attr_name}"
                    assert attr_name not in forbidden_dynamic, f"Forbidden getattr dynamic import: {attr_name}"
                    resolved_call = _resolve_module_expr(node)
                    if resolved_call is not None:
                        _check_module_path(resolved_call, "nested getattr")


def test_ast_dependency_isolation_for_discovery_runner():
    src_path = Path(__file__).resolve().parents[2] / "app" / "research" / "discovery_runner.py"
    _check_ast_dependency_isolation(src_path.read_text(encoding="utf-8"), filename=str(src_path))


def test_ast_dependency_isolation_catches_all_bypass_patterns_and_allows_safe_imports():
    forbidden_snippets = [
        "import trading_system.app.broker",
        "import trading_system.app.broker as brk",
        "from trading_system.app.broker import SomeClass",
        "from trading_system.app import broker",
        "from .. import broker",
        "from ..execution import paper",
        "from . import signal_registry",
        "from trading_system.app.risk import cro",
        "from trading_system.app.bots import etf_gold_bot",
        "from trading_system.app.research.research_lab import promote_candidate_to_paper_shadow as promo",
        "import importlib as il",
        "__import__('os')",
        "obj.reconcile_promotion()",
        "import trading_system.app as app\napp.broker",
        "import trading_system as ts\nts.app.broker",
        "import trading_system.app as app\napp.execution",
        "from trading_system import app as app\napp.bots",
        "import trading_system.app as app\ngetattr(app, 'broker')",
        "import trading_system as ts\ngetattr(ts.app, 'risk')",
        "import trading_system as ts\ngetattr(getattr(ts, 'app'), 'broker')",
        "import trading_system as ts\ngetattr(getattr(ts, 'app'), 'execution')",
        "import trading_system as ts\ngetattr(getattr(ts, 'app'), 'bots')",
        "import trading_system as ts\ngetattr(getattr(ts, 'app'), 'risk')",
        "from trading_system.app import *",
        "from trading_system import *",
    ]
    for snippet in forbidden_snippets:
        with pytest.raises(AssertionError):
            _check_ast_dependency_isolation(snippet)

    safe_snippets = [
        "import math\nfrom decimal import Decimal\n",
        "from trading_system.app.research.research_lab import ExperimentRegistry, BENCHMARK_SUITE\n",
    ]
    for snippet in safe_snippets:
        _check_ast_dependency_isolation(snippet)


def test_discovery_run_spec_deep_immutability_defensive_copies():
    ps = ParameterSpaceSpec(
        strategy_family="trend_momentum",
        hypothesis="Immutability check",
        choices=(("rebalance", ("monthly", "quarterly")),),
        numeric_ranges=(("lookback", NumericGridSpec(60, 120, 60, as_int=True)),),
    )
    fams_list = ["trend_momentum"]
    spaces_list = [ps]
    spec = _make_spec(strategy_families=fams_list, parameter_spaces=spaces_list)
    c_before = expand_parameter_grid(spec)
    sha_before = compute_spec_sha256(spec, c_before)

    # Mutate original caller lists after construction
    fams_list.append("breakout")
    spaces_list.clear()

    assert isinstance(spec.strategy_families, tuple)
    assert isinstance(spec.parameter_spaces, tuple)
    assert spec.strategy_families == ("trend_momentum",)
    assert spec.parameter_spaces == (ps,)
    assert expand_parameter_grid(spec) == c_before
    assert compute_spec_sha256(spec, c_before) == sha_before

    # Invalid collection types still fail closed
    with pytest.raises(ValueError, match="must be a non-empty tuple or list"):
        _make_spec(strategy_families="trend_momentum")  # type: ignore[arg-type]


def test_require_finite_number_handles_large_int_overflow():
    from trading_system.app.research.discovery_runner import _require_finite_number

    assert _require_finite_number(42, "x") == 42.0
    assert _require_finite_number(-3.5, "x") == -3.5

    for bad in (10**400, -(10**400), float("nan"), float("inf"), float("-inf"), True):
        with pytest.raises(ValueError, match="FAIL_CLOSED"):
            _require_finite_number(bad, "x")


def test_integer_parameter_size_bounds_consistent_with_decimal_policy():
    max_ok = 10**64 - 1
    too_big = 10**64

    # Positive and negative boundary values accepted in ParameterSpaceSpec.choices
    ps_ok = ParameterSpaceSpec(
        strategy_family="trend_momentum",
        hypothesis="Boundary ints allowed",
        choices=(("k", (max_ok, -max_ok, 0, True, False)),),
    )
    assert ps_ok.choices == (("k", (max_ok, -max_ok, 0, True, False)),)

    # Oversized positive and negative ints rejected in ParameterSpaceSpec.choices
    for bad_int in (too_big, -too_big):
        with pytest.raises(ValueError, match="exceeds maximum allowed 64 digits"):
            ParameterSpaceSpec(
                strategy_family="trend_momentum",
                hypothesis="Oversized int rejected",
                choices=(("k", (bad_int,)),),
            )

    # Oversized positive and negative ints rejected in direct CandidateSpec construction
    full_fp = "f" * 64
    exp_id = build_experiment_id("US", "breakout", full_fp)
    for bad_int in (too_big, -too_big):
        with pytest.raises(ValueError, match="exceeds maximum allowed 64 digits"):
            CandidateSpec(
                experiment_id=exp_id,
                trial_fingerprint=full_fp,
                market="US",
                strategy_family="breakout",
                hypothesis="Oversized int in JSON",
                params_json=json.dumps({"k": bad_int}, separators=(",", ":")),
                seed=1,
            )
