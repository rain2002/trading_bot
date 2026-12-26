"""Focused tests for append-only research trial accounting, lifecycle, and strict DSR binding."""

from concurrent.futures import ThreadPoolExecutor
import sqlite3

import numpy as np
import pandas as pd
import pytest

from trading_system.app.research.research_lab import (
    ExperimentRecord,
    ExperimentRegistry,
    REQUIRED_EVALUATION_CONFIG_KEYS,
    compute_deflated_sharpe_ratio,
    compute_order_costs_sha256,
    evaluate_net_robustness,
)


VALID_COMMIT_SHA = "0123456789abcdef0123456789abcdef01234567"
VALID_COMMIT_SHA_2 = "fedcba9876543210fedcba9876543210fedcba98"


def _make_eval_cfg(**overrides):
    cfg = {
        "annual_turnover": 1.0,
        "cost_bps_one_way": 15.0,
        "slippage_stress_multiplier": 1.5,
        "mc_paths": 50,
        "block_size": 10,
        "block_sizes": None,
        "seed": 7,
        "order_costs_sha256": None,
    }
    cfg.update(overrides)
    return cfg


def _make_exp(experiment_id: str = "EXP-1", **overrides) -> ExperimentRecord:
    base = dict(
        experiment_id=experiment_id,
        hypothesis="Momentum improves risk-adjusted returns",
        strategy_family="trend_momentum",
        params={"lookback": 126, "rebal": "M"},
        seed=42,
        data_vintage_hash="vintage-2026-12-01",
        train_start="2018-01-01",
        train_end="2023-12-31",
        oos_start="2024-01-01",
        oos_end="2024-12-31",
        net_cagr=0.14,
        net_sharpe=0.95,
        max_drawdown=-0.18,
        deflated_sharpe=0.80,
        status="STARTED",
        commit_hash=VALID_COMMIT_SHA,
        evaluation_config=_make_eval_cfg(),
    )
    base.update(overrides)
    return ExperimentRecord(**base)


def _fp_for(reg: ExperimentRegistry, exp: ExperimentRecord) -> str:
    return reg.compute_trial_fingerprint(
        strategy_family=exp.strategy_family,
        hypothesis=exp.hypothesis,
        params=exp.params,
        seed=exp.seed,
        data_vintage_hash=exp.data_vintage_hash,
        commit_hash=exp.commit_hash,
        train_start=exp.train_start,
        train_end=exp.train_end,
        oos_start=exp.oos_start,
        oos_end=exp.oos_end,
        evaluation_config=exp.evaluation_config,
    )


def test_distinct_params_and_rejected_trials_count_independently(tmp_path):
    reg = ExperimentRegistry(str(tmp_path / "exp.db"))
    reg.record(_make_exp("EXP-1", params={"lookback": 63}, status="PASSED_WFA"))
    reg.record(_make_exp("EXP-2", params={"lookback": 126}, status="REJECTED"))
    reg.record_trial(_make_exp("EXP-GRID-3", params={"lookback": 252}, status="REJECTED"))
    assert reg.unique_trial_count() == 3
    assert reg.total_trials() == 3
    assert len(reg.list_trials()) == 3


def test_deterministic_rerun_does_not_inflate_unique_trial_count(tmp_path):
    reg = ExperimentRegistry(str(tmp_path / "exp.db"))
    reg.record(_make_exp("EXP-1"))
    reg.record(_make_exp("EXP-1"))
    reg.record(_make_exp("EXP-2-RERUN"))
    assert reg.unique_trial_count() == 1
    assert reg.total_trials() == 1


def test_reusing_experiment_id_with_different_config_fails_closed_without_erasing_evidence(tmp_path):
    reg = ExperimentRegistry(str(tmp_path / "exp.db"))
    reg.record(_make_exp("EXP-SAME", params={"lookback": 63}, status="REJECTED"))
    orig_row = reg.get("EXP-SAME")
    assert reg.unique_trial_count() == 1

    with pytest.raises(ValueError, match="FAIL_CLOSED: Cannot overwrite experiment_id"):
        reg.record(_make_exp("EXP-SAME", params={"lookback": 126}, status="PASSED_WFA"))

    after_row = reg.get("EXP-SAME")
    assert after_row["params_json"] == orig_row["params_json"]
    assert after_row["status"] == "REJECTED"
    assert reg.unique_trial_count() == 1


@pytest.mark.parametrize(
    "override",
    [
        {"data_vintage_hash": "vintage-2026-12-02"},
        {"hypothesis": "Alternative hypothesis"},
        {"commit_hash": VALID_COMMIT_SHA_2},
        {"oos_end": "2025-06-30"},
        {"evaluation_config": _make_eval_cfg(cost_bps_one_way=25.0)},
        {"seed": 99},
    ],
)
def test_material_provenance_differences_produce_distinct_trials(tmp_path, override):
    reg = ExperimentRegistry(str(tmp_path / "exp.db"))
    tfp1 = reg.register_trial(_make_exp("EXP-A"))
    tfp2 = reg.register_trial(_make_exp("EXP-B", **override))
    assert len(tfp1) == 64 and len(tfp2) == 64
    assert tfp1 != tfp2
    assert reg.unique_trial_count() == 2


def test_dsr_requires_provenance_binds_all_args_and_blocks_undercounting(tmp_path):
    rng = np.random.default_rng(123)
    rets = pd.Series(rng.normal(0.0007, 0.008, size=504))
    reg = ExperimentRegistry(str(tmp_path / "exp.db"))
    for i in range(10):
        reg.register_trial(_make_exp(f"EXP-SEED-{i}", params={"lookback": 20 + i}))
    assert reg.unique_trial_count() == 10

    exp_a = _make_exp("EXP-11", params={"lookback": 200})
    exp_b = _make_exp("EXP-12", params={"lookback": 250})
    fp_a = _fp_for(reg, exp_a)
    fp_b = _fp_for(reg, exp_b)

    # Missing fingerprint, missing trial_provenance, and unregistered trial all fail closed
    with pytest.raises(ValueError, match="current_trial_fingerprint is required"):
        evaluate_net_robustness(rets, registry=reg, mc_paths=50, seed=7)
    with pytest.raises(ValueError, match="trial_provenance is required"):
        evaluate_net_robustness(rets, registry=reg, current_trial_fingerprint=fp_a, mc_paths=50, seed=7)
    with pytest.raises(ValueError, match="not registered"):
        evaluate_net_robustness(rets, registry=reg, current_trial_fingerprint=fp_a, trial_provenance=exp_a, mc_paths=50, seed=7)

    # Sequential register -> evaluate produces strictly increasing counts: 11, then 12
    assert reg.register_trial(exp_a) == fp_a
    rep_a = evaluate_net_robustness(
        rets, registry=reg, current_trial_fingerprint=fp_a, trial_provenance=exp_a, mc_paths=50, seed=7
    )
    assert rep_a.effective_trial_count == 11

    assert reg.register_trial(exp_b) == fp_b
    rep_b = evaluate_net_robustness(
        rets, registry=reg, current_trial_fingerprint=fp_b, trial_provenance=exp_b, mc_paths=50, seed=7
    )
    assert rep_b.effective_trial_count == 12
    assert rep_b.deflated_sharpe <= rep_a.deflated_sharpe

    # Deterministic rerun does NOT inflate count
    assert reg.register_trial(exp_b) == fp_b
    rep_b_rerun = evaluate_net_robustness(
        rets, registry=reg, current_trial_fingerprint=fp_b, trial_provenance=exp_b, mc_paths=50, seed=7
    )
    assert rep_b_rerun.effective_trial_count == 12

    daily_cost = (1.0 * 2.0 * (15.0 / 10000.0)) / 252.0
    expected_dsr = round(compute_deflated_sharpe_ratio(rets - daily_cost, trial_count=12), 4)
    assert rep_b.deflated_sharpe == expected_dsr

    # Mismatched provenance vs fingerprint fails closed
    with pytest.raises(ValueError, match="does not match"):
        evaluate_net_robustness(
            rets, registry=reg, current_trial_fingerprint=fp_a, trial_provenance=exp_b, mc_paths=50, seed=7
        )

    # Tampered persisted row detected by field-by-field comparison against DB
    conn = sqlite3.connect(str(tmp_path / "exp.db"))
    conn.execute("UPDATE research_trials SET hypothesis = 'tampered' WHERE trial_fingerprint = ?", (fp_b,))
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="Provenance mismatch against persisted trial record"):
        evaluate_net_robustness(
            rets, registry=reg, current_trial_fingerprint=fp_b, trial_provenance=exp_b, mc_paths=50, seed=7
        )

    # Every evaluation argument is checked against registered configuration
    for bad_kwargs, expected_key in (
        ({"annual_turnover": 2.0}, "annual_turnover"),
        ({"cost_bps_one_way": 0.0}, "cost_bps_one_way"),
        ({"slippage_stress_multiplier": 1.0}, "slippage_stress_multiplier"),
        ({"mc_paths": 100}, "mc_paths"),
        ({"block_size": 20}, "block_size"),
        ({"block_sizes": (5, 10)}, "block_sizes"),
        ({"seed": 99}, "seed"),
    ):
        kw = {"mc_paths": 50, "seed": 7, **bad_kwargs}
        with pytest.raises(ValueError, match=expected_key):
            evaluate_net_robustness(
                rets,
                registry=reg,
                current_trial_fingerprint=fp_a,
                trial_provenance=exp_a,
                **kw,
            )

    # Smaller caller-supplied trial_count cannot undercount authoritative count
    rep_lower = evaluate_net_robustness(
        rets, trial_count=1, registry=reg, current_trial_fingerprint=fp_a, trial_provenance=exp_a, mc_paths=50, seed=7
    )
    assert rep_lower.effective_trial_count == 12

    # Malformed fingerprint fails closed
    with pytest.raises(ValueError, match="FAIL_CLOSED"):
        evaluate_net_robustness(
            rets, registry=reg, current_trial_fingerprint="not-a-sha256", trial_provenance=exp_a, mc_paths=50, seed=7
        )

    # Registry access failure propagates (no silent fallback)
    class BrokenRegistry:
        def get_trial(self, fp):
            raise sqlite3.DatabaseError("simulated corruption")

    with pytest.raises(sqlite3.DatabaseError, match="simulated corruption"):
        evaluate_net_robustness(
            rets, registry=BrokenRegistry(), current_trial_fingerprint=fp_a, trial_provenance=exp_a, mc_paths=50, seed=7
        )


def test_order_costs_hash_determinism_and_binding(tmp_path):
    idx = pd.bdate_range("2024-01-01", periods=100)
    rets = pd.Series(np.random.default_rng(1).normal(0.0005, 0.01, size=100), index=idx)
    c1 = pd.Series(0.0005, index=idx)
    c1_copy = pd.Series(0.0005, index=idx)
    c2 = pd.Series(0.0006, index=idx)
    h1 = compute_order_costs_sha256(c1)
    assert h1 == compute_order_costs_sha256(c1_copy)
    assert h1 != compute_order_costs_sha256(c2)

    reg = ExperimentRegistry(str(tmp_path / "oc.db"))
    exp = _make_exp("EXP-OC-1", evaluation_config=_make_eval_cfg(order_costs_sha256=h1))
    fp = reg.register_trial(exp)
    rep_ok = evaluate_net_robustness(
        rets, registry=reg, current_trial_fingerprint=fp, trial_provenance=exp, order_costs=c1, mc_paths=50, seed=7
    )
    assert rep_ok.effective_trial_count == 1
    with pytest.raises(ValueError, match="order_costs provenance mismatch"):
        evaluate_net_robustness(
            rets, registry=reg, current_trial_fingerprint=fp, trial_provenance=exp, order_costs=c2, mc_paths=50, seed=7
        )


@pytest.mark.parametrize("missing_key", REQUIRED_EVALUATION_CONFIG_KEYS)
def test_register_trial_rejects_each_missing_mandatory_eval_config_key(tmp_path, missing_key):
    reg = ExperimentRegistry(str(tmp_path / "miss.db"))
    cfg = _make_eval_cfg()
    del cfg[missing_key]
    with pytest.raises(ValueError, match="missing mandatory keys"):
        reg.register_trial(_make_exp("EXP-MISS", evaluation_config=cfg))
    assert reg.unique_trial_count() == 0


@pytest.mark.parametrize("bad_commit", ["   ", "unknown", "legacy-unknown", "None", "n/a", "abc1234", "Z" * 40])
def test_register_trial_rejects_malformed_and_abbreviated_commit_shas(tmp_path, bad_commit):
    reg = ExperimentRegistry(str(tmp_path / "bad_sha.db"))
    with pytest.raises(ValueError, match="commit_hash"):
        reg.register_trial(_make_exp("EXP-BAD-SHA", commit_hash=bad_commit))
    assert reg.unique_trial_count() == 0


@pytest.mark.parametrize("bad_status", ["PASSED_WFA", "PAPER_SHADOW", "COMPLETED", "REJECTED", "FAILED"])
def test_register_trial_forbids_non_started_initial_status(tmp_path, bad_status):
    reg = ExperimentRegistry(str(tmp_path / "bad_status.db"))
    with pytest.raises(ValueError, match="status='STARTED'"):
        reg.register_trial(_make_exp("EXP-INIT", status=bad_status))
    assert reg.unique_trial_count() == 0


def test_finalize_trial_semantics_idempotent_and_conflict_rejected(tmp_path):
    reg = ExperimentRegistry(str(tmp_path / "fin.db"))
    exp = _make_exp("EXP-FIN-1")
    fp = reg.register_trial(exp)
    assert reg.get_trial(fp)["status"] == "STARTED"

    reg.finalize_trial(fp, status="FAILED", net_cagr=-1.0, net_sharpe=0.0, max_drawdown=-1.0, deflated_sharpe=0.0)
    assert reg.get_trial(fp)["status"] == "FAILED"
    assert reg.unique_trial_count() == 1

    # Identical repeated finalization is idempotent
    reg.finalize_trial(fp, status="FAILED", net_cagr=-1.0, net_sharpe=0.0, max_drawdown=-1.0, deflated_sharpe=0.0)
    # Conflicting re-finalization fails closed
    with pytest.raises(ValueError, match="already finalized"):
        reg.finalize_trial(fp, status="PASSED_WFA", net_cagr=0.2, net_sharpe=1.2, max_drawdown=-0.1, deflated_sharpe=0.9)
    assert reg.get_trial(fp)["status"] == "FAILED"
    assert reg.get_trial(fp)["hypothesis"] == exp.hypothesis


def test_update_experiment_outcome_preserves_immutable_trial_provenance(tmp_path):
    reg = ExperimentRegistry(str(tmp_path / "exp_upd.db"))
    reg.record(_make_exp("EXP-UPD-1", status="PASSED_WFA", approved_by=None))
    trial_before = reg.list_trials()[0]

    reg.update_experiment_outcome("EXP-UPD-1", status="PAPER_SHADOW", approved_by="human-reviewer")
    assert reg.get("EXP-UPD-1")["status"] == "PAPER_SHADOW"
    assert reg.get("EXP-UPD-1")["approved_by"] == "human-reviewer"

    trial_after = reg.list_trials()[0]
    assert trial_after["hypothesis"] == trial_before["hypothesis"]
    assert trial_after["params_json"] == trial_before["params_json"]
    assert trial_after["commit_hash"] == trial_before["commit_hash"]
    assert trial_after["evaluation_config_json"] == trial_before["evaluation_config_json"]
    assert reg.unique_trial_count() == 1


def test_database_restart_preserves_trial_count(tmp_path):
    db_path = str(tmp_path / "persist.db")
    reg1 = ExperimentRegistry(db_path)
    reg1.record(_make_exp("EXP-1", params={"lookback": 63}, status="PASSED_WFA"))
    reg1.register_trial(_make_exp("EXP-2", params={"lookback": 126}))
    assert reg1.unique_trial_count() == 2

    reg2 = ExperimentRegistry(db_path)
    assert reg2.unique_trial_count() == 2
    assert reg2.total_trials() == 2
    assert reg2.get("EXP-1")["experiment_id"] == "EXP-1"


def test_legacy_schema_migration_preserves_experiments_and_promotions(tmp_path):
    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE experiments (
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
        CREATE TABLE promotions (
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
        """
        INSERT INTO experiments VALUES (
            'EXP-LEG-1', '0123456789abcdef', 'Legacy hyp', 'trend_momentum', '{"lookback":63}',
            42, 'v1', '2018-01-01', '2022-12-31', '2023-01-01', '2023-12-31',
            0.12, 0.85, -0.15, 0.72, 'PASSED_WFA', 'legcommit1', NULL, '2026-01-01T00:00:00+00:00'
        );
        """
    )
    conn.execute(
        """
        INSERT INTO promotions VALUES (
            'PROM-1', 'EXP-LEG-1', 'SIG-1', 'v1', 'sigfp', 'evhash', 'tok-1',
            'alice', 'bob', 'ETF_AND_GOLD', 'COMPLETED', NULL,
            '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00'
        );
        """
    )
    conn.commit()
    conn.close()

    reg = ExperimentRegistry(str(db_path))
    assert reg.unique_trial_count() == 1
    assert reg.get("EXP-LEG-1")["status"] == "PASSED_WFA"
    assert reg.get_promotion("PROM-1")["state"] == "COMPLETED"

    reg2 = ExperimentRegistry(str(db_path))
    assert reg2.unique_trial_count() == 1
    assert reg2.get_promotion("PROM-1")["token_id"] == "tok-1"


def test_concurrent_trial_writes_do_not_corrupt_ledger(tmp_path):
    reg = ExperimentRegistry(str(tmp_path / "conc.db"))

    def _write(i: int):
        return reg.register_trial(_make_exp(f"EXP-C-{i}", params={"lookback": 20 + i}))

    with ThreadPoolExecutor(max_workers=6) as ex:
        results = list(ex.map(_write, range(24)))
    assert len(set(results)) == 24
    assert reg.unique_trial_count() == 24


@pytest.mark.parametrize(
    "bad_override",
    [
        {"hypothesis": "   "},
        {"data_vintage_hash": ""},
        {"strategy_family": ""},
        {"params": {"x": float("nan")}},
        {"seed": True},
        {"evaluation_config": "not-a-dict"},
    ],
)
def test_missing_or_malformed_provenance_fails_closed(tmp_path, bad_override):
    reg = ExperimentRegistry(str(tmp_path / "bad.db"))
    with pytest.raises(ValueError, match="FAIL_CLOSED"):
        reg.register_trial(_make_exp("EXP-BAD", **bad_override))
    assert reg.unique_trial_count() == 0
