"""
Zero-dependency behavioral validation tests for state-integrity safeguards in
active GitHub Actions workflows (`daily_multi_bot_pipeline.yml` and
`paper_us_qc_long6_alpaca.yml`).
"""

from pathlib import Path
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys

import pytest


REPO_ROOT = Path(__file__).resolve().parents[3]
DAILY_WF = REPO_ROOT / ".github" / "workflows" / "daily_multi_bot_pipeline.yml"
US_WF = REPO_ROOT / ".github" / "workflows" / "paper_us_qc_long6_alpaca.yml"


def _find_bash():
    bash = shutil.which("bash")
    if bash:
        return bash
    git_bash = Path(r"C:\Program Files\Git\bin\bash.exe")
    if git_bash.is_file():
        return str(git_bash)
    return None


def _extract_embedded_python(section: str) -> str:
    match = re.search(r"python - <<'PY'\n(.*?)\n[ \t]*PY", section, re.DOTALL)
    assert match, "Embedded Python validator heredoc not found"
    raw_lines = match.group(1).splitlines()
    non_empty = [ln for ln in raw_lines if ln.strip()]
    min_indent = min(len(ln) - len(ln.lstrip(" ")) for ln in non_empty)
    return "\n".join(ln[min_indent:] if len(ln) >= min_indent else ln for ln in raw_lines)


def _extract_run_block(section: str) -> str:
    match = re.search(r"        run: \|\n(.*)", section, re.DOTALL)
    assert match, "run block not found"
    lines = []
    for ln in match.group(1).splitlines():
        if ln.startswith("          "):
            lines.append(ln[10:])
        elif ln.strip() == "":
            lines.append("")
        else:
            break
    return "\n".join(lines)


def _create_valid_order_db(path: Path, omit_table: str = None, omit_col: tuple = None) -> None:
    if path.exists():
        path.unlink()
    schemas = {
        "paper_orders": [
            "order_id TEXT PRIMARY KEY",
            "request_fingerprint TEXT NOT NULL",
            "symbol TEXT",
            "requested_quantity REAL NOT NULL",
            "cumulative_filled_quantity REAL NOT NULL",
            "remaining_quantity REAL NOT NULL",
            "avg_fill_price REAL NOT NULL",
            "total_fees REAL NOT NULL",
            "status TEXT NOT NULL",
            "reason TEXT",
            "created_at TEXT",
        ],
        "paper_fills": [
            "fill_id TEXT PRIMARY KEY",
            "order_id TEXT NOT NULL",
            "symbol TEXT NOT NULL",
            "fill_qty REAL NOT NULL",
            "fill_price REAL NOT NULL",
            "fill_fees REAL NOT NULL",
            "fill_tax REAL NOT NULL DEFAULT 0.0",
            "created_at TEXT NOT NULL",
        ],
        "paper_cash_events": [
            "event_id TEXT PRIMARY KEY",
            "event_type TEXT NOT NULL",
            "symbol TEXT",
            "amount REAL NOT NULL",
            "event_date TEXT NOT NULL",
            "notes TEXT",
            "created_at TEXT NOT NULL",
        ],
        "journal_heartbeat": [
            "id INTEGER PRIMARY KEY CHECK (id = 1)",
            "updated_at TEXT NOT NULL",
        ],
    }
    conn = sqlite3.connect(str(path))
    try:
        for tbl, cols in schemas.items():
            if tbl == omit_table:
                continue
            filtered = cols
            if omit_col and omit_col[0] == tbl:
                filtered = [c for c in cols if not c.startswith(f"{omit_col[1]} ")]
            conn.execute(f"CREATE TABLE {tbl} ({', '.join(filtered)})")
        conn.commit()
    finally:
        conn.close()


def _write_valid_india_fixture(tmp_path: Path, include_optional_csvs: bool = True, header_only: bool = False) -> Path:
    data = tmp_path / "trading_system" / "data"
    data.mkdir(parents=True, exist_ok=True)
    (data / "etf_gold_state.json").write_text(
        json.dumps(
            {
                "bot_name": "ETF_AND_GOLD_BOT",
                "initial_capital": 80000.0,
                "cash": 19406.77,
                "positions": {"GOLDBEES.NS": {"shares": 178, "entry_price": 111.91}},
                "nav": 77470.46,
                "hwm": 80000.0,
                "days_incubated": 40,
                "status": "HEALTHY_ACTIVE",
                "applied_order_fills": {},
                "applied_fill_ids": [],
                "applied_cash_event_ids": [],
            }
        ),
        encoding="utf-8",
    )
    (data / "bond_cash_state.json").write_text(
        json.dumps(
            {
                "bot_name": "BOND_AND_CASH_BOT",
                "initial_capital": 20000.0,
                "cash": 90.12,
                "positions": {"LIQUIDBEES.NS": {"shares": 20, "entry_price": 1000.0}},
                "nav": 20090.12,
                "hwm": 20090.12,
                "days_incubated": 40,
                "status": "HEALTHY_ACTIVE",
            }
        ),
        encoding="utf-8",
    )
    (data / "manager_state.json").write_text(
        json.dumps(
            {
                "manager_name": "CENTRAL_PORTFOLIO_MANAGER",
                "mode": "PAPER",
                "unitized_nav": 96.8381,
                "hwm_unit_nav": 100.0,
                "combined_fund_nav": 97560.58,
                "is_halted": False,
                "kill_switch_active": False,
                "sleeves": {"primary_sleeve": {}, "reserve_sleeve": {}},
                "cro_status": {"ladder_level": "NORMAL"},
            }
        ),
        encoding="utf-8",
    )
    (data / "cro_state.json").write_text(
        json.dumps(
            {
                "high_water_mark": 102618.17,
                "start_of_day_nav": 97560.58,
                "last_calendar_day": "2026-12-25",
                "last_boss_ping": "2026-12-17T01:17:08+00:00",
                "emergency_halt_active": False,
                "kill_switch_drill_verified": True,
            }
        ),
        encoding="utf-8",
    )
    _create_valid_order_db(data / "etf_gold_orders.db")
    _create_valid_order_db(data / "bond_cash_orders.db")

    trade_hdr = "timestamp,bot,symbol,side,shares,price,trade_value,fees_paid,tax_paid,net_cash_impact,fill_id\n"
    if header_only:
        (data / "etf_gold_trades.csv").write_text(trade_hdr, encoding="utf-8")
        (data / "bond_cash_trades.csv").write_text(trade_hdr, encoding="utf-8")
    else:
        # Include legacy row with empty fill_id and modern row with fill_id
        (data / "etf_gold_trades.csv").write_text(
            trade_hdr
            + "2026-11-15 05:46:43,ETF_AND_GOLD,GOLDBEES.NS,BUY,178,111.91,19919.98,13.65,0.0,19933.63,\n"
            + "2026-12-24 17:20:36,ETF_AND_GOLD,MID150BEES.NS,BUY,1,231.57,231.57,0.16,0.0,231.73,ETF-1\n",
            encoding="utf-8",
        )
        (data / "bond_cash_trades.csv").write_text(
            trade_hdr
            + "2026-11-15 01:44:14,BOND_AND_CASH,LIQUIDBEES.NS,BUY,19,1000.0,19000.0,13.01,0.0,19013.01,\n"
            + "2026-12-24 00:00:00,BOND_AND_CASH,LIQUIDBEES.NS,DIVIDEND_CARRY,0,1000.0,0.0,0.0,0.0,-4.52,CARRY-1\n",
            encoding="utf-8",
        )

    if include_optional_csvs:
        eq_hdr = "timestamp,session_date,nav,cash,holdings_val,hwm\n"
        (data / "etf_gold_equity_log.csv").write_text(eq_hdr, encoding="utf-8")
        (data / "bond_cash_equity_log.csv").write_text(eq_hdr, encoding="utf-8")
        mgr_hdr = "date,session_date,primary_sleeve_nav,reserve_sleeve_nav,combined_fund_nav,nav_per_unit,execution_mode\n"
        (data / "manager_equity_log.csv").write_text(mgr_hdr, encoding="utf-8")

    return data


def _daily_sections():
    content = DAILY_WF.read_text(encoding="utf-8")
    restore_idx = content.index('- name: "Restore Paper State Artifacts from State Branch"')
    preflight_idx = content.index('- name: "Preflight - Register Human Boss Check-In')
    persist_idx = content.index('- name: "Step 4 - Persist All Paper State Artifacts to State Branch"')
    notify_idx = content.index('- name: "Notify Discord on Pipeline Failure"')
    return (
        content[restore_idx:preflight_idx],
        content[preflight_idx:persist_idx],
        content[persist_idx:notify_idx],
    )


def _us_sections():
    content = US_WF.read_text(encoding="utf-8")
    restore_idx = content.index('- name: "Restore US QC_US_LONG6 State from state-shadow-us Branch"')
    run_idx = content.index('- name: "Run QC_US_LONG6 Alpaca Paper Cycle"')
    persist_idx = content.index('- name: "Persist State to state-shadow-us Branch"')
    notify_idx = content.index('- name: "Notify Discord on US Workflow Failure"')
    return (
        content[restore_idx:run_idx],
        content[run_idx:persist_idx],
        content[persist_idx:notify_idx],
    )


def test_daily_multi_bot_workflow_structure_and_guards():
    restore_sec, between_sec, persist_sec = _daily_sections()

    assert "id: restore_state" in restore_sec
    assert "set -euo pipefail" in restore_sec
    assert "|| true" not in restore_sec
    assert 'echo "restored_sha=${RESTORED_SHA}" >> "$GITHUB_OUTPUT"' in restore_sec
    assert 'echo "restored_sha=" >> "$GITHUB_OUTPUT"' in restore_sec
    assert "git ls-remote --exit-code --heads origin state" in restore_sec
    for req in (
        "trading_system/data/etf_gold_state.json",
        "trading_system/data/etf_gold_orders.db",
        "trading_system/data/etf_gold_trades.csv",
        "trading_system/data/bond_cash_state.json",
        "trading_system/data/bond_cash_orders.db",
        "trading_system/data/bond_cash_trades.csv",
        "trading_system/data/manager_state.json",
        "trading_system/data/cro_state.json",
    ):
        assert req in restore_sec
    assert "FATAL: Required state file missing on origin/state" in restore_sec

    # Failed restore/validation stops the job before either bot runs
    assert "continue-on-error" not in restore_sec
    assert "continue-on-error" not in between_sec

    # Persist must verify captured restored_sha, never rebase over stale state, never force-push
    assert "if: success() && steps.restore_state.outcome == 'success'" in persist_sec
    assert "RESTORED_SHA: ${{ steps.restore_state.outputs.restored_sha }}" in persist_sec
    assert "set -euo pipefail" in persist_sec
    assert "Stale-state overwrite blocked" in persist_sec
    assert "Refusing to initialize replacement state repo" in persist_sec
    assert "if git clone" not in persist_sec
    assert "git pull --rebase" not in persist_sec
    assert "--force" not in persist_sec


def test_india_validator_accepts_valid_and_legacy_states(tmp_path):
    restore_sec, _, _ = _daily_sections()
    code = _extract_embedded_python(restore_sec)

    # Full valid state with legacy empty fill_id row + optional equity logs
    _write_valid_india_fixture(tmp_path / "full", include_optional_csvs=True, header_only=False)
    res_full = subprocess.run([sys.executable, "-c", code], cwd=str(tmp_path / "full"), capture_output=True, text=True)
    assert res_full.returncode == 0, res_full.stderr

    # Legitimate empty header-only CSVs, optional equity logs absent, optional JSON fields absent
    _write_valid_india_fixture(tmp_path / "legacy", include_optional_csvs=False, header_only=True)
    res_leg = subprocess.run([sys.executable, "-c", code], cwd=str(tmp_path / "legacy"), capture_output=True, text=True)
    assert res_leg.returncode == 0, res_leg.stderr


@pytest.mark.parametrize(
    "mutator",
    [
        "missing_etf_json",
        "empty_cro_json",
        "truncated_manager_json",
        "non_dict_etf_json",
        "wrong_bot_name",
        "wrong_manager_mode",
        "bool_as_nav",
        "negative_cash",
        "missing_emergency_halt",
        "corrupt_sqlite_db",
        "missing_sqlite_table",
        "missing_sqlite_column",
        "missing_trades_csv",
        "empty_trades_csv",
        "missing_trades_header_col",
        "bad_trades_row_width",
        "non_numeric_trade_price",
        "duplicate_fill_id",
        "bad_optional_equity_header",
        "bad_optional_equity_row_width",
    ],
)
def test_india_validator_rejects_corrupt_or_incompatible_state(tmp_path, mutator):
    restore_sec, _, _ = _daily_sections()
    code = _extract_embedded_python(restore_sec)
    data = _write_valid_india_fixture(tmp_path)

    if mutator == "missing_etf_json":
        (data / "etf_gold_state.json").unlink()
    elif mutator == "empty_cro_json":
        (data / "cro_state.json").write_text("", encoding="utf-8")
    elif mutator == "truncated_manager_json":
        (data / "manager_state.json").write_text('{"manager_name": "CENTRAL', encoding="utf-8")
    elif mutator == "non_dict_etf_json":
        (data / "etf_gold_state.json").write_text("[]", encoding="utf-8")
    elif mutator == "wrong_bot_name":
        obj = json.loads((data / "etf_gold_state.json").read_text(encoding="utf-8"))
        obj["bot_name"] = "WRONG_BOT"
        (data / "etf_gold_state.json").write_text(json.dumps(obj), encoding="utf-8")
    elif mutator == "wrong_manager_mode":
        obj = json.loads((data / "manager_state.json").read_text(encoding="utf-8"))
        obj["mode"] = "LIVE"
        (data / "manager_state.json").write_text(json.dumps(obj), encoding="utf-8")
    elif mutator == "bool_as_nav":
        obj = json.loads((data / "etf_gold_state.json").read_text(encoding="utf-8"))
        obj["nav"] = True
        (data / "etf_gold_state.json").write_text(json.dumps(obj), encoding="utf-8")
    elif mutator == "negative_cash":
        obj = json.loads((data / "bond_cash_state.json").read_text(encoding="utf-8"))
        obj["cash"] = -1.0
        (data / "bond_cash_state.json").write_text(json.dumps(obj), encoding="utf-8")
    elif mutator == "missing_emergency_halt":
        obj = json.loads((data / "cro_state.json").read_text(encoding="utf-8"))
        del obj["emergency_halt_active"]
        (data / "cro_state.json").write_text(json.dumps(obj), encoding="utf-8")
    elif mutator == "corrupt_sqlite_db":
        (data / "etf_gold_orders.db").write_bytes(b"not a sqlite database file")
    elif mutator == "missing_sqlite_table":
        _create_valid_order_db(data / "bond_cash_orders.db", omit_table="paper_fills")
    elif mutator == "missing_sqlite_column":
        _create_valid_order_db(data / "etf_gold_orders.db", omit_col=("paper_orders", "request_fingerprint"))
    elif mutator == "missing_trades_csv":
        (data / "etf_gold_trades.csv").unlink()
    elif mutator == "empty_trades_csv":
        (data / "bond_cash_trades.csv").write_text("", encoding="utf-8")
    elif mutator == "missing_trades_header_col":
        (data / "etf_gold_trades.csv").write_text("timestamp,bot,symbol\n", encoding="utf-8")
    elif mutator == "bad_trades_row_width":
        (data / "etf_gold_trades.csv").write_text(
            "timestamp,bot,symbol,side,shares,price,trade_value,fees_paid,tax_paid,net_cash_impact,fill_id\n"
            "2026-12-24,ETF,GOLDBEES.NS\n",
            encoding="utf-8",
        )
    elif mutator == "non_numeric_trade_price":
        (data / "etf_gold_trades.csv").write_text(
            "timestamp,bot,symbol,side,shares,price,trade_value,fees_paid,tax_paid,net_cash_impact,fill_id\n"
            "2026-12-24,ETF,GOLDBEES.NS,BUY,1,nan,100.0,0.0,0.0,100.0,F1\n",
            encoding="utf-8",
        )
    elif mutator == "duplicate_fill_id":
        hdr = "timestamp,bot,symbol,side,shares,price,trade_value,fees_paid,tax_paid,net_cash_impact,fill_id\n"
        row = "2026-12-24,ETF,GOLDBEES.NS,BUY,1,100.0,100.0,0.0,0.0,100.0,DUP-1\n"
        (data / "etf_gold_trades.csv").write_text(hdr + row + row, encoding="utf-8")
    elif mutator == "bad_optional_equity_header":
        (data / "manager_equity_log.csv").write_text("wrong,header\n", encoding="utf-8")
    elif mutator == "bad_optional_equity_row_width":
        (data / "etf_gold_equity_log.csv").write_text(
            "timestamp,session_date,nav,cash,holdings_val,hwm\n2026-12-24,2026-12-24,100\n",
            encoding="utf-8",
        )

    res = subprocess.run([sys.executable, "-c", code], cwd=str(tmp_path), capture_output=True, text=True)
    assert res.returncode != 0, f"Expected failure for {mutator}, got exit 0"


def _init_bare_state_repo(tmp_path: Path, branch: str, initial_files: dict = None):
    bare = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    if initial_files is None:
        return bare, ""
    seed = tmp_path / "seed"
    subprocess.run(["git", "init", str(seed)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.name", "test"], check=True)
    subprocess.run(["git", "-C", str(seed), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(seed), "checkout", "-b", branch], check=True, capture_output=True)
    for rel, content in initial_files.items():
        fp = seed / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        fp.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(seed), "add", "."], check=True)
    subprocess.run(["git", "-C", str(seed), "commit", "-m", "seed"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed), "remote", "add", "origin", str(bare)], check=True)
    subprocess.run(["git", "-C", str(seed), "push", "origin", branch], check=True, capture_output=True)
    sha = subprocess.check_output(["git", "-C", str(bare), "rev-parse", f"refs/heads/{branch}"], text=True).strip()
    return bare, sha


def _advance_bare_state_repo(bare: Path, tmp_path: Path, branch: str, rel: str, content: str) -> str:
    upd = tmp_path / "advance"
    subprocess.run(["git", "clone", "--branch", branch, str(bare), str(upd)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(upd), "config", "user.name", "other"], check=True)
    subprocess.run(["git", "-C", str(upd), "config", "user.email", "other@example.com"], check=True)
    fp = upd / rel
    fp.parent.mkdir(parents=True, exist_ok=True)
    fp.write_text(content, encoding="utf-8")
    subprocess.run(["git", "-C", str(upd), "add", "."], check=True)
    subprocess.run(["git", "-C", str(upd), "commit", "-m", "newer"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(upd), "push", "origin", branch], check=True, capture_output=True)
    return subprocess.check_output(["git", "-C", str(bare), "rev-parse", f"refs/heads/{branch}"], text=True).strip()


def _run_persist_script(persist_sec: str, ws: Path, repo_url: str, restored_sha: str, tmp_clone_dir: Path, branch: str):
    bash = _find_bash()
    if not bash:
        pytest.skip("bash not available on host")
    script = _extract_run_block(persist_sec)
    # Redirect hardcoded remote URL and temp clone path to isolated test paths
    url_posix = repo_url.replace("\\", "/") if not repo_url.startswith("file://") else repo_url
    clone_posix = tmp_clone_dir.as_posix()
    script = re.sub(r'REPO_URL="[^"]+"', f'REPO_URL="{url_posix}"', script)
    script = script.replace("/tmp/state_repo", clone_posix)
    script = script.replace("/tmp/us_state_repo", clone_posix)
    script = script.replace("${{ github.workspace }}", ws.as_posix())
    script = script.replace("git config --global", "git config")
    # Remove any accidental home-dir git config error on windows if cwd isn't a repo
    script = "cd '" + ws.as_posix() + "'\n" + script.replace("git config user.name", "true #").replace("git config user.email", "true #")
    env = os.environ.copy()
    env["RESTORED_SHA"] = restored_sha
    env["GIT_AUTHOR_NAME"] = "ci-test"
    env["GIT_AUTHOR_EMAIL"] = "ci@example.com"
    env["GIT_COMMITTER_NAME"] = "ci-test"
    env["GIT_COMMITTER_EMAIL"] = "ci@example.com"
    return subprocess.run([bash, "-c", script], cwd=str(ws), env=env, capture_output=True, text=True)


def test_daily_persist_blocks_stale_overwrite_and_permits_matching_sha(tmp_path):
    _, _, persist_sec = _daily_sections()
    ws = tmp_path / "ws"
    (ws / "trading_system" / "data").mkdir(parents=True)
    (ws / "trading_system" / "data" / "etf_gold_state.json").write_text('{"v": 2}\n', encoding="utf-8")
    (ws / "trading_system" / "data" / "etf_gold_orders.db").write_bytes(b"sqlite-placeholder")

    bare, seed_sha = _init_bare_state_repo(
        tmp_path,
        "state",
        {
            "trading_system/data/etf_gold_state.json": '{"v": 1}\n',
            "trading_system/data/etf_gold_orders.db": "sqlite-placeholder",
        },
    )
    repo_url = bare.resolve().as_uri()

    # 1. Matching SHA permits fast-forward persistence
    r_ok = _run_persist_script(persist_sec, ws, repo_url, seed_sha, tmp_path / "clone_ok", "state")
    assert r_ok.returncode == 0, f"stdout={r_ok.stdout}\nstderr={r_ok.stderr}"
    new_sha = subprocess.check_output(["git", "-C", str(bare), "rev-parse", "refs/heads/state"], text=True).strip()
    assert new_sha != seed_sha

    # 2. Stale SHA (remote advanced since restore) blocks persistence and leaves remote intact
    newer_sha = _advance_bare_state_repo(bare, tmp_path / "adv", "state", "trading_system/data/etf_gold_state.json", '{"v": 99}\n')
    (ws / "trading_system" / "data" / "etf_gold_state.json").write_text('{"v": 3}\n', encoding="utf-8")
    r_stale = _run_persist_script(persist_sec, ws, repo_url, new_sha, tmp_path / "clone_stale", "state")
    assert r_stale.returncode != 0
    assert "Stale-state overwrite blocked" in (r_stale.stdout + r_stale.stderr)
    remote_after = subprocess.check_output(["git", "-C", str(bare), "rev-parse", "refs/heads/state"], text=True).strip()
    assert remote_after == newer_sha

    # 3. Empty restored SHA when remote branch now exists blocks persistence
    r_race = _run_persist_script(persist_sec, ws, repo_url, "", tmp_path / "clone_race", "state")
    assert r_race.returncode != 0
    assert "appeared after restore" in (r_race.stdout + r_race.stderr)

    # 4. Inaccessible remote (auth/network failure) refuses to initialize fresh state
    r_fail = _run_persist_script(persist_sec, ws, str((tmp_path / "nonexistent.git").resolve().as_uri()), seed_sha, tmp_path / "clone_fail", "state")
    assert r_fail.returncode != 0
    assert "Refusing to initialize replacement state repo" in (r_fail.stdout + r_fail.stderr)


def test_us_alpaca_workflow_state_integrity_validator_and_stale_guard(tmp_path):
    restore_sec, _, persist_sec = _us_sections()

    assert "id: restore_state" in restore_sec
    assert "set -euo pipefail" in restore_sec
    assert "|| true" not in restore_sec
    assert 'echo "restored_sha=${RESTORED_SHA}" >> "$GITHUB_OUTPUT"' in restore_sec
    assert "git ls-remote --exit-code --heads origin state-shadow-us" in restore_sec
    assert "Required state file missing on state-shadow-us" in restore_sec
    assert "if: always() && steps.restore_state.outcome == 'success'" in persist_sec
    assert "RESTORED_SHA: ${{ steps.restore_state.outputs.restored_sha }}" in persist_sec
    assert "Stale-state overwrite blocked" in persist_sec
    assert "Refusing to initialize replacement state repo" in persist_sec
    assert "if git clone" not in persist_sec
    assert "--force" not in persist_sec

    validator_code = _extract_embedded_python(restore_sec)

    def _run_val(payload):
        data_dir = tmp_path / "val" / "trading_system" / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        sf = data_dir / "us_qc_long6_state.json"
        if payload is None:
            if sf.exists():
                sf.unlink()
        else:
            sf.write_text(payload, encoding="utf-8")
        return subprocess.run([sys.executable, "-c", validator_code], cwd=str(tmp_path / "val"), capture_output=True, text=True)

    valid_v2 = {
        "schema_version": 2,
        "migration_status": "MIGRATED",
        "strategy_id": "QC_US_LONG6_ALPACA_PAPER",
        "last_rebal_ym": "2026-12",
        "risk_off": False,
        "rebal_pending": False,
        "hwm": 100000.0,
    }
    assert _run_val(json.dumps(valid_v2)).returncode == 0
    for bad in (
        None,
        "",
        "{bad",
        json.dumps({**valid_v2, "migration_status": "PENDING_MANUAL_REVIEW"}),
        json.dumps({**valid_v2, "risk_off": "false"}),
        json.dumps({**valid_v2, "hwm": -5.0}),
        json.dumps({**valid_v2, "last_rebal_ym": "2026-99"}),
    ):
        assert _run_val(bad).returncode != 0

    # Behavioral stale-overwrite test against real bare repo
    ws = tmp_path / "us_ws"
    (ws / "trading_system" / "data").mkdir(parents=True)
    (ws / "trading_system" / "data" / "us_qc_long6_state.json").write_text(json.dumps(valid_v2), encoding="utf-8")
    bare, seed_sha = _init_bare_state_repo(
        tmp_path / "us_git",
        "state-shadow-us",
        {"trading_system/data/us_qc_long6_state.json": '{"old": true}\n'},
    )
    repo_url = bare.resolve().as_uri()
    newer_sha = _advance_bare_state_repo(
        bare, tmp_path / "us_adv", "state-shadow-us", "trading_system/data/us_qc_long6_state.json", '{"newer": true}\n'
    )
    r_stale = _run_persist_script(persist_sec, ws, repo_url, seed_sha, tmp_path / "us_clone_stale", "state-shadow-us")
    assert r_stale.returncode != 0
    assert "Stale-state overwrite blocked" in (r_stale.stdout + r_stale.stderr)
    remote_after = subprocess.check_output(["git", "-C", str(bare), "rev-parse", "refs/heads/state-shadow-us"], text=True).strip()
    assert remote_after == newer_sha
