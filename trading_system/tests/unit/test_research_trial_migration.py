"""
Focused tests for Stage B research_trials v2 migration preflight, schema safeguards,
canonical experiment_id preservation, PAPER_SHADOW / legacy FAILED handling,
append-only event triggers, and crash-consistent finalization_intent_id recovery.

Uses isolated temporary SQLite databases exclusively.
"""

from concurrent.futures import ThreadPoolExecutor
import sqlite3
import struct
import subprocess

import pytest

from trading_system.app.research.research_lab import (
    ExperimentRecord,
    ExperimentRegistry,
    compute_finalization_intent_id,
    compute_trial_result_sha256,
)


def _init_git_repo(tmp_path):
    repo = tmp_path / "git_repo"
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "test"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True)
    f = repo / "m.py"
    f.write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo), "add", "m.py"], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "c1"], check=True, capture_output=True)
    sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
    return str(repo), sha


@pytest.fixture()
def git_repo(tmp_path):
    return _init_git_repo(tmp_path / "repo")


def _eval_cfg():
    return {
        "annual_turnover": 1.0,
        "cost_bps_one_way": 15.0,
        "slippage_stress_multiplier": 1.5,
        "mc_paths": 50,
        "block_size": 10,
        "block_sizes": None,
        "seed": 7,
        "order_costs_sha256": None,
    }


def _make_exp(commit_hash: str, experiment_id: str = "EXP-1", **overrides) -> ExperimentRecord:
    base = dict(
        experiment_id=experiment_id,
        hypothesis="Momentum hypothesis",
        strategy_family="trend_momentum",
        params={"lookback": 126},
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
        evaluation_config=_eval_cfg(),
    )
    base.update(overrides)
    return ExperimentRecord(**base)


def _create_v1_db(db_path: str) -> sqlite3.Connection:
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
            created_at TEXT NOT NULL,
            trial_fingerprint TEXT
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
            provenance_quality TEXT NOT NULL DEFAULT 'VERIFIED'
        );
        """
    )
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
        CREATE TRIGGER trg_research_trial_events_no_update
        BEFORE UPDATE ON research_trial_events
        BEGIN
            SELECT RAISE(ABORT, 'FAIL_CLOSED: research_trial_events is append-only (UPDATE forbidden).');
        END;
        """
    )
    conn.execute(
        """
        CREATE TRIGGER trg_research_trial_events_no_delete
        BEFORE DELETE ON research_trial_events
        BEGIN
            SELECT RAISE(ABORT, 'FAIL_CLOSED: research_trial_events is append-only (DELETE forbidden).');
        END;
        """
    )
    conn.commit()
    return conn


def _insert_v1_exp(conn, exp_id, status="PASSED_WFA", trial_fp=None, metrics=(0.12, 0.85, -0.15, 0.70)):
    conn.execute(
        """
        INSERT INTO experiments VALUES (
            ?, 'legfp01234567890', 'hyp', 'trend_momentum', '{"lookback":63}',
            42, 'v1', '2018-01-01', '2022-12-31', '2023-01-01', '2023-12-31',
            ?, ?, ?, ?, ?, 'legcommit1', NULL, '2025-01-01T00:00:00+00:00', ?
        )
        """,
        (exp_id, metrics[0], metrics[1], metrics[2], metrics[3], status, trial_fp),
    )


def _insert_v1_trial(conn, tfp, exp_id, status="PASSED_WFA", metrics=(0.12, 0.85, -0.15, 0.70)):
    conn.execute(
        """
        INSERT INTO research_trials VALUES (
            ?, 'legfp01234567890', ?, 'hyp', 'trend_momentum', '{"lookback":63}', '{}',
            42, 'v1', 'legcommit1', '2018-01-01', '2022-12-31', '2023-01-01', '2023-12-31',
            ?, ?, ?, ?, ?, '2025-01-01T00:00:00+00:00', 'LEGACY_UNVERIFIED'
        )
        """,
        (tfp, exp_id, status, metrics[0], metrics[1], metrics[2], metrics[3]),
    )


def _real_hex(val: float) -> str:
    return struct.pack("!d", val).hex()


# ---------------------------------------------------------------------------
# 1. Empty, Populated, Idempotent Migration & Bit-for-Bit Preservation
# ---------------------------------------------------------------------------

def test_empty_db_creates_v2_schema_and_triggers(tmp_path):
    db_path = str(tmp_path / "empty_v2.db")
    ExperimentRegistry(db_path)
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        rt_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='research_trials'"
        ).fetchone()[0]
        assert "chk_research_trials_status_and_metrics" in rt_sql
        assert "trial_fingerprint TEXT PRIMARY KEY NOT NULL" in rt_sql
        ev_cols = {r[1] for r in conn.execute("PRAGMA table_info(research_trial_events)").fetchall()}
        assert "finalization_intent_id" in ev_cols
        idx = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index' AND name='idx_research_trial_events_intent_id_unique'"
        ).fetchone()
        assert idx is not None
        trigs = {
            r[0]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='trigger' AND tbl_name='research_trial_events'"
            ).fetchall()
        }
        assert trigs == {"trg_research_trial_events_no_update", "trg_research_trial_events_no_delete"}
        assert conn.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    finally:
        conn.close()


def test_populated_v1_migration_preserves_rows_bit_for_bit_and_is_idempotent(tmp_path):
    db_path = str(tmp_path / "pop_v1.db")
    conn = _create_v1_db(db_path)
    fp = "1" * 64
    # Include negative zero (-0.0) to prove IEEE-754 bit-exact preservation.
    _insert_v1_trial(conn, fp, "EXP-MATCH", status="PASSED_WFA", metrics=(0.123456789012345, -0.0, -0.15, 0.72))
    _insert_v1_exp(conn, "EXP-MATCH", status="PASSED_WFA", trial_fp=fp, metrics=(0.123456789012345, -0.0, -0.15, 0.72))
    conn.execute(
        """
        INSERT INTO research_trial_events (
            trial_fingerprint, event_type, previous_status, new_status,
            net_cagr, net_sharpe, max_drawdown, deflated_sharpe, created_at
        ) VALUES (?, 'LEGACY_IMPORTED', NULL, 'PASSED_WFA', 0.123456789012345, ?, -0.15, 0.72, '2025-01-01T00:00:00+00:00')
        """,
        (fp, -0.0),
    )
    # Capture exact SQLite pre-migration IEEE-754 bit patterns (note: SQLite itself normalizes -0.0 to +0.0 on insert).
    pre_row = conn.execute(
        "SELECT net_cagr, net_sharpe, max_drawdown, deflated_sharpe FROM research_trials WHERE trial_fingerprint=?",
        (fp,),
    ).fetchone()
    pre_hex = tuple(_real_hex(v) for v in pre_row)
    pre_ev = conn.execute(
        "SELECT net_sharpe FROM research_trial_events WHERE trial_fingerprint=?",
        (fp,),
    ).fetchone()
    pre_ev_hex = _real_hex(pre_ev[0])
    conn.commit()
    conn.close()

    ExperimentRegistry(db_path)

    conn = sqlite3.connect(db_path)
    try:
        row = conn.execute(
            "SELECT net_cagr, net_sharpe, max_drawdown, deflated_sharpe FROM research_trials WHERE trial_fingerprint=?",
            (fp,),
        ).fetchone()
        assert tuple(_real_hex(v) for v in row) == pre_hex

        ev = conn.execute(
            "SELECT finalization_intent_id, net_sharpe FROM research_trial_events WHERE trial_fingerprint=?",
            (fp,),
        ).fetchone()
        assert ev[0] is None
        assert _real_hex(ev[1]) == pre_ev_hex

        master_after_1 = conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY type, name").fetchall()
        # Triggers still block UPDATE/DELETE on research_trial_events
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("UPDATE research_trial_events SET new_status='REJECTED'")
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute("DELETE FROM research_trial_events")
    finally:
        conn.close()

    # Rerun migration is a strict no-op
    ExperimentRegistry(db_path)
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY type, name").fetchall() == master_after_1
        assert conn.execute("SELECT COUNT(*) FROM research_trials").fetchone()[0] == 1
        assert conn.execute("SELECT COUNT(*) FROM research_trial_events").fetchone()[0] == 1
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 2. Preflight: Whitespace, NULL, Empty, Internal Whitespace, Duplicates, Mismatches
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "bad_id",
    [None, "", " ", "\t", "\n", "\r", "\v", "\f", "\u00a0", "\u2003", "\u3000", " EXP-1", "EXP-1 ", "\tEXP-1", "EXP-1\n", "\u00a0EXP-1"],
)
def test_preflight_rejects_invalid_and_surrounding_whitespace_experiment_ids_without_mutation(tmp_path, bad_id):
    db_path = str(tmp_path / "bad_id.db")
    conn = _create_v1_db(db_path)
    _insert_v1_exp(conn, bad_id, status="PASSED_WFA", trial_fp=None)
    conn.commit()
    conn.close()

    with pytest.raises(ValueError, match="FAIL_CLOSED"):
        ExperimentRegistry(db_path)

    # Zero schema or data mutation occurred
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        rt_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='research_trials'"
        ).fetchone()[0]
        assert "chk_research_trials_status_and_metrics" not in rt_sql
        assert conn.execute("SELECT COUNT(*) FROM research_trials").fetchone()[0] == 0
        assert conn.execute("SELECT COUNT(*) FROM research_trial_events").fetchone()[0] == 0
    finally:
        conn.close()


def test_preflight_preserves_internal_whitespace_and_valid_one_sided_legacy_records(tmp_path):
    db_path = str(tmp_path / "valid_edge.db")
    conn = _create_v1_db(db_path)
    # 1. Internal whitespace ID (unbackfilled) -> preserved verbatim
    _insert_v1_exp(conn, "EXP 123", status="PASSED_WFA", trial_fp=None)
    # 2. Valid one-sided experiment-only legacy row with populated fingerprint
    _insert_v1_exp(conn, "EXP-ONLY-LEG", status="PASSED_WFA", trial_fp="2" * 64)
    # 3. Valid trial-only row (no matching experiments row)
    _insert_v1_trial(conn, "3" * 64, "TRIAL-ONLY-1", status="REJECTED")
    # 4. Valid unbackfilled PAPER_SHADOW row -> untouched in experiments, NO trial or event row
    _insert_v1_exp(conn, "EXP-SHADOW-UNBACK", status="PAPER_SHADOW", trial_fp=None)
    # 5. Valid promoted PAPER_SHADOW row linked to PASSED_WFA trial
    _insert_v1_trial(conn, "4" * 64, "EXP-SHADOW-LINKED", status="PASSED_WFA")
    _insert_v1_exp(conn, "EXP-SHADOW-LINKED", status="PAPER_SHADOW", trial_fp="4" * 64)
    conn.commit()
    conn.close()

    reg = ExperimentRegistry(db_path)
    assert reg.get("EXP 123")["experiment_id"] == "EXP 123"
    assert reg.get("EXP-ONLY-LEG")["trial_fingerprint"] == "2" * 64
    assert reg.get_trial("2" * 64) is None  # not fabricated
    assert reg.get_trial("3" * 64)["experiment_id"] == "TRIAL-ONLY-1"
    assert reg.get("EXP-SHADOW-UNBACK")["status"] == "PAPER_SHADOW"
    assert reg.get("EXP-SHADOW-UNBACK")["trial_fingerprint"] is None
    assert reg.get("EXP-SHADOW-LINKED")["status"] == "PAPER_SHADOW"
    assert reg.get_trial("4" * 64)["status"] == "PASSED_WFA"

    # Re-opening creates zero duplicate events and keeps PAPER_SHADOW untouched
    ev_count_1 = len(reg.list_trial_events())
    reg2 = ExperimentRegistry(db_path)
    assert len(reg2.list_trial_events()) == ev_count_1
    assert reg2.get("EXP-SHADOW-UNBACK")["trial_fingerprint"] is None


def test_preflight_rejects_legacy_failed_and_unknown_status_and_paper_shadow_in_runtime_writers(tmp_path, git_repo):
    repo_dir, sha = git_repo

    # 1. Legacy unbackfilled FAILED experiment fails closed before DDL
    db_fail = str(tmp_path / "leg_fail.db")
    conn = _create_v1_db(db_fail)
    _insert_v1_exp(conn, "EXP-LEG-FAIL", status="FAILED", trial_fp=None, metrics=(-1.0, 0.0, -1.0, 0.0))
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="status='FAILED'"):
        ExperimentRegistry(db_fail)
    conn = sqlite3.connect(db_fail)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
    conn.close()

    # 2. Unknown status in experiments fails closed before DDL
    db_unk = str(tmp_path / "leg_unk.db")
    conn = _create_v1_db(db_unk)
    _insert_v1_exp(conn, "EXP-UNK", status="ARCHIVED", trial_fp=None)
    conn.commit()
    conn.close()
    with pytest.raises(ValueError, match="Unsupported status"):
        ExperimentRegistry(db_unk)
    conn = sqlite3.connect(db_unk)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
    conn.close()

    # 3. Runtime writers reject PAPER_SHADOW and unknown statuses
    reg = ExperimentRegistry(str(tmp_path / "rt_writers.db"), repo_dir=repo_dir)
    for bad_status in ("PAPER_SHADOW", "ARCHIVED", "UNKNOWN"):
        with pytest.raises(ValueError, match="FAIL_CLOSED"):
            reg.record(_make_exp(sha, f"EXP-{bad_status}", status=bad_status))
        with pytest.raises(ValueError, match="FAIL_CLOSED"):
            reg.record_trial(_make_exp(sha, f"EXP-RT-{bad_status}", status=bad_status))


def test_preflight_rejects_duplicates_null_fp_and_cross_table_mismatches(tmp_path):
    # 1. Duplicate non-empty trial_fingerprint in experiments
    db1 = str(tmp_path / "dup_exp_fp.db")
    c = _create_v1_db(db1)
    _insert_v1_exp(c, "E1", trial_fp="a" * 64)
    _insert_v1_exp(c, "E2", trial_fp="a" * 64)
    c.commit()
    c.close()
    with pytest.raises(ValueError, match="Duplicate non-empty trial_fingerprint in experiments"):
        ExperimentRegistry(db1)

    # 2. Duplicate experiment_id in research_trials
    db2 = str(tmp_path / "dup_rt_exp.db")
    c = _create_v1_db(db2)
    _insert_v1_trial(c, "a" * 64, "E1")
    _insert_v1_trial(c, "b" * 64, "E1")
    c.commit()
    c.close()
    with pytest.raises(ValueError, match="Duplicate experiment_id in research_trials"):
        ExperimentRegistry(db2)

    # 3. NULL trial_fingerprint in research_trials (matching experiment_id -> caught!)
    db3 = str(tmp_path / "null_rt_fp.db")
    c = _create_v1_db(db3)
    _insert_v1_exp(c, "E1", trial_fp="a" * 64)
    _insert_v1_trial(c, None, "E1")
    c.commit()
    c.close()
    with pytest.raises(ValueError, match="NULL or empty trial_fingerprint in research_trials"):
        ExperimentRegistry(db3)

    # 4. Empty trial_fingerprint in research_trials
    db4 = str(tmp_path / "empty_rt_fp.db")
    c = _create_v1_db(db4)
    _insert_v1_trial(c, "", "E1")
    c.commit()
    c.close()
    with pytest.raises(ValueError, match="NULL or empty trial_fingerprint in research_trials"):
        ExperimentRegistry(db4)

    # 5. Cross-table mismatch (same fp, different experiment_id)
    db5 = str(tmp_path / "mm_fp.db")
    c = _create_v1_db(db5)
    _insert_v1_exp(c, "E1", trial_fp="a" * 64)
    _insert_v1_trial(c, "a" * 64, "E2")
    c.commit()
    c.close()
    with pytest.raises(ValueError, match="Cross-table trial_fingerprint mismatch"):
        ExperimentRegistry(db5)

    # 6. Cross-table mismatch (same experiment_id, different fp)
    db6 = str(tmp_path / "mm_exp.db")
    c = _create_v1_db(db6)
    _insert_v1_exp(c, "E1", trial_fp="a" * 64)
    _insert_v1_trial(c, "b" * 64, "E1")
    c.commit()
    c.close()
    with pytest.raises(ValueError, match="Cross-table experiment_id mismatch"):
        ExperimentRegistry(db6)


# ---------------------------------------------------------------------------
# 3. SQLite CHECK Constraint Enforcement (Statuses, NULLs, Partial NULLs, NaN/Inf)
# ---------------------------------------------------------------------------

def test_sqlite_check_constraint_enforces_status_and_metric_rules(tmp_path, git_repo):
    repo_dir, sha = git_repo
    db_path = str(tmp_path / "check_rules.db")
    reg = ExperimentRegistry(db_path, repo_dir=repo_dir)
    fp_ok = reg.register_trial(_make_exp(sha, "EXP-CHECK-1"))

    # Direct SQL tests against the table constraint
    conn = sqlite3.connect(db_path)
    try:
        # Unknown status rejected
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE research_trials SET status='UNKNOWN' WHERE trial_fingerprint=?", (fp_ok,))
        # Non-FAILED with NULL metric rejected
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE research_trials SET net_sharpe=NULL WHERE trial_fingerprint=?", (fp_ok,))
        # FAILED with non-NULL sentinel metrics rejected
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE research_trials SET status='FAILED' WHERE trial_fingerprint=?", (fp_ok,))
        # FAILED with partial NULL metrics rejected
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "UPDATE research_trials SET status='FAILED', net_cagr=NULL, net_sharpe=NULL, "
                "max_drawdown=NULL WHERE trial_fingerprint=?",
                (fp_ok,),
            )
        # Non-finite infinity rejected
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("UPDATE research_trials SET net_cagr=1e999 WHERE trial_fingerprint=?", (fp_ok,))
        # FAILED with 4 NULLs accepted
        conn.execute(
            "UPDATE research_trials SET status='FAILED', net_cagr=NULL, net_sharpe=NULL, "
            "max_drawdown=NULL, deflated_sharpe=NULL WHERE trial_fingerprint=?",
            (fp_ok,),
        )
        conn.commit()
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 4. Atomic Rollback on Migration Fault Injection
# ---------------------------------------------------------------------------

def test_migration_rolls_back_atomically_on_index_creation_failure(tmp_path, monkeypatch):
    db_path = str(tmp_path / "rollback_ddl.db")
    conn = _create_v1_db(db_path)
    _insert_v1_trial(conn, "5" * 64, "EXP-RB-1", status="PASSED_WFA")
    conn.commit()
    conn.close()

    import trading_system.app.research.research_lab as rl

    monkeypatch.setattr(rl, "_FINALIZATION_INTENT_INDEX_DDL", "INVALID SQL SYNTAX;")
    with pytest.raises(sqlite3.OperationalError):
        ExperimentRegistry(db_path)

    # Full rollback: v1 schema, row, and user_version=0 intact
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 0
        rt_sql = conn.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='research_trials'"
        ).fetchone()[0]
        assert "chk_research_trials_status_and_metrics" not in rt_sql
        ev_cols = {r[1] for r in conn.execute("PRAGMA table_info(research_trial_events)").fetchall()}
        assert "finalization_intent_id" not in ev_cols
        assert conn.execute("SELECT COUNT(*) FROM research_trials").fetchone()[0] == 1
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 5. Canonical Intent Hash, Unique Partial Index, Crash Recovery & Concurrency
# ---------------------------------------------------------------------------

def test_intent_hash_determinism_negative_zero_and_sensitivity():
    fp = "a" * 64
    r_pos = compute_trial_result_sha256(status="PASSED_WFA", net_cagr=0.1, net_sharpe=0.0, max_drawdown=-0.1, deflated_sharpe=0.8)
    r_neg = compute_trial_result_sha256(status="PASSED_WFA", net_cagr=0.1, net_sharpe=-0.0, max_drawdown=-0.1, deflated_sharpe=0.8)
    assert r_pos == r_neg

    i_us = compute_finalization_intent_id(
        market="US", run_id="R1", attempt_id="A1", trial_fingerprint=fp,
        status="PASSED_WFA", net_cagr=0.1, net_sharpe=0.0, max_drawdown=-0.1, deflated_sharpe=0.8,
    )
    i_in = compute_finalization_intent_id(
        market="INDIA", run_id="R1", attempt_id="A1", trial_fingerprint=fp,
        status="PASSED_WFA", net_cagr=0.1, net_sharpe=-0.0, max_drawdown=-0.1, deflated_sharpe=0.8,
    )
    i_run2 = compute_finalization_intent_id(
        market="US", run_id="R2", attempt_id="A1", trial_fingerprint=fp,
        status="PASSED_WFA", net_cagr=0.1, net_sharpe=0.0, max_drawdown=-0.1, deflated_sharpe=0.8,
    )
    assert i_us != i_in
    assert i_us != i_run2

    i_fail = compute_finalization_intent_id(
        market="US", run_id="R1", attempt_id="A1", trial_fingerprint=fp,
        status="FAILED", net_cagr=None, net_sharpe=None, max_drawdown=None, deflated_sharpe=None,
    )
    assert i_fail != i_us
    with pytest.raises(ValueError, match="FAIL_CLOSED"):
        compute_finalization_intent_id(
            market="EU", run_id="R1", attempt_id="A1", trial_fingerprint=fp,
            status="FAILED", net_cagr=None, net_sharpe=None, max_drawdown=None, deflated_sharpe=None,
        )


def test_finalization_intent_recovery_and_external_detection_and_partial_unique_index(tmp_path, git_repo):
    repo_dir, sha = git_repo
    db_path = str(tmp_path / "intent.db")
    reg = ExperimentRegistry(db_path, repo_dir=repo_dir)

    exp1 = _make_exp(sha, "EXP-INT-1", params={"lookback": 60})
    fp1 = reg.register_trial(exp1)
    intent1 = compute_finalization_intent_id(
        market="US", run_id="R1", attempt_id="A1", trial_fingerprint=fp1,
        status="PASSED_WFA", net_cagr=0.15, net_sharpe=1.0, max_drawdown=-0.12, deflated_sharpe=0.85,
    )

    # Crash before DB commit: stays PENDING_STARTED (never auto-converted to FAILED)
    assert (
        reg.recover_finalization_state(
            fp1, expected_intent_id=intent1, expected_status="PASSED_WFA",
            expected_metrics=(0.15, 1.0, -0.12, 0.85),
        )
        == "PENDING_STARTED"
    )
    assert reg.get_trial(fp1)["status"] == "STARTED"

    # Commit runner-owned finalization; idempotent retry succeeds
    reg.finalize_trial(
        fp1, status="PASSED_WFA", net_cagr=0.15, net_sharpe=1.0, max_drawdown=-0.12, deflated_sharpe=0.85,
        finalization_intent_id=intent1,
    )
    reg.finalize_trial(
        fp1, status="PASSED_WFA", net_cagr=0.15, net_sharpe=1.0, max_drawdown=-0.12, deflated_sharpe=0.85,
        finalization_intent_id=intent1,
    )
    assert (
        reg.recover_finalization_state(
            fp1, expected_intent_id=intent1, expected_status="PASSED_WFA",
            expected_metrics=(0.15, 1.0, -0.12, 0.85),
        )
        == "COMMITTED_RUNNER_OWNED"
    )

    # Reusing intent1 for a different trial fails closed
    exp2 = _make_exp(sha, "EXP-INT-2", params={"lookback": 90})
    fp2 = reg.register_trial(exp2)
    with pytest.raises(ValueError, match="already used"):
        reg.finalize_trial(
            fp2, status="PASSED_WFA", net_cagr=0.15, net_sharpe=1.0, max_drawdown=-0.12, deflated_sharpe=0.85,
            finalization_intent_id=intent1,
        )

    # Legacy finalization without intent ID writes NULL and is detected as external by runner recovery
    reg.finalize_trial(fp2, status="PASSED_WFA", net_cagr=0.15, net_sharpe=1.0, max_drawdown=-0.12, deflated_sharpe=0.85)
    intent2 = compute_finalization_intent_id(
        market="US", run_id="R1", attempt_id="A2", trial_fingerprint=fp2,
        status="PASSED_WFA", net_cagr=0.15, net_sharpe=1.0, max_drawdown=-0.12, deflated_sharpe=0.85,
    )
    with pytest.raises(ValueError, match="External or mismatched finalization"):
        reg.recover_finalization_state(
            fp2, expected_intent_id=intent2, expected_status="PASSED_WFA",
            expected_metrics=(0.15, 1.0, -0.12, 0.85),
        )

    # Unique partial index blocks duplicate non-NULL intent IDs directly in SQLite while allowing multiple NULLs
    conn = sqlite3.connect(db_path)
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO research_trial_events (trial_fingerprint, event_type, previous_status, new_status, "
                "created_at, finalization_intent_id) VALUES (?, 'FINALIZED', 'STARTED', 'PASSED_WFA', 't', ?)",
                (fp1, intent1),
            )
        # Multiple NULLs succeed
        conn.execute(
            "INSERT INTO research_trial_events (trial_fingerprint, event_type, previous_status, new_status, "
            "created_at, finalization_intent_id) VALUES (?, 'FINALIZED', 'STARTED', 'PASSED_WFA', 't', NULL)",
            (fp2,),
        )
        conn.commit()
    finally:
        conn.close()


def test_concurrent_finalization_attempts_allow_single_committed_event(tmp_path, git_repo):
    repo_dir, sha = git_repo
    reg = ExperimentRegistry(str(tmp_path / "conc_fin.db"), repo_dir=repo_dir)
    fp = reg.register_trial(_make_exp(sha, "EXP-CONC-FIN"))
    intent = compute_finalization_intent_id(
        market="INDIA", run_id="R-CONC", attempt_id="A1", trial_fingerprint=fp,
        status="FAILED", net_cagr=None, net_sharpe=None, max_drawdown=None, deflated_sharpe=None,
    )

    def _run(_i: int):
        reg.finalize_trial(
            fp, status="FAILED", net_cagr=None, net_sharpe=None, max_drawdown=None, deflated_sharpe=None,
            finalization_intent_id=intent,
        )

    with ThreadPoolExecutor(max_workers=4) as ex:
        list(ex.map(_run, range(8)))

    fin_events = [e for e in reg.list_trial_events(fp) if e["event_type"] == "FINALIZED"]
    assert len(fin_events) == 1
    assert fin_events[0]["finalization_intent_id"] == intent
    assert reg.get_trial(fp)["status"] == "FAILED"


# ---------------------------------------------------------------------------
# 6. Exhaustive 6-Boundary DDL Rollback Fault Injection
# ---------------------------------------------------------------------------

def _snapshot_full_db(db_path: str):
    conn = sqlite3.connect(db_path)
    try:
        user_ver = conn.execute("PRAGMA user_version").fetchone()[0]
        master = conn.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_master ORDER BY type ASC, name ASC"
        ).fetchall()
        trials = conn.execute("SELECT * FROM research_trials ORDER BY trial_fingerprint ASC").fetchall()
        events = conn.execute("SELECT * FROM research_trial_events ORDER BY event_id ASC").fetchall()
        exps = conn.execute("SELECT * FROM experiments ORDER BY experiment_id ASC").fetchall()
        return {"user_version": user_ver, "master": master, "trials": trials, "events": events, "exps": exps}
    finally:
        conn.close()


class _FaultInjectingConnProxy:
    """Forwards calls to a real sqlite3.Connection and raises immediately AFTER matching SQL executes."""

    def __init__(self, real_conn: sqlite3.Connection, trigger_substring: str):
        self._conn = real_conn
        self._trigger = trigger_substring
        self._fired = False

    def execute(self, sql: str, *args, **kwargs):
        res = self._conn.execute(sql, *args, **kwargs)
        if not self._fired and self._trigger in sql:
            self._fired = True
            raise RuntimeError(f"SIMULATED_FAULT_AFTER: {self._trigger}")
        return res

    def __getattr__(self, name: str):
        return getattr(self._conn, name)


@pytest.mark.parametrize(
    "boundary_label,trigger_sql",
    [
        ("after_create_table", "CREATE TABLE research_trials_new"),
        ("after_insert_select", "INSERT INTO research_trials_new"),
        ("after_drop_table", "DROP TABLE research_trials;"),
        ("after_alter_rename", "ALTER TABLE research_trials_new RENAME TO research_trials;"),
        ("after_alter_add_column", "ALTER TABLE research_trial_events ADD COLUMN finalization_intent_id TEXT;"),
        ("before_final_commit", "PRAGMA user_version = 2;"),
    ],
)
def test_migration_rolls_back_completely_at_every_ddl_boundary(tmp_path, monkeypatch, boundary_label, trigger_sql):
    db_path = str(tmp_path / f"rb_{boundary_label}.db")
    conn = _create_v1_db(db_path)
    fp = "6" * 64
    _insert_v1_trial(conn, fp, "EXP-RB-FULL", status="PASSED_WFA", metrics=(0.15, 1.05, -0.11, 0.88))
    _insert_v1_exp(conn, "EXP-RB-FULL", status="PASSED_WFA", trial_fp=fp, metrics=(0.15, 1.05, -0.11, 0.88))
    # Also include an unbackfilled legacy row to prove zero duplicate LEGACY_IMPORTED events after retry.
    _insert_v1_exp(conn, "EXP-RB-LEG", status="REJECTED", trial_fp=None, metrics=(-0.02, 0.1, -0.3, 0.05))
    conn.execute(
        """
        INSERT INTO research_trial_events (
            trial_fingerprint, event_type, previous_status, new_status,
            net_cagr, net_sharpe, max_drawdown, deflated_sharpe, created_at
        ) VALUES (?, 'LEGACY_IMPORTED', NULL, 'PASSED_WFA', 0.15, 1.05, -0.11, 0.88, '2025-01-01T00:00:00+00:00')
        """,
        (fp,),
    )
    conn.commit()
    conn.close()

    before = _snapshot_full_db(db_path)
    orig_connect = ExperimentRegistry._connect

    def _faulty_connect(self):
        return _FaultInjectingConnProxy(orig_connect(self), trigger_sql)

    with monkeypatch.context() as m:
        m.setattr(ExperimentRegistry, "_connect", _faulty_connect)
        with pytest.raises(RuntimeError, match="SIMULATED_FAULT_AFTER"):
            ExperimentRegistry(db_path)

    after_rollback = _snapshot_full_db(db_path)
    assert after_rollback == before
    assert after_rollback["user_version"] == 0

    # Subsequent clean migration succeeds completely with no duplicate LEGACY_IMPORTED events.
    reg = ExperimentRegistry(db_path)
    assert reg.unique_trial_count() == 2
    legacy_events = [e for e in reg.list_trial_events() if e["event_type"] == "LEGACY_IMPORTED"]
    assert len(legacy_events) == 2
    c_post = sqlite3.connect(db_path)
    try:
        assert c_post.execute("PRAGMA user_version").fetchone()[0] == 2
        assert c_post.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
    finally:
        c_post.close()


# ---------------------------------------------------------------------------
# 7. Durable FinalizationIntentStore Write-Ahead Crash Recovery
# ---------------------------------------------------------------------------

def test_finalization_intent_store_crash_windows_and_manifest_failure(tmp_path, git_repo):
    from trading_system.app.research.research_lab import FinalizationIntentStore

    repo_dir, sha = git_repo
    db_path = str(tmp_path / "wal_intent.db")
    store_path = str(tmp_path / "intents.json")
    reg = ExperimentRegistry(db_path, repo_dir=repo_dir)
    store = FinalizationIntentStore(store_path)

    exp = _make_exp(sha, "EXP-WAL-1", params={"lookback": 45})
    fp = reg.register_trial(exp)
    assert store.reconcile_with_registry(reg, fp) == "NO_INTENT"

    # Window A: intent durably persisted BEFORE DB finalization commits
    intent_id = store.record_pending_intent(
        market="US",
        run_id="RUN-WAL",
        attempt_id="ATT-1",
        trial_fingerprint=fp,
        status="PASSED_WFA",
        net_cagr=0.16,
        net_sharpe=1.1,
        max_drawdown=-0.10,
        deflated_sharpe=0.90,
    )
    assert store.reconcile_with_registry(reg, fp) == "PENDING_DB_NOT_COMMITTED"
    assert reg.get_trial(fp)["status"] == "STARTED"  # never auto-converted to FAILED

    # Window B: DB finalization commits, process crashes BEFORE manifest mark_committed()
    reg.finalize_trial(
        fp, status="PASSED_WFA", net_cagr=0.16, net_sharpe=1.1, max_drawdown=-0.10, deflated_sharpe=0.90,
        finalization_intent_id=intent_id,
    )
    assert store.reconcile_with_registry(reg, fp) == "COMMITTED_MANIFEST_CLOSURE_INCOMPLETE"

    # Closing the manifest succeeds idempotently
    store.mark_committed(fp, intent_id)
    store.mark_committed(fp, intent_id)
    assert store.reconcile_with_registry(reg, fp) == "COMMITTED_CLOSED"

    # Conflicting intent for same trial fails closed
    with pytest.raises(ValueError, match="Conflicting committed intent"):
        store.record_pending_intent(
            market="US",
            run_id="RUN-WAL",
            attempt_id="ATT-2",
            trial_fingerprint=fp,
            status="FAILED",
            net_cagr=None,
            net_sharpe=None,
            max_drawdown=None,
            deflated_sharpe=None,
        )

    # Ambiguous/external finalization detected via manifest reconcile
    exp2 = _make_exp(sha, "EXP-WAL-2", params={"lookback": 75})
    fp2 = reg.register_trial(exp2)
    store.record_pending_intent(
        market="US",
        run_id="RUN-WAL",
        attempt_id="ATT-1",
        trial_fingerprint=fp2,
        status="PASSED_WFA",
        net_cagr=0.16,
        net_sharpe=1.1,
        max_drawdown=-0.10,
        deflated_sharpe=0.90,
    )
    # External writer finalizes without intent ID
    reg.finalize_trial(fp2, status="PASSED_WFA", net_cagr=0.16, net_sharpe=1.1, max_drawdown=-0.10, deflated_sharpe=0.90)
    with pytest.raises(ValueError, match="External or mismatched finalization"):
        store.reconcile_with_registry(reg, fp2)

    # Manifest failure on disk does not silently succeed
    bad_store = FinalizationIntentStore(str(tmp_path / "not_a_file_dir"))
    (tmp_path / "not_a_file_dir").mkdir()
    with pytest.raises(OSError):
        bad_store.record_pending_intent(
            market="INDIA",
            run_id="R-ERR",
            attempt_id="A1",
            trial_fingerprint=fp2,
            status="FAILED",
            net_cagr=None,
            net_sharpe=None,
            max_drawdown=None,
            deflated_sharpe=None,
        )

