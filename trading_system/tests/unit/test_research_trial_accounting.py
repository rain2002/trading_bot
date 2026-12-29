"""Focused tests for append-only research trial accounting, Git commit verification, lifecycle history, and DSR binding."""

from concurrent.futures import ThreadPoolExecutor
import sqlite3
import subprocess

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


def _init_test_git_repo(tmp_path):
    """Creates an isolated Git repo with 2 real commits and returns (repo_dir, sha1, sha2, blob_sha)."""
    repo = tmp_path / "git_repo"
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "test"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    f = repo / "model.py"
    f.write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "model.py"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "c1"], check=True, capture_output=True)
    sha1 = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    blob_sha = subprocess.check_output(["git", "-C", str(repo), "hash-object", "model.py"], text=True).strip()
    f.write_text("x = 2\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "model.py"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "c2"], check=True, capture_output=True)
    sha2 = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    return str(repo), sha1, sha2, blob_sha


@pytest.fixture()
def git_repo_info(tmp_path):
    return _init_test_git_repo(tmp_path / "repo_fixture")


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


def _make_exp(commit_hash: str, experiment_id: str = "EXP-1", **overrides) -> ExperimentRecord:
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
        commit_hash=commit_hash,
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


def test_task1_git_commit_object_verification(tmp_path, git_repo_info):
    repo_dir, sha1, _, blob_sha = git_repo_info
    reg = ExperimentRegistry(str(tmp_path / "exp.db"), repo_dir=repo_dir)

    # Real commit succeeds
    fp = reg.register_trial(_make_exp(sha1, "EXP-REAL"))
    assert reg.get_trial(fp)["provenance_quality"] == "VERIFIED"

    # Valid-looking 40-char nonexistent SHA fails closed
    fake_sha = "deadbeef" * 5
    with pytest.raises(ValueError, match="does not exist in Git repository"):
        reg.register_trial(_make_exp(fake_sha, "EXP-FAKE", params={"lookback": 10}))

    # Abbreviated SHA fails closed
    with pytest.raises(ValueError, match="full 40-char"):
        reg.register_trial(_make_exp(sha1[:12], "EXP-SHORT", params={"lookback": 11}))

    # Non-commit Git object (blob) fails closed
    with pytest.raises(ValueError, match="not 'commit'"):
        reg.register_trial(_make_exp(blob_sha, "EXP-BLOB", params={"lookback": 12}))

    # Shallow clone fails closed rather than downgrading to format-only check
    shallow_dir = tmp_path / "shallow"
    subprocess.run(
        ["git", "clone", "--depth", "1", f"file:///{repo_dir.replace(chr(92), '/')}", str(shallow_dir)],
        check=True,
        capture_output=True,
    )
    reg_shallow = ExperimentRegistry(str(tmp_path / "shallow.db"), repo_dir=str(shallow_dir))
    with pytest.raises(ValueError, match="shallow Git repository"):
        reg_shallow.register_trial(_make_exp(sha1, "EXP-SHALLOW"))

    assert reg.unique_trial_count() == 1
    assert reg.verified_trial_count() == 1


def test_distinct_params_and_rejected_trials_count_independently(tmp_path, git_repo_info):
    repo_dir, sha1, _, _ = git_repo_info
    reg = ExperimentRegistry(str(tmp_path / "exp.db"), repo_dir=repo_dir)
    reg.record(_make_exp(sha1, "EXP-1", params={"lookback": 63}, status="PASSED_WFA"))
    reg.record(_make_exp(sha1, "EXP-2", params={"lookback": 126}, status="REJECTED"))
    reg.record_trial(_make_exp(sha1, "EXP-GRID-3", params={"lookback": 252}, status="REJECTED"))
    assert reg.unique_trial_count() == 3
    assert reg.total_trials() == 3
    # Legacy record()/record_trial() paths are NOT marked VERIFIED
    assert reg.verified_trial_count() == 0


def test_deterministic_rerun_does_not_inflate_unique_trial_count(tmp_path, git_repo_info):
    repo_dir, sha1, _, _ = git_repo_info
    reg = ExperimentRegistry(str(tmp_path / "exp.db"), repo_dir=repo_dir)
    fp1 = reg.register_trial(_make_exp(sha1, "EXP-1"))
    fp2 = reg.register_trial(_make_exp(sha1, "EXP-1"))
    assert fp1 == fp2
    with pytest.raises(ValueError, match="already registered under a different experiment_id"):
        reg.register_trial(_make_exp(sha1, "EXP-2-RERUN"))
    assert reg.unique_trial_count() == 1
    assert len(reg.list_trial_events(fp1)) == 1


def test_reusing_experiment_id_with_different_config_fails_closed_without_erasing_evidence(tmp_path, git_repo_info):
    repo_dir, sha1, _, _ = git_repo_info
    reg = ExperimentRegistry(str(tmp_path / "exp.db"), repo_dir=repo_dir)
    reg.record(_make_exp(sha1, "EXP-SAME", params={"lookback": 63}, status="REJECTED"))
    orig_row = reg.get("EXP-SAME")
    assert reg.unique_trial_count() == 1

    with pytest.raises(ValueError, match="FAIL_CLOSED: Cannot overwrite experiment_id"):
        reg.record(_make_exp(sha1, "EXP-SAME", params={"lookback": 126}, status="PASSED_WFA"))

    after_row = reg.get("EXP-SAME")
    assert after_row["params_json"] == orig_row["params_json"]
    assert after_row["status"] == "REJECTED"
    assert reg.unique_trial_count() == 1


@pytest.mark.parametrize(
    "override_kind",
    ["vintage", "hypothesis", "commit", "oos_end", "eval_cfg", "seed"],
)
def test_material_provenance_differences_produce_distinct_trials(tmp_path, git_repo_info, override_kind):
    repo_dir, sha1, sha2, _ = git_repo_info
    reg = ExperimentRegistry(str(tmp_path / "exp.db"), repo_dir=repo_dir)
    overrides = {
        "vintage": {"data_vintage_hash": "vintage-2026-12-02"},
        "hypothesis": {"hypothesis": "Alternative hypothesis"},
        "commit": {"commit_hash": sha2},
        "oos_end": {"oos_end": "2025-06-30"},
        "eval_cfg": {"evaluation_config": _make_eval_cfg(cost_bps_one_way=25.0)},
        "seed": {"seed": 99},
    }[override_kind]
    commit_val = overrides.pop("commit_hash", sha1)
    tfp1 = reg.register_trial(_make_exp(sha1, "EXP-A"))
    tfp2 = reg.register_trial(_make_exp(commit_val, "EXP-B", **overrides))
    assert len(tfp1) == 64 and len(tfp2) == 64
    assert tfp1 != tfp2
    assert reg.unique_trial_count() == 2


def test_dsr_requires_provenance_binds_all_args_and_blocks_undercounting(tmp_path, git_repo_info):
    repo_dir, sha1, _, _ = git_repo_info
    rng = np.random.default_rng(123)
    rets = pd.Series(rng.normal(0.0007, 0.008, size=504))
    reg = ExperimentRegistry(str(tmp_path / "exp.db"), repo_dir=repo_dir)
    for i in range(10):
        reg.register_trial(_make_exp(sha1, f"EXP-SEED-{i}", params={"lookback": 20 + i}))
    assert reg.unique_trial_count() == 10

    # Task 4: Standalone evaluation without registry is marked non-authoritative
    rep_standalone = evaluate_net_robustness(rets, trial_count=5, mc_paths=50, seed=7)
    assert rep_standalone.is_authoritative_dsr is False
    with pytest.raises(ValueError, match="Authoritative DSR evaluation requires"):
        evaluate_net_robustness(rets, trial_count=5, mc_paths=50, seed=7, require_authoritative=True)

    exp_a = _make_exp(sha1, "EXP-11", params={"lookback": 200})
    exp_b = _make_exp(sha1, "EXP-12", params={"lookback": 250})
    fp_a = _fp_for(reg, exp_a)
    fp_b = _fp_for(reg, exp_b)

    with pytest.raises(ValueError, match="current_trial_fingerprint is required"):
        evaluate_net_robustness(rets, registry=reg, mc_paths=50, seed=7)
    with pytest.raises(ValueError, match="trial_provenance is required"):
        evaluate_net_robustness(rets, registry=reg, current_trial_fingerprint=fp_a, mc_paths=50, seed=7)
    with pytest.raises(ValueError, match="not registered"):
        evaluate_net_robustness(rets, registry=reg, current_trial_fingerprint=fp_a, trial_provenance=exp_a, mc_paths=50, seed=7)

    assert reg.register_trial(exp_a) == fp_a
    rep_a = evaluate_net_robustness(
        rets, registry=reg, current_trial_fingerprint=fp_a, trial_provenance=exp_a, mc_paths=50, seed=7, require_authoritative=True
    )
    assert rep_a.effective_trial_count == 11
    assert rep_a.is_authoritative_dsr is True

    assert reg.register_trial(exp_b) == fp_b
    rep_b = evaluate_net_robustness(
        rets, registry=reg, current_trial_fingerprint=fp_b, trial_provenance=exp_b, mc_paths=50, seed=7
    )
    assert rep_b.effective_trial_count == 12
    assert rep_b.deflated_sharpe <= rep_a.deflated_sharpe

    daily_cost = (1.0 * 2.0 * (15.0 / 10000.0)) / 252.0
    expected_dsr = round(compute_deflated_sharpe_ratio(rets - daily_cost, trial_count=12), 4)
    assert rep_b.deflated_sharpe == expected_dsr

    # Mismatched provenance vs fingerprint fails closed
    with pytest.raises(ValueError, match="does not match"):
        evaluate_net_robustness(
            rets, registry=reg, current_trial_fingerprint=fp_a, trial_provenance=exp_b, mc_paths=50, seed=7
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
                rets, registry=reg, current_trial_fingerprint=fp_a, trial_provenance=exp_a, **kw
            )

    # Registry access failure propagates
    target_repo = repo_dir

    class BrokenRegistry:
        repo_dir = target_repo

        def get_trial(self, fp):
            raise sqlite3.DatabaseError("simulated corruption")

    with pytest.raises(sqlite3.DatabaseError, match="simulated corruption"):
        evaluate_net_robustness(
            rets, registry=BrokenRegistry(), current_trial_fingerprint=fp_a, trial_provenance=exp_a, mc_paths=50, seed=7
        )


def test_order_costs_hash_determinism_and_binding(tmp_path, git_repo_info):
    repo_dir, sha1, _, _ = git_repo_info
    idx = pd.bdate_range("2024-01-01", periods=100)
    rets = pd.Series(np.random.default_rng(1).normal(0.0005, 0.01, size=100), index=idx)
    c1 = pd.Series(0.0005, index=idx)
    c2 = pd.Series(0.0006, index=idx)
    h1 = compute_order_costs_sha256(c1)
    assert h1 == compute_order_costs_sha256(pd.Series(0.0005, index=idx))
    assert h1 != compute_order_costs_sha256(c2)

    reg = ExperimentRegistry(str(tmp_path / "oc.db"), repo_dir=repo_dir)
    exp = _make_exp(sha1, "EXP-OC-1", evaluation_config=_make_eval_cfg(order_costs_sha256=h1))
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
def test_register_trial_rejects_each_missing_mandatory_eval_config_key(tmp_path, git_repo_info, missing_key):
    repo_dir, sha1, _, _ = git_repo_info
    reg = ExperimentRegistry(str(tmp_path / "miss.db"), repo_dir=repo_dir)
    cfg = _make_eval_cfg()
    del cfg[missing_key]
    with pytest.raises(ValueError, match="missing mandatory keys"):
        reg.register_trial(_make_exp(sha1, "EXP-MISS", evaluation_config=cfg))
    assert reg.unique_trial_count() == 0


@pytest.mark.parametrize("bad_status", ["PASSED_WFA", "PAPER_SHADOW", "COMPLETED", "REJECTED", "FAILED"])
def test_register_trial_forbids_non_started_initial_status(tmp_path, git_repo_info, bad_status):
    repo_dir, sha1, _, _ = git_repo_info
    reg = ExperimentRegistry(str(tmp_path / "bad_status.db"), repo_dir=repo_dir)
    with pytest.raises(ValueError, match="status='STARTED'"):
        reg.register_trial(_make_exp(sha1, "EXP-INIT", status=bad_status))
    assert reg.unique_trial_count() == 0


def test_task3_lifecycle_transition_history_and_conflict_safety(tmp_path, git_repo_info):
    repo_dir, sha1, _, _ = git_repo_info
    reg = ExperimentRegistry(str(tmp_path / "fin.db"), repo_dir=repo_dir)

    # Successful finalization path
    exp_ok = _make_exp(sha1, "EXP-OK", params={"lookback": 63})
    fp_ok = reg.register_trial(exp_ok)
    reg.finalize_trial(fp_ok, status="PASSED_WFA", net_cagr=0.18, net_sharpe=1.1, max_drawdown=-0.12, deflated_sharpe=0.92)
    ev_ok = reg.list_trial_events(fp_ok)
    assert [(e["event_type"], e["previous_status"], e["new_status"]) for e in ev_ok] == [
        ("REGISTERED", None, "STARTED"),
        ("FINALIZED", "STARTED", "PASSED_WFA"),
    ]

    # Failed finalization path + idempotent retry + conflicting rejection (FAILED requires NULL metrics)
    exp_fail = _make_exp(sha1, "EXP-FAIL", params={"lookback": 126})
    fp_fail = reg.register_trial(exp_fail)
    reg.finalize_trial(fp_fail, status="FAILED", net_cagr=None, net_sharpe=None, max_drawdown=None, deflated_sharpe=None)
    # Identical retry is idempotent (no duplicate event)
    reg.finalize_trial(fp_fail, status="FAILED", net_cagr=None, net_sharpe=None, max_drawdown=None, deflated_sharpe=None)
    # Conflicting re-finalization fails without mutating row or history
    with pytest.raises(ValueError, match="already finalized"):
        reg.finalize_trial(fp_fail, status="PASSED_WFA", net_cagr=0.2, net_sharpe=1.2, max_drawdown=-0.1, deflated_sharpe=0.9)
    fail_row = reg.get_trial(fp_fail)
    assert fail_row["status"] == "FAILED"
    assert (fail_row["net_cagr"], fail_row["net_sharpe"], fail_row["max_drawdown"], fail_row["deflated_sharpe"]) == (
        None, None, None, None
    )
    ev_fail = reg.list_trial_events(fp_fail)
    assert [(e["event_type"], e["previous_status"], e["new_status"]) for e in ev_fail] == [
        ("REGISTERED", None, "STARTED"),
        ("FINALIZED", "STARTED", "FAILED"),
    ]
    assert reg.unique_trial_count() == 2


def test_task2_legacy_schema_migration_classifies_legacy_unverified(tmp_path, git_repo_info):
    repo_dir, sha1, _, _ = git_repo_info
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

    reg = ExperimentRegistry(str(db_path), repo_dir=repo_dir)
    assert reg.unique_trial_count() == 1
    assert reg.verified_trial_count() == 0
    assert reg.list_trials()[0]["provenance_quality"] == "LEGACY_UNVERIFIED"
    assert reg.get("EXP-LEG-1")["status"] == "PASSED_WFA"
    assert reg.get_promotion("PROM-1")["state"] == "COMPLETED"

    # Adding a verified trial updates counts distinctly (total=2, verified=1)
    reg.register_trial(_make_exp(sha1, "EXP-NEW-1"))
    assert reg.unique_trial_count() == 2
    assert reg.verified_trial_count() == 1

    # Re-opening migration is idempotent and preserves outcomes
    reg2 = ExperimentRegistry(str(db_path), repo_dir=repo_dir)
    assert reg2.unique_trial_count() == 2
    assert reg2.verified_trial_count() == 1
    assert reg2.get_promotion("PROM-1")["token_id"] == "tok-1"


def test_concurrent_trial_writes_do_not_corrupt_ledger(tmp_path, git_repo_info):
    repo_dir, sha1, _, _ = git_repo_info
    reg = ExperimentRegistry(str(tmp_path / "conc.db"), repo_dir=repo_dir)

    def _write(i: int):
        return reg.register_trial(_make_exp(sha1, f"EXP-C-{i}", params={"lookback": 20 + i}))

    with ThreadPoolExecutor(max_workers=6) as ex:
        results = list(ex.map(_write, range(24)))
    assert len(set(results)) == 24
    assert reg.unique_trial_count() == 24
    assert reg.verified_trial_count() == 24
    assert len(reg.list_trial_events()) == 24


def test_legacy_unverified_rejected_from_authoritative_dsr_and_no_silent_upgrade(tmp_path, git_repo_info):
    repo_dir, sha1, _, _ = git_repo_info
    rets = pd.Series(np.random.default_rng(7).normal(0.0005, 0.008, size=252))
    reg = ExperimentRegistry(str(tmp_path / "leg_dsr.db"), repo_dir=repo_dir)

    exp = _make_exp(sha1, "EXP-LEG-NO-UPGRADE")
    tfp = reg.record_trial(exp)
    assert reg.get_trial(tfp)["provenance_quality"] == "LEGACY_UNVERIFIED"
    assert reg.unique_trial_count() == 1
    assert reg.verified_trial_count() == 0

    # LEGACY_IMPORTED event recorded on legacy insert path
    ev = reg.list_trial_events(tfp)
    assert len(ev) == 1 and ev[0]["event_type"] == "LEGACY_IMPORTED"

    # Authoritative DSR evaluation MUST reject LEGACY_UNVERIFIED trial
    with pytest.raises(ValueError, match="LEGACY_UNVERIFIED"):
        evaluate_net_robustness(
            rets, registry=reg, current_trial_fingerprint=tfp, trial_provenance=exp, mc_paths=50, seed=7
        )

    # register_trial() MUST NOT silently upgrade existing LEGACY_UNVERIFIED evidence to VERIFIED
    with pytest.raises(ValueError, match="refusing silent upgrade"):
        reg.register_trial(exp)
    assert reg.get_trial(tfp)["provenance_quality"] == "LEGACY_UNVERIFIED"


def test_trial_events_append_only_triggers_block_update_and_delete(tmp_path, git_repo_info):
    repo_dir, sha1, _, _ = git_repo_info
    db_path = str(tmp_path / "trig.db")
    reg = ExperimentRegistry(db_path, repo_dir=repo_dir)
    fp = reg.register_trial(_make_exp(sha1, "EXP-TRIG"))
    assert len(reg.list_trial_events(fp)) == 1

    conn = sqlite3.connect(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE research_trial_events SET new_status = 'PASSED_WFA' WHERE trial_fingerprint = ?", (fp,))
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM research_trial_events WHERE trial_fingerprint = ?", (fp,))
    finally:
        conn.close()

    # Reopen confirms event history survived intact
    reg2 = ExperimentRegistry(db_path, repo_dir=repo_dir)
    assert len(reg2.list_trial_events(fp)) == 1
    assert reg2.list_trial_events(fp)[0]["new_status"] == "STARTED"


def test_promotion_boundary_rejects_non_authoritative_dsr_report(tmp_path, git_repo_info):
    from trading_system.app.research.research_lab import RobustnessReport, promote_candidate_to_paper_shadow

    repo_dir, sha1, _, _ = git_repo_info
    reg = ExperimentRegistry(str(tmp_path / "prom_gate.db"), repo_dir=repo_dir)
    reg.record(_make_exp(sha1, "EXP-PROM-GATE", status="PASSED_WFA"))
    non_auth_report = RobustnessReport(
        net_cagr=0.25,
        net_sharpe=1.50,
        net_sortino=2.0,
        max_drawdown=-0.10,
        stressed_cagr=0.18,
        mc_5th_pct_dd=-0.15,
        deflated_sharpe=0.95,
        passed=True,
        reasons=[],
        mc_block_sensitivity={5: -0.12, 10: -0.15},
        effective_trial_count=1,
        is_authoritative_dsr=False,
    )
    ok, msg = promote_candidate_to_paper_shadow(
        reg,
        "EXP-PROM-GATE",
        non_auth_report,
        "ETF_AND_GOLD",
        signal_registry=object(),
        signal_id="SIG-1",
        version="v1",
        requester_identity="dummy-jwt",
        approval_token=object(),
    )
    assert ok is False
    assert "is_authoritative_dsr=True" in msg


def test_persisted_provenance_tampering_and_restart_and_malformed_inputs(tmp_path, git_repo_info):
    repo_dir, sha1, _, _ = git_repo_info
    db_path = str(tmp_path / "tamper.db")
    rets = pd.Series(np.random.default_rng(11).normal(0.0006, 0.008, size=252))
    reg = ExperimentRegistry(db_path, repo_dir=repo_dir)
    exp = _make_exp(sha1, "EXP-TAMP")
    fp = reg.register_trial(exp)

    # Restart preserves exact counts and event log
    reg_reopen = ExperimentRegistry(db_path, repo_dir=repo_dir)
    assert reg_reopen.unique_trial_count() == 1
    assert reg_reopen.verified_trial_count() == 1
    assert len(reg_reopen.list_trial_events(fp)) == 1

    # Tamper persisted row directly in SQLite
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE research_trials SET hypothesis = 'tampered' WHERE trial_fingerprint = ?", (fp,))
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="Provenance mismatch against persisted trial record"):
        evaluate_net_robustness(
            rets, registry=reg_reopen, current_trial_fingerprint=fp, trial_provenance=exp, mc_paths=50, seed=7
        )

    # Malformed provenance rejected before touching DB
    for bad in (
        {"hypothesis": "   "},
        {"data_vintage_hash": ""},
        {"params": {"x": float("nan")}},
        {"seed": True},
    ):
        with pytest.raises(ValueError, match="FAIL_CLOSED"):
            reg_reopen.register_trial(_make_exp(sha1, "EXP-BAD", **bad))
    assert reg_reopen.unique_trial_count() == 1


def _seed_legacy_experiments_db(db_path: str) -> None:
    import json

    conn = sqlite3.connect(db_path)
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
        INSERT INTO experiments (
            experiment_id, fingerprint, hypothesis, strategy_family, params_json,
            seed, data_vintage_hash, train_start, train_end, oos_start, oos_end,
            net_cagr, net_sharpe, max_drawdown, deflated_sharpe, status,
            commit_hash, approved_by, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            "EXP-LEG-MIG-1",
            "legacyfp12345678",
            "Legacy momentum hypothesis",
            "trend_momentum",
            json.dumps({"lookback": 126}),
            42,
            "v-legacy-2025",
            "2020-01-01",
            "2023-12-31",
            "2024-01-01",
            "2024-12-31",
            0.145,
            0.92,
            -0.175,
            0.61,
            "PASSED_WFA",
            "abc1234",
            None,
            "2025-06-01T12:00:00+00:00",
        ),
    )
    conn.commit()
    conn.close()


def test_legacy_migration_emits_single_legacy_imported_event_and_is_idempotent(tmp_path):
    db_path = str(tmp_path / "legacy_mig_events.db")
    _seed_legacy_experiments_db(db_path)

    reg1 = ExperimentRegistry(db_path)
    assert reg1.unique_trial_count() == 1
    assert reg1.verified_trial_count() == 0

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    trial = conn.execute("SELECT * FROM research_trials").fetchone()
    conn.close()
    assert trial is not None
    assert trial["provenance_quality"] == "LEGACY_UNVERIFIED"
    tfp = trial["trial_fingerprint"]

    events = reg1.list_trial_events(tfp)
    assert len(events) == 1
    ev = events[0]
    assert ev["event_type"] == "LEGACY_IMPORTED"
    assert ev["previous_status"] is None
    assert ev["new_status"] == "PASSED_WFA"
    assert ev["net_cagr"] == pytest.approx(0.145)
    assert ev["net_sharpe"] == pytest.approx(0.92)
    assert ev["max_drawdown"] == pytest.approx(-0.175)
    assert ev["deflated_sharpe"] == pytest.approx(0.61)
    assert ev["created_at"] == "2025-06-01T12:00:00+00:00"

    # Reopening does not duplicate events or change counts
    reg2 = ExperimentRegistry(db_path)
    assert reg2.unique_trial_count() == 1
    assert reg2.verified_trial_count() == 0
    assert len(reg2.list_trial_events(tfp)) == 1

    # Even if experiments.trial_fingerprint is cleared to force a re-scan, INSERT OR IGNORE prevents dup events
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE experiments SET trial_fingerprint = '' WHERE experiment_id = 'EXP-LEG-MIG-1'")
    conn.commit()
    conn.close()

    reg3 = ExperimentRegistry(db_path)
    assert reg3.unique_trial_count() == 1
    assert len(reg3.list_trial_events(tfp)) == 1


def test_legacy_migration_rolls_back_atomically_when_event_insert_fails(tmp_path):
    db_path = str(tmp_path / "legacy_mig_rollback.db")
    _seed_legacy_experiments_db(db_path)

    # Pre-create research_trial_events with a trigger that aborts event inserts during migration
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE research_trial_events (
            event_id INTEGER PRIMARY KEY AUTOINCREMENT,
            trial_fingerprint TEXT NOT NULL,
            event_type TEXT NOT NULL,
            previous_status TEXT,
            new_status TEXT NOT NULL,
            net_cagr REAL,
            net_sharpe REAL,
            max_drawdown REAL,
            deflated_sharpe REAL,
            created_at TEXT NOT NULL
        );
        """
    )
    conn.execute(
        """
        CREATE TRIGGER trg_fail_event_insert
        BEFORE INSERT ON research_trial_events
        BEGIN
            SELECT RAISE(ABORT, 'simulated event insert failure');
        END;
        """
    )
    conn.commit()
    conn.close()

    with pytest.raises(sqlite3.IntegrityError, match="simulated event insert failure"):
        ExperimentRegistry(db_path)

    # Verify rollback: research_trials table/row and event row were rolled back atomically
    conn = sqlite3.connect(db_path)
    has_rt = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='research_trials'"
    ).fetchone()[0]
    trials_count = conn.execute("SELECT COUNT(*) FROM research_trials").fetchone()[0] if has_rt else 0
    events_count = conn.execute("SELECT COUNT(*) FROM research_trial_events").fetchone()[0]
    exp_cols = {r[1] for r in conn.execute("PRAGMA table_info(experiments)").fetchall()}
    conn.execute("DROP TRIGGER trg_fail_event_insert")
    conn.commit()
    conn.close()
    assert trials_count == 0
    assert events_count == 0
    assert "trial_fingerprint" not in exp_cols

    # Once the fault is cleared, migration succeeds atomically with 1 trial and 1 LEGACY_IMPORTED event
    reg = ExperimentRegistry(db_path)
    assert reg.unique_trial_count() == 1
    conn = sqlite3.connect(db_path)
    ev_count = conn.execute("SELECT COUNT(*) FROM research_trial_events WHERE event_type = 'LEGACY_IMPORTED'").fetchone()[0]
    conn.close()
    assert ev_count == 1


def test_experiment_id_and_fingerprint_uniqueness_across_all_write_paths(tmp_path, git_repo_info):
    repo_dir, sha1, _, _ = git_repo_info
    db_path = str(tmp_path / "uniq_invariant.db")
    reg = ExperimentRegistry(db_path, repo_dir=repo_dir)

    base = _make_exp(sha1, "EXP-UNIQ-1", params={"lookback": 60})
    fp1 = reg.register_trial(base)
    assert reg.unique_trial_count() == 1
    assert len(reg.list_trial_events(fp1)) == 1

    # Same experiment_id and same fingerprint is idempotent
    assert reg.register_trial(base) == fp1
    assert reg.unique_trial_count() == 1
    assert len(reg.list_trial_events(fp1)) == 1

    # 1. Reuse experiment_id with different fingerprint fails across all 3 write paths
    conflict_fp_exp = _make_exp(sha1, "EXP-UNIQ-1", params={"lookback": 120})
    with pytest.raises(ValueError, match="already bound to a different trial_fingerprint"):
        reg.register_trial(conflict_fp_exp)
    with pytest.raises(ValueError, match="already bound to a different trial_fingerprint"):
        reg.record_trial(conflict_fp_exp)
    with pytest.raises(ValueError, match="already bound to a different trial_fingerprint"):
        reg.record(conflict_fp_exp)
    assert reg.unique_trial_count() == 1
    assert len(reg.list_trial_events(fp1)) == 1

    # 2. Reuse same fingerprint under a different experiment_id fails across all 3 write paths
    conflict_id_exp = _make_exp(sha1, "EXP-UNIQ-OTHER", params={"lookback": 60})
    with pytest.raises(ValueError, match="already registered under a different experiment_id"):
        reg.register_trial(conflict_id_exp)
    with pytest.raises(ValueError, match="already registered under a different experiment_id"):
        reg.record_trial(conflict_id_exp)
    with pytest.raises(ValueError, match="already registered under a different experiment_id"):
        reg.record(conflict_id_exp)
    assert reg.unique_trial_count() == 1
    assert reg.get_trial(fp1)["experiment_id"] == "EXP-UNIQ-1"
    assert len(reg.list_trial_events(fp1)) == 1

    # 3. Direct record_trial() path also enforces experiment_id uniqueness independently of experiments table
    leg1 = _make_exp(sha1, "EXP-REC-ONLY", params={"lookback": 30}, status="REJECTED")
    lfp1 = reg.record_trial(leg1)
    assert reg.record_trial(leg1) == lfp1
    assert reg.unique_trial_count() == 2
    assert len(reg.list_trial_events(lfp1)) == 1
    leg_conflict = _make_exp(sha1, "EXP-REC-ONLY", params={"lookback": 90}, status="REJECTED")
    with pytest.raises(ValueError, match="already bound to a different trial_fingerprint"):
        reg.record_trial(leg_conflict)
    assert reg.unique_trial_count() == 2

    # 4. Tampered persisted immutable provenance detected on duplicate registration
    conn = sqlite3.connect(db_path)
    conn.execute("UPDATE research_trials SET hypothesis = 'corrupted' WHERE trial_fingerprint = ?", (fp1,))
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="Persisted immutable provenance mismatch for 'hypothesis'"):
        reg.register_trial(base)
    assert reg.unique_trial_count() == 2
    assert len(reg.list_trial_events(fp1)) == 1


def test_legacy_migration_fails_atomically_on_conflicting_association(tmp_path):
    db_path = str(tmp_path / "legacy_mig_conflict.db")
    _seed_legacy_experiments_db(db_path)

    # Pre-seed research_trials with the SAME experiment_id bound to a different trial_fingerprint
    conn = sqlite3.connect(db_path)
    conn.execute(
        """
        CREATE TABLE research_trials (
            trial_fingerprint TEXT PRIMARY KEY,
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
            net_cagr REAL NOT NULL,
            net_sharpe REAL NOT NULL,
            max_drawdown REAL NOT NULL,
            deflated_sharpe REAL NOT NULL,
            created_at TEXT NOT NULL,
            provenance_quality TEXT NOT NULL DEFAULT 'LEGACY_UNVERIFIED'
        );
        """
    )
    conn.execute(
        """
        INSERT INTO research_trials VALUES (
            ?, 'otherlegacy', 'EXP-LEG-MIG-1', 'Other hyp', 'trend_momentum',
            '{"lookback": 999}', '{}', 42, 'v-other', 'deadbeef',
            '2020-01-01', '2023-12-31', '2024-01-01', '2024-12-31',
            'PASSED_WFA', 0.1, 0.5, -0.2, 0.3, '2025-01-01T00:00:00+00:00', 'LEGACY_UNVERIFIED'
        )
        """,
        ("a" * 64,),
    )
    conn.commit()
    conn.close()

    with pytest.raises(ValueError, match="already bound to a different trial_fingerprint"):
        ExperimentRegistry(db_path)

    # Original research_trials row preserved and no conflicting row/event created
    conn = sqlite3.connect(db_path)
    rows = conn.execute("SELECT trial_fingerprint, experiment_id FROM research_trials").fetchall()
    ev_table = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name='research_trial_events'"
    ).fetchone()[0]
    ev_count = conn.execute("SELECT COUNT(*) FROM research_trial_events").fetchone()[0] if ev_table else 0
    conn.close()
    assert rows == [("a" * 64, "EXP-LEG-MIG-1")]
    assert ev_count == 0


def test_experiments_table_populated_fingerprint_without_research_trial_blocks_alias(tmp_path, git_repo_info):
    repo_dir, sha1, _, _ = git_repo_info
    db_path = str(tmp_path / "exp_orphan_fp.db")
    reg = ExperimentRegistry(db_path, repo_dir=repo_dir)

    exp_orig = _make_exp(sha1, "EXP-ORPHAN-ORIG", params={"lookback": 42})
    tfp, lfp, commit, params_json, eval_cfg_json = reg._validate_and_fingerprint_exp(
        exp_orig, require_evaluation_config=True, require_full_commit_sha=True, verify_git_commit=True
    )

    # Seed an experiments row with populated trial_fingerprint and NO matching research_trials row
    conn = sqlite3.connect(db_path)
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
            "EXP-ORPHAN-ORIG", lfp, tfp, exp_orig.hypothesis.strip(), exp_orig.strategy_family.strip(),
            params_json, int(exp_orig.seed), exp_orig.data_vintage_hash.strip(),
            exp_orig.train_start.strip(), exp_orig.train_end.strip(),
            exp_orig.oos_start.strip(), exp_orig.oos_end.strip(),
            0.1, 0.8, -0.15, 0.5, "PASSED_WFA", commit, None, exp_orig.created_at,
        ),
    )
    conn.commit()
    conn.close()

    # Same fingerprint under a DIFFERENT experiment_id must fail closed on all 3 write paths
    exp_alias = _make_exp(sha1, "EXP-ORPHAN-ALIAS", params={"lookback": 42})
    for fn in (reg.register_trial, reg.record_trial, reg.record):
        with pytest.raises(ValueError, match="already bound in experiments under a different experiment_id"):
            fn(exp_alias)

    # Original experiments row and counts remain unchanged
    assert reg.unique_trial_count() == 0
    assert reg.get("EXP-ORPHAN-ALIAS") is None
    assert reg.get("EXP-ORPHAN-ORIG")["trial_fingerprint"] == tfp

    # Same experiment_id and same fingerprint still succeeds (and repeating is idempotent)
    assert reg.register_trial(exp_orig) == tfp
    assert reg.register_trial(exp_orig) == tfp
    assert reg.unique_trial_count() == 1
    assert len(reg.list_trial_events(tfp)) == 1
