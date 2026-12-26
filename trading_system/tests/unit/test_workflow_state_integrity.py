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
        "missing_fill_id_column",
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
    elif mutator == "missing_fill_id_column":
        (data / "etf_gold_trades.csv").write_text(
            "timestamp,bot,symbol,side,shares,price,trade_value,fees_paid,tax_paid,net_cash_impact\n"
            "2026-12-24,ETF,GOLDBEES.NS,BUY,1,100.0,100.0,0.0,0.0,100.0\n",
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
    return _run_persist_script_with_env(persist_sec, ws, repo_url, restored_sha, tmp_clone_dir)


def _real_git() -> str:
    git = shutil.which("git")
    assert git, "git must be installed"
    return git


def _make_git_shim(
    shim_dir: Path,
    log_file: Path,
    fail_clone: bool = False,
    advance_before_push: tuple = None,
) -> Path:
    """Create a bash git wrapper that records invocations and optionally injects faults."""
    shim_dir.mkdir(parents=True, exist_ok=True)
    real_git_posix = Path(_real_git()).as_posix()
    log_posix = log_file.as_posix()
    adv_block = ""
    if advance_before_push is not None:
        bare_posix, branch, rel, content = advance_before_push
        adv_dir_posix = (shim_dir / "_adv_clone").as_posix()
        adv_block = f"""
if [ "$1" = "push" ] && [ ! -f "{shim_dir.as_posix()}/.advanced" ]; then
  touch "{shim_dir.as_posix()}/.advanced"
  "{real_git_posix}" clone --branch "{branch}" "{bare_posix}" "{adv_dir_posix}" >/dev/null 2>&1
  "{real_git_posix}" -C "{adv_dir_posix}" config user.name other
  "{real_git_posix}" -C "{adv_dir_posix}" config user.email other@example.com
  mkdir -p "$(dirname "{adv_dir_posix}/{rel}")"
  printf '%s' '{content}' > "{adv_dir_posix}/{rel}"
  "{real_git_posix}" -C "{adv_dir_posix}" add .
  "{real_git_posix}" -C "{adv_dir_posix}" commit -m "concurrent remote update" >/dev/null 2>&1
  "{real_git_posix}" -C "{adv_dir_posix}" push origin "{branch}" >/dev/null 2>&1
fi
"""
    clone_block = ""
    if fail_clone:
        clone_block = """
if [ "$1" = "clone" ]; then
  echo "fatal: simulated clone failure after ls-remote" >&2
  exit 128
fi
"""
    shim = shim_dir / "git"
    shim.write_text(
        f"""#!/usr/bin/env bash
printf '%s\\n' "$*" >> "{log_posix}"
{clone_block}{adv_block}exec "{real_git_posix}" "$@"
""",
        encoding="utf-8",
    )
    os.chmod(shim, 0o755)
    return shim_dir


def _run_persist_script_with_env(
    persist_sec: str,
    ws: Path,
    repo_url: str,
    restored_sha: str,
    tmp_clone_dir: Path,
    extra_path: Path = None,
):
    bash = _find_bash()
    if not bash:
        pytest.skip("bash not available on host")
    script = _extract_run_block(persist_sec)
    url_posix = repo_url.replace("\\", "/") if not repo_url.startswith("file://") else repo_url
    clone_posix = tmp_clone_dir.as_posix()
    script = re.sub(r'REPO_URL="[^"]+"', f'REPO_URL="{url_posix}"', script)
    script = script.replace("/tmp/state_repo", clone_posix)
    script = script.replace("/tmp/us_state_repo", clone_posix)
    script = script.replace("${{ github.workspace }}", ws.as_posix())
    script = script.replace("git config --global", "true #")
    shim_prefix = ""
    if extra_path is not None:
        shim_file = (extra_path / "git").as_posix()
        shim_prefix = f"git() {{ bash '{shim_file}' \"$@\"; }}\nexport -f git\n"
    script = (
        shim_prefix
        + "cd '"
        + ws.as_posix()
        + "'\n"
        + script.replace("git config user.name", "true #").replace("git config user.email", "true #")
    )
    py_shim_dir = tmp_clone_dir.parent / "_py_shim_persist"
    py_shim_dir.mkdir(parents=True, exist_ok=True)
    py_shim = py_shim_dir / "python"
    py_shim.write_text(f'#!/usr/bin/env bash\nexec "{Path(sys.executable).as_posix()}" "$@"\n', encoding="utf-8")
    os.chmod(py_shim, 0o755)
    py_dir = Path(sys.executable).parent

    script_file = tmp_clone_dir.parent / f"_persist_{tmp_clone_dir.name}.sh"
    script_file.write_text(script + "\n", encoding="utf-8", newline="\n")
    env = os.environ.copy()
    env["PATH"] = f"{py_shim_dir}{os.pathsep}{py_dir}{os.pathsep}{env.get('PATH', '')}"
    env["RESTORED_SHA"] = restored_sha
    env["GIT_AUTHOR_NAME"] = "ci-test"
    env["GIT_AUTHOR_EMAIL"] = "ci@example.com"
    env["GIT_COMMITTER_NAME"] = "ci-test"
    env["GIT_COMMITTER_EMAIL"] = "ci@example.com"
    return subprocess.run([bash, script_file.as_posix()], cwd=str(ws), env=env, capture_output=True, text=True)


def _assert_no_force_push_logged(log_file: Path) -> None:
    assert log_file.is_file(), f"Git shim log missing: {log_file} (shim was not invoked)"
    lines = log_file.read_text(encoding="utf-8").splitlines()
    assert lines, f"Git shim log is empty: {log_file}"
    for line in lines:
        tokens = line.split()
        if tokens and tokens[0] == "push":
            for bad_flag in ("--force", "-f", "--force-with-lease"):
                assert bad_flag not in tokens, f"Forbidden force-push flag {bad_flag!r} in: {line}"


def _write_valid_us_fixture(ws: Path, state_overrides: dict = None, header_only: bool = True) -> Path:
    data = ws / "trading_system" / "data"
    data.mkdir(parents=True, exist_ok=True)
    state = {
        "schema_version": 2,
        "migration_status": "NOT_REQUIRED",
        "strategy_id": "QC_US_LONG6_ALPACA_PAPER",
        "last_rebal_ym": "2026-12",
        "risk_off": False,
        "rebal_pending": False,
        "hwm": 100000.0,
    }
    if state_overrides:
        state.update(state_overrides)
    (data / "us_qc_long6_state.json").write_text(json.dumps(state), encoding="utf-8")
    trade_hdr = "timestamp,session_date,mode,symbol,side,quantity,price_hint,status,order_id\n"
    if header_only:
        (data / "us_qc_long6_trades.csv").write_text(trade_hdr, encoding="utf-8")
    else:
        (data / "us_qc_long6_trades.csv").write_text(
            trade_hdr + "2026-12-24 16:00:00,2026-12-24,MOM,SPY,buy,1,500.0,SUBMITTED,ord-1\n",
            encoding="utf-8",
        )
    return data


def _prepare_persist_ws(
    tmp_path: Path,
    workflow_kind: str,
    tag: str,
    state_payload: str = None,
    complete_fresh: bool = False,
) -> Path:
    ws = tmp_path / f"ws_{workflow_kind}_{tag}"
    if workflow_kind == "daily":
        data = _write_valid_india_fixture(ws, include_optional_csvs=False, header_only=True)
        if state_payload is not None and state_payload.strip().startswith("{"):
            obj = json.loads((data / "etf_gold_state.json").read_text(encoding="utf-8"))
            extra = json.loads(state_payload)
            if "bot_name" in extra:
                obj = extra
            else:
                obj["nav"] = float(obj["nav"]) + len(json.dumps(extra))
            (data / "etf_gold_state.json").write_text(json.dumps(obj), encoding="utf-8")
    else:
        overrides = None
        if state_payload is not None and state_payload.strip().startswith("{"):
            extra = json.loads(state_payload)
            if "strategy_id" in extra:
                overrides = extra
            else:
                overrides = {"hwm": 100000.0 + len(json.dumps(extra))}
        _write_valid_us_fixture(ws, state_overrides=overrides, header_only=True)
    return ws


def _workflow_persist_cfg(workflow_kind: str):
    if workflow_kind == "daily":
        _, _, persist_sec = _daily_sections()
        return persist_sec, "state", "trading_system/data/etf_gold_state.json", {
            "trading_system/data/etf_gold_state.json": '{"v": 1}\n',
            "trading_system/data/etf_gold_orders.db": "sqlite-placeholder",
        }
    _, _, persist_sec = _us_sections()
    return persist_sec, "state-shadow-us", "trading_system/data/us_qc_long6_state.json", {
        "trading_system/data/us_qc_long6_state.json": '{"v": 1}\n',
    }


@pytest.mark.parametrize("workflow_kind", ["daily", "us"])
def test_persist_push_rejected_when_remote_advances_after_sha_check(tmp_path, workflow_kind):
    persist_sec, branch, state_rel, initial_files = _workflow_persist_cfg(workflow_kind)
    ws = _prepare_persist_ws(tmp_path, workflow_kind, "race_push", '{"v": 2}\n')
    bare, seed_sha = _init_bare_state_repo(tmp_path / "repo", branch, initial_files)
    repo_url = bare.resolve().as_uri()
    log_file = tmp_path / "git_calls.log"
    shim_dir = _make_git_shim(
        tmp_path / "shim",
        log_file,
        advance_before_push=(bare.resolve().as_uri(), branch, state_rel, '{"v": 999}\n'),
    )
    res = _run_persist_script_with_env(persist_sec, ws, repo_url, seed_sha, tmp_path / "clone", extra_path=shim_dir)
    assert res.returncode != 0, f"Expected non-fast-forward rejection; stdout={res.stdout}"
    _assert_no_force_push_logged(log_file)
    remote_content = subprocess.check_output(
        ["git", "-C", str(bare), "show", f"{branch}:{state_rel}"], text=True
    )
    assert remote_content == '{"v": 999}\n'


@pytest.mark.parametrize("workflow_kind", ["daily", "us"])
def test_persist_clone_failure_does_not_create_replacement_repo(tmp_path, workflow_kind):
    persist_sec, branch, _, initial_files = _workflow_persist_cfg(workflow_kind)
    ws = _prepare_persist_ws(tmp_path, workflow_kind, "clone_fail")
    bare, seed_sha = _init_bare_state_repo(tmp_path / "repo", branch, initial_files)
    repo_url = bare.resolve().as_uri()
    log_file = tmp_path / "git_calls.log"
    shim_dir = _make_git_shim(tmp_path / "shim", log_file, fail_clone=True)
    clone_dir = tmp_path / "clone_target"
    res = _run_persist_script_with_env(persist_sec, ws, repo_url, seed_sha, clone_dir, extra_path=shim_dir)
    assert res.returncode != 0
    assert not (clone_dir / ".git").exists(), "Replacement repository must not be created after clone failure"
    _assert_no_force_push_logged(log_file)
    remote_after = subprocess.check_output(
        ["git", "-C", str(bare), "rev-parse", f"refs/heads/{branch}"], text=True
    ).strip()
    assert remote_after == seed_sha


@pytest.mark.parametrize("workflow_kind", ["daily", "us"])
def test_persist_fresh_init_when_branch_genuinely_absent(tmp_path, workflow_kind):
    persist_sec, branch, state_rel, _ = _workflow_persist_cfg(workflow_kind)
    ws = tmp_path / f"ws_{workflow_kind}_fresh_init"
    if workflow_kind == "daily":
        _write_valid_india_fixture(ws, include_optional_csvs=False, header_only=True)
        expected_files = (
            "trading_system/data/etf_gold_state.json",
            "trading_system/data/etf_gold_orders.db",
            "trading_system/data/etf_gold_trades.csv",
            "trading_system/data/bond_cash_state.json",
            "trading_system/data/bond_cash_orders.db",
            "trading_system/data/bond_cash_trades.csv",
            "trading_system/data/manager_state.json",
            "trading_system/data/cro_state.json",
        )
        restore_sec = _daily_sections()[0]
    else:
        data = ws / "trading_system" / "data"
        data.mkdir(parents=True, exist_ok=True)
        (data / "us_qc_long6_state.json").write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "migration_status": "NOT_REQUIRED",
                    "strategy_id": "QC_US_LONG6_ALPACA_PAPER",
                    "last_rebal_ym": None,
                    "risk_off": False,
                    "rebal_pending": False,
                    "hwm": 100000.0,
                }
            ),
            encoding="utf-8",
        )
        # Valid header-only trade CSV when no trades have executed yet
        (data / "us_qc_long6_trades.csv").write_text(
            "timestamp,session_date,mode,symbol,side,quantity,price_hint,status,order_id\n",
            encoding="utf-8",
        )
        expected_files = (
            "trading_system/data/us_qc_long6_state.json",
            "trading_system/data/us_qc_long6_trades.csv",
        )
        restore_sec = _us_sections()[0]

    bare, seed_sha = _init_bare_state_repo(tmp_path / "repo", branch, initial_files=None)
    assert seed_sha == ""
    repo_url = bare.resolve().as_uri()
    log_file = tmp_path / "git_calls.log"
    shim_dir = _make_git_shim(tmp_path / "shim", log_file)
    res = _run_persist_script_with_env(persist_sec, ws, repo_url, "", tmp_path / "clone_fresh", extra_path=shim_dir)
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
    _assert_no_force_push_logged(log_file)
    created_sha = subprocess.check_output(
        ["git", "-C", str(bare), "rev-parse", f"refs/heads/{branch}"], text=True
    ).strip()
    assert created_sha

    for req in expected_files:
        chk = subprocess.run(["git", "-C", str(bare), "cat-file", "-e", f"{branch}:{req}"], capture_output=True)
        assert chk.returncode == 0, f"Fresh state branch missing required artifact: {req}"

    # Verify a subsequent restore against the newly created branch succeeds and passes validation
    ws_next = tmp_path / f"ws_{workflow_kind}_next_restore"
    ws_next.mkdir()
    r_next, bot_ran = _run_restore_chained_with_bot_sentinel(restore_sec, bare, branch, ws_next, tmp_path / "next_run")
    assert r_next.returncode == 0, f"Second restore failed:\nstdout={r_next.stdout}\nstderr={r_next.stderr}"
    assert bot_ran, "Second restore should validate the fresh branch and allow bot execution"
    gh_out = (tmp_path / "next_run" / "github_output.txt").read_text(encoding="utf-8")
    assert f"restored_sha={created_sha}" in gh_out


@pytest.mark.parametrize(
    "workflow_kind,missing_rel",
    [
        ("daily", "trading_system/data/etf_gold_trades.csv"),
        ("daily", "trading_system/data/bond_cash_trades.csv"),
        ("daily", "trading_system/data/manager_state.json"),
        ("us", "trading_system/data/us_qc_long6_trades.csv"),
        ("us", "trading_system/data/us_qc_long6_state.json"),
    ],
)
def test_persist_fresh_init_rejects_incomplete_core_artifacts(tmp_path, workflow_kind, missing_rel):
    persist_sec, branch, _, _ = _workflow_persist_cfg(workflow_kind)
    ws = tmp_path / f"ws_incomplete_{workflow_kind}"
    if workflow_kind == "daily":
        _write_valid_india_fixture(ws, include_optional_csvs=False, header_only=True)
    else:
        data = ws / "trading_system" / "data"
        data.mkdir(parents=True, exist_ok=True)
        (data / "us_qc_long6_state.json").write_text(
            json.dumps(
                {
                    "schema_version": 2,
                    "migration_status": "NOT_REQUIRED",
                    "strategy_id": "QC_US_LONG6_ALPACA_PAPER",
                    "last_rebal_ym": None,
                    "risk_off": False,
                    "rebal_pending": False,
                    "hwm": 100000.0,
                }
            ),
            encoding="utf-8",
        )
        (data / "us_qc_long6_trades.csv").write_text(
            "timestamp,session_date,mode,symbol,side,quantity,price_hint,status,order_id\n",
            encoding="utf-8",
        )
    (ws / missing_rel).unlink()

    bare, seed_sha = _init_bare_state_repo(tmp_path / "repo_inc", branch, initial_files=None)
    assert seed_sha == ""
    res = _run_persist_script_with_env(persist_sec, ws, bare.resolve().as_uri(), "", tmp_path / "clone_inc")
    assert res.returncode != 0, f"Expected incomplete fresh-init failure for missing {missing_rel}; stdout={res.stdout}"
    assert missing_rel in (res.stdout + res.stderr).replace("\\", "/")
    ls_chk = subprocess.run(
        ["git", "-C", str(bare), "rev-parse", "--verify", f"refs/heads/{branch}"], capture_output=True
    )
    assert ls_chk.returncode != 0, "Incomplete fresh init must not create remote state branch"


@pytest.mark.parametrize(
    "bad_case",
    ["malformed_json", "corrupt_sqlite", "invalid_trades_csv", "missing_trades_csv", "missing_fill_id_column", "duplicate_fill_id"],
)
def test_persist_rejects_invalid_india_artifacts(tmp_path, bad_case):
    _, _, persist_sec = _daily_sections()
    ws = tmp_path / f"ws_bad_india_{bad_case}"
    data = _write_valid_india_fixture(ws, include_optional_csvs=False, header_only=False)
    if bad_case == "malformed_json":
        (data / "etf_gold_state.json").write_text("{truncated", encoding="utf-8")
    elif bad_case == "corrupt_sqlite":
        (data / "bond_cash_orders.db").write_bytes(b"corrupt-sqlite-bytes")
    elif bad_case == "invalid_trades_csv":
        (data / "etf_gold_trades.csv").write_text("wrong,header\n1,2\n", encoding="utf-8")
    elif bad_case == "missing_trades_csv":
        (data / "bond_cash_trades.csv").unlink()
    elif bad_case == "missing_fill_id_column":
        (data / "bond_cash_trades.csv").write_text(
            "timestamp,bot,symbol,side,shares,price,trade_value,fees_paid,tax_paid,net_cash_impact\n"
            "2026-12-24,BOND,LIQUIDBEES.NS,BUY,1,1000.0,1000.0,0.0,0.0,1000.0\n",
            encoding="utf-8",
        )
    elif bad_case == "duplicate_fill_id":
        hdr = "timestamp,bot,symbol,side,shares,price,trade_value,fees_paid,tax_paid,net_cash_impact,fill_id\n"
        row = "2026-12-24,ETF,GOLDBEES.NS,BUY,1,100.0,100.0,0.0,0.0,100.0,DUP-1\n"
        (data / "etf_gold_trades.csv").write_text(hdr + row + row, encoding="utf-8")

    bare, seed_sha = _init_bare_state_repo(tmp_path / "repo_bad_india", "state", initial_files=None)
    assert seed_sha == ""
    res = _run_persist_script_with_env(persist_sec, ws, bare.resolve().as_uri(), "", tmp_path / "clone_bad")
    assert res.returncode != 0, f"Expected pre-persist failure for {bad_case}"
    assert "FATAL PRE-PERSIST VALIDATION" in (res.stdout + res.stderr)
    ls_chk = subprocess.run(["git", "-C", str(bare), "rev-parse", "--verify", "refs/heads/state"], capture_output=True)
    assert ls_chk.returncode != 0, f"Invalid India artifacts ({bad_case}) must not create remote state branch"


@pytest.mark.parametrize(
    "bad_case",
    [
        "malformed_json",
        "missing_trades_csv",
        "invalid_trades_header",
        "bad_trades_row_width",
        "non_numeric_quantity",
        "inf_price_hint",
        "negative_quantity",
        "empty_status",
        "invalid_side",
    ],
)
def test_persist_rejects_invalid_us_artifacts(tmp_path, bad_case):
    _, _, persist_sec = _us_sections()
    ws = tmp_path / f"ws_bad_us_{bad_case}"
    data = _write_valid_us_fixture(ws, header_only=True)
    hdr = "timestamp,session_date,mode,symbol,side,quantity,price_hint,status,order_id\n"
    if bad_case == "malformed_json":
        (data / "us_qc_long6_state.json").write_text("{bad-json", encoding="utf-8")
    elif bad_case == "missing_trades_csv":
        (data / "us_qc_long6_trades.csv").unlink()
    elif bad_case == "invalid_trades_header":
        (data / "us_qc_long6_trades.csv").write_text("bad,header\n", encoding="utf-8")
    elif bad_case == "bad_trades_row_width":
        (data / "us_qc_long6_trades.csv").write_text(hdr + "2026-12-24,2026-12-24,MOM\n", encoding="utf-8")
    elif bad_case == "non_numeric_quantity":
        (data / "us_qc_long6_trades.csv").write_text(
            hdr + "2026-12-24 16:00:00,2026-12-24,MOM,SPY,buy,abc,500.0,SUBMITTED,o1\n", encoding="utf-8"
        )
    elif bad_case == "inf_price_hint":
        (data / "us_qc_long6_trades.csv").write_text(
            hdr + "2026-12-24 16:00:00,2026-12-24,MOM,SPY,buy,1,inf,SUBMITTED,o1\n", encoding="utf-8"
        )
    elif bad_case == "negative_quantity":
        (data / "us_qc_long6_trades.csv").write_text(
            hdr + "2026-12-24 16:00:00,2026-12-24,MOM,SPY,buy,-1,500.0,SUBMITTED,o1\n", encoding="utf-8"
        )
    elif bad_case == "empty_status":
        (data / "us_qc_long6_trades.csv").write_text(
            hdr + "2026-12-24 16:00:00,2026-12-24,MOM,SPY,buy,1,500.0,,o1\n", encoding="utf-8"
        )
    elif bad_case == "invalid_side":
        (data / "us_qc_long6_trades.csv").write_text(
            hdr + "2026-12-24 16:00:00,2026-12-24,MOM,SPY,short,1,500.0,SUBMITTED,o1\n", encoding="utf-8"
        )

    bare, seed_sha = _init_bare_state_repo(tmp_path / "repo_bad_us", "state-shadow-us", initial_files=None)
    assert seed_sha == ""
    res = _run_persist_script_with_env(persist_sec, ws, bare.resolve().as_uri(), "", tmp_path / "clone_bad")
    assert res.returncode != 0, f"Expected pre-persist failure for {bad_case}"
    assert "FATAL PRE-PERSIST VALIDATION" in (res.stdout + res.stderr)
    ls_chk = subprocess.run(
        ["git", "-C", str(bare), "rev-parse", "--verify", "refs/heads/state-shadow-us"], capture_output=True
    )
    assert ls_chk.returncode != 0, f"Invalid US artifacts ({bad_case}) must not create remote state branch"


def test_persist_preserves_us_recovery_and_unresolved_order_states(tmp_path):
    _, _, persist_sec = _us_sections()
    ws = tmp_path / "ws_us_recovery"
    _write_valid_us_fixture(
        ws,
        state_overrides={
            "migration_status": "PENDING_MANUAL_REVIEW",
            "rebal_pending": True,
            "order_intents": [
                {"client_order_id": "r1-SPY-buy-a1", "status": "PARTIALLY_FILLED", "filled_qty": 2},
                {"client_order_id": "r1-QQQ-buy-a1", "status": "UNKNOWN", "filled_qty": 0},
            ],
        },
        header_only=False,
    )
    bare, seed_sha = _init_bare_state_repo(tmp_path / "repo_us_rec", "state-shadow-us", initial_files=None)
    assert seed_sha == ""
    res = _run_persist_script_with_env(persist_sec, ws, bare.resolve().as_uri(), "", tmp_path / "clone_rec")
    assert res.returncode == 0, f"Recovery state must be persisted; stdout={res.stdout}\nstderr={res.stderr}"
    persisted = json.loads(
        subprocess.check_output(
            ["git", "-C", str(bare), "show", "state-shadow-us:trading_system/data/us_qc_long6_state.json"],
            text=True,
        )
    )
    assert persisted["migration_status"] == "PENDING_MANUAL_REVIEW"
    assert persisted["rebal_pending"] is True
    assert len(persisted["order_intents"]) == 2


@pytest.mark.parametrize("workflow_kind", ["daily", "us"])
def test_restore_fresh_init_clean_checkout_emits_empty_restored_sha(tmp_path, workflow_kind):
    restore_sec = _daily_sections()[0] if workflow_kind == "daily" else _us_sections()[0]
    branch = "state" if workflow_kind == "daily" else "state-shadow-us"
    bare, _ = _init_bare_state_repo(tmp_path / "repo_empty", branch, initial_files=None)
    ws = tmp_path / f"ws_clean_{workflow_kind}"
    ws.mkdir()
    res, bot_ran = _run_restore_chained_with_bot_sentinel(restore_sec, bare, branch, ws, tmp_path)
    assert res.returncode == 0, f"stdout={res.stdout}\nstderr={res.stderr}"
    assert bot_ran, "Bot execution should proceed on clean fresh-init checkout"
    gh_out = (tmp_path / "github_output.txt").read_text(encoding="utf-8")
    assert "restored_sha=" in gh_out
    assert re.search(r"^restored_sha=$", gh_out, re.MULTILINE), f"Expected empty restored_sha, got: {gh_out!r}"


@pytest.mark.parametrize(
    "workflow_kind,stale_file",
    [
        ("daily", "trading_system/data/cro_state.json"),
        ("daily", "trading_system/data/etf_gold_state.json"),
        ("daily", "trading_system/data/etf_gold_orders.db"),
        ("us", "trading_system/data/us_qc_long6_state.json"),
        ("us", "trading_system/data/us_qc_long6_trades.csv"),
    ],
)
def test_restore_fresh_init_refuses_stale_checkout_files(tmp_path, workflow_kind, stale_file):
    restore_sec = _daily_sections()[0] if workflow_kind == "daily" else _us_sections()[0]
    branch = "state" if workflow_kind == "daily" else "state-shadow-us"
    bare, _ = _init_bare_state_repo(tmp_path / "repo_empty", branch, initial_files=None)
    ws = tmp_path / f"ws_stale_{workflow_kind}"
    stale_path = ws / stale_file
    stale_path.parent.mkdir(parents=True, exist_ok=True)
    stale_path.write_text('{"stale_from_main": true}\n', encoding="utf-8")
    res, bot_ran = _run_restore_chained_with_bot_sentinel(restore_sec, bare, branch, ws, tmp_path)
    assert res.returncode != 0, f"Expected fresh-init refusal for stale file {stale_file}"
    assert not bot_ran, f"Bot must NOT run when stale checkout file exists ({stale_file})"
    assert "Refusing fresh initialization" in (res.stdout + res.stderr)
    assert stale_path.is_file(), "Stale file must not be silently deleted"


def test_workflows_parse_with_real_yaml_parser_and_preserve_on_key():
    """
    Validate both complete workflow files using PyYAML configured to avoid
    YAML 1.1 coercion of GitHub Actions' `on` trigger key into boolean True.
    """
    parser_script = r"""
import json, sys, yaml

class GitHubActionsLoader(yaml.SafeLoader):
    pass

# YAML 1.1 resolves unquoted on/off/yes/no as bool; GitHub Actions uses `on:` as a string key.
for first_ch, resolvers in list(GitHubActionsLoader.yaml_implicit_resolvers.items()):
    GitHubActionsLoader.yaml_implicit_resolvers[first_ch] = [
        (tag, regexp) for tag, regexp in resolvers if tag != "tag:yaml.org,2002:bool"
    ]
GitHubActionsLoader.add_implicit_resolver(
    "tag:yaml.org,2002:bool",
    yaml.resolver.re.compile(r"^(?:true|True|TRUE|false|False|FALSE)$"),
    list("tTfF"),
)

results = {}
for path in sys.argv[1:]:
    with open(path, "r", encoding="utf-8") as fh:
        doc = yaml.load(fh, Loader=GitHubActionsLoader)
    assert isinstance(doc, dict), f"{path}: root must be a mapping"
    assert "on" in doc and True not in doc, f"{path}: `on` key was coerced to boolean True"
    assert isinstance(doc["on"], dict), f"{path}: `on` must be a mapping"
    assert isinstance(doc.get("concurrency"), dict), f"{path}: missing concurrency block"
    assert isinstance(doc.get("jobs"), dict) and doc["jobs"], f"{path}: missing jobs"
    job_name, job = next(iter(doc["jobs"].items()))
    steps = job.get("steps")
    assert isinstance(steps, list) and steps, f"{path}: job {job_name} has no steps"
    restore_idx = next(i for i, s in enumerate(steps) if s.get("id") == "restore_state")
    persist_idx = next(
        i for i, s in enumerate(steps)
        if "Persist" in str(s.get("name", ""))
    )
    assert restore_idx < persist_idx, f"{path}: restore_state must precede persist step"
    for idx in range(restore_idx, persist_idx):
        assert steps[idx].get("continue-on-error") is not True, (
            f"{path}: step {idx} ({steps[idx].get('name')}) must not set continue-on-error: true"
        )
    persist_step = steps[persist_idx]
    assert persist_step.get("continue-on-error") is not True, f"{path}: persist must not set continue-on-error: true"
    assert "steps.restore_state.outcome == 'success'" in str(persist_step.get("if", "")), (
        f"{path}: persist must guard on restore_state success"
    )
    assert persist_step.get("env", {}).get("RESTORED_SHA") == "${{ steps.restore_state.outputs.restored_sha }}", (
        f"{path}: persist must bind RESTORED_SHA from restore_state output"
    )
    results[path] = {"job": job_name, "steps": len(steps), "pyyaml": yaml.__version__}
print(json.dumps(results))
"""
    candidates = [sys.executable]
    for name in ("python", "python3"):
        found = shutil.which(name)
        if found and found not in candidates:
            candidates.append(found)

    chosen = None
    for exe in candidates:
        probe = subprocess.run([exe, "-c", "import yaml"], capture_output=True)
        if probe.returncode == 0:
            chosen = exe
            break
    assert chosen is not None, (
        "PyYAML is required for real workflow YAML validation but was not found in "
        f"any candidate interpreter: {candidates}"
    )

    res = subprocess.run(
        [chosen, "-c", parser_script, str(DAILY_WF), str(US_WF)],
        capture_output=True,
        text=True,
    )
    assert res.returncode == 0, f"YAML validation failed:\nstdout={res.stdout}\nstderr={res.stderr}"
    parsed = json.loads(res.stdout)
    assert str(DAILY_WF) in parsed and str(US_WF) in parsed


@pytest.mark.parametrize("workflow_kind", ["daily", "us"])
def test_persist_aborts_when_branch_appears_or_disappears_after_restore(tmp_path, workflow_kind):
    persist_sec, branch, state_rel, initial_files = _workflow_persist_cfg(workflow_kind)
    ws = _prepare_persist_ws(tmp_path, workflow_kind, "appear_disappear")

    # Branch appeared after empty restore
    bare_exist, exist_sha = _init_bare_state_repo(tmp_path / "repo_exist", branch, initial_files)
    r_appear = _run_persist_script_with_env(
        persist_sec, ws, bare_exist.resolve().as_uri(), "", tmp_path / "clone_appear"
    )
    assert r_appear.returncode != 0
    assert "appeared after restore" in (r_appear.stdout + r_appear.stderr)
    assert (
        subprocess.check_output(["git", "-C", str(bare_exist), "rev-parse", f"refs/heads/{branch}"], text=True).strip()
        == exist_sha
    )

    # Branch disappeared after non-empty restore
    bare_gone, _ = _init_bare_state_repo(tmp_path / "repo_gone", branch, initial_files=None)
    r_gone = _run_persist_script_with_env(
        persist_sec, ws, bare_gone.resolve().as_uri(), exist_sha, tmp_path / "clone_gone"
    )
    assert r_gone.returncode != 0
    assert "disappeared since restore" in (r_gone.stdout + r_gone.stderr)
    ls_gone = subprocess.run(
        ["git", "-C", str(bare_gone), "rev-parse", "--verify", f"refs/heads/{branch}"], capture_output=True
    )
    assert ls_gone.returncode != 0, "Disappeared branch must not be recreated"


@pytest.mark.parametrize("workflow_kind", ["daily", "us"])
def test_persist_hook_rejection_fails_visibly_without_overwrite(tmp_path, workflow_kind):
    persist_sec, branch, state_rel, initial_files = _workflow_persist_cfg(workflow_kind)
    ws = _prepare_persist_ws(tmp_path, workflow_kind, "hook_reject", '{"overwrite": true}\n')
    bare, seed_sha = _init_bare_state_repo(tmp_path / "repo_hook", branch, initial_files)
    hook = bare / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho 'REJECTED_BY_HOOK' >&2\nexit 1\n", encoding="utf-8")
    os.chmod(hook, 0o755)
    log_file = tmp_path / "git_calls.log"
    shim_dir = _make_git_shim(tmp_path / "shim", log_file)
    res = _run_persist_script_with_env(
        persist_sec, ws, bare.resolve().as_uri(), seed_sha, tmp_path / "clone_hook", extra_path=shim_dir
    )
    assert res.returncode != 0
    assert "REJECTED_BY_HOOK" in (res.stdout + res.stderr)
    _assert_no_force_push_logged(log_file)
    remote_after = subprocess.check_output(
        ["git", "-C", str(bare), "rev-parse", f"refs/heads/{branch}"], text=True
    ).strip()
    assert remote_after == seed_sha
    assert "continue-on-error" not in persist_sec


def _run_restore_chained_with_bot_sentinel(restore_sec: str, bare: Path, branch: str, ws: Path, tmp_path: Path):
    bash = _find_bash()
    if not bash:
        pytest.skip("bash not available on host")
    # Seed workspace as a git repo whose origin points to the temp bare repo
    subprocess.run(["git", "init", str(ws)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(ws), "remote", "add", "origin", bare.resolve().as_uri()], check=True)
    py_dir = Path(sys.executable).parent
    py_shim_dir = tmp_path / "py_shim"
    py_shim_dir.mkdir(parents=True, exist_ok=True)
    py_shim = py_shim_dir / "python"
    py_shim.write_text(f'#!/usr/bin/env bash\nexec "{Path(sys.executable).as_posix()}" "$@"\n', encoding="utf-8")
    os.chmod(py_shim, 0o755)

    gh_out = tmp_path / "github_output.txt"
    sentinel = tmp_path / "BOT_EXECUTED"
    restore_script = _extract_run_block(restore_sec)
    restore_file = tmp_path / "restore_step.sh"
    restore_file.write_text(restore_script + "\n", encoding="utf-8", newline="\n")
    # Execute restore step as its own bash process (matching GitHub Actions so `set -euo pipefail`
    # stays active; `(...) && ...` in bash disables `-e` inside the left-hand subshell).
    runner_file = tmp_path / "run_sequence.sh"
    runner_file.write_text(
        f"cd '{ws.as_posix()}'\n"
        f"bash '{restore_file.as_posix()}' && touch '{sentinel.as_posix()}'\n",
        encoding="utf-8",
        newline="\n",
    )
    env = os.environ.copy()
    env["GITHUB_OUTPUT"] = gh_out.as_posix()
    env["PATH"] = f"{py_shim_dir}{os.pathsep}{py_dir}{os.pathsep}{env.get('PATH', '')}"
    res = subprocess.run([bash, runner_file.as_posix()], cwd=str(ws), env=env, capture_output=True, text=True)
    return res, sentinel.exists()


@pytest.mark.parametrize(
    "failure_mode,expected_msg",
    [
        ("missing_required_state", "Required state file missing on origin/state"),
        ("invalid_json", "Malformed JSON"),
        ("corrupt_sqlite", "SQLite error"),
        ("invalid_trades_csv", "missing required CSV columns"),
    ],
)
def test_daily_restore_failure_blocks_bot_execution(tmp_path, failure_mode, expected_msg):
    restore_sec, between_sec, _ = _daily_sections()
    assert "continue-on-error" not in restore_sec
    assert "continue-on-error" not in between_sec

    seed_src = tmp_path / "seed_src"
    data = _write_valid_india_fixture(seed_src)
    if failure_mode == "missing_required_state":
        (data / "cro_state.json").unlink()
    elif failure_mode == "invalid_json":
        (data / "manager_state.json").write_text('{"broken": ', encoding="utf-8")
    elif failure_mode == "corrupt_sqlite":
        (data / "etf_gold_orders.db").write_bytes(b"corrupt-db-bytes")
    elif failure_mode == "invalid_trades_csv":
        (data / "etf_gold_trades.csv").write_text("bad,header\n1,2\n", encoding="utf-8")

    # Commit fixture bytes (preserving binary SQLite) to bare state repo
    bare = tmp_path / "remote_restore.git"
    subprocess.run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    subprocess.run(["git", "init", str(seed_src)], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed_src), "config", "user.name", "t"], check=True)
    subprocess.run(["git", "-C", str(seed_src), "config", "user.email", "t@e"], check=True)
    subprocess.run(["git", "-C", str(seed_src), "checkout", "-b", "state"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed_src), "add", "."], check=True)
    subprocess.run(["git", "-C", str(seed_src), "commit", "-m", "bad state"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(seed_src), "remote", "add", "origin", str(bare)], check=True)
    subprocess.run(["git", "-C", str(seed_src), "push", "origin", "state"], check=True, capture_output=True)

    ws = tmp_path / "ws_restore"
    ws.mkdir()
    res, bot_ran = _run_restore_chained_with_bot_sentinel(restore_sec, bare, "state", ws, tmp_path)
    assert res.returncode != 0, f"Expected restore failure for {failure_mode}"
    assert expected_msg in (res.stdout + res.stderr), (
        f"Expected {expected_msg!r} for {failure_mode}, got stdout={res.stdout!r}, stderr={res.stderr!r}"
    )
    assert not bot_ran, f"Bot must NOT execute after restore failure ({failure_mode})"


@pytest.mark.parametrize(
    "failure_mode",
    [
        "missing_required_state",
        "invalid_json",
        "missing_trades_csv",
        "corrupt_trades_header",
        "bad_trades_row_width",
        "non_numeric_quantity",
        "nan_price_hint",
        "empty_required_symbol",
        "invalid_side",
    ],
)
def test_us_restore_failure_blocks_bot_execution(tmp_path, failure_mode):
    restore_sec, run_sec, _ = _us_sections()
    assert "continue-on-error" not in restore_sec
    assert "continue-on-error" not in run_sec

    hdr = "timestamp,session_date,mode,symbol,side,quantity,price_hint,status,order_id\n"
    files = {
        "trading_system/data/us_qc_long6_state.json": json.dumps(
            {
                "schema_version": 2,
                "migration_status": "MIGRATED",
                "strategy_id": "QC_US_LONG6_ALPACA_PAPER",
                "last_rebal_ym": "2026-12",
                "risk_off": False,
                "rebal_pending": False,
                "hwm": 100000.0,
            }
        ),
        "trading_system/data/us_qc_long6_trades.csv": hdr,
    }
    if failure_mode == "missing_required_state":
        del files["trading_system/data/us_qc_long6_state.json"]
    elif failure_mode == "invalid_json":
        files["trading_system/data/us_qc_long6_state.json"] = "{not-json"
    elif failure_mode == "missing_trades_csv":
        del files["trading_system/data/us_qc_long6_trades.csv"]
    elif failure_mode == "corrupt_trades_header":
        files["trading_system/data/us_qc_long6_trades.csv"] = "wrong,header\n"
    elif failure_mode == "bad_trades_row_width":
        files["trading_system/data/us_qc_long6_trades.csv"] = hdr + "2026-12-24,2026-12-24,MOM\n"
    elif failure_mode == "non_numeric_quantity":
        files["trading_system/data/us_qc_long6_trades.csv"] = (
            hdr + "2026-12-24 16:00:00,2026-12-24,MOM,SPY,buy,abc,500.0,SUBMITTED,o1\n"
        )
    elif failure_mode == "nan_price_hint":
        files["trading_system/data/us_qc_long6_trades.csv"] = (
            hdr + "2026-12-24 16:00:00,2026-12-24,MOM,SPY,buy,1,nan,SUBMITTED,o1\n"
        )
    elif failure_mode == "empty_required_symbol":
        files["trading_system/data/us_qc_long6_trades.csv"] = (
            hdr + "2026-12-24 16:00:00,2026-12-24,MOM,,buy,1,500.0,SUBMITTED,o1\n"
        )
    elif failure_mode == "invalid_side":
        files["trading_system/data/us_qc_long6_trades.csv"] = (
            hdr + "2026-12-24 16:00:00,2026-12-24,MOM,SPY,hold,1,500.0,SUBMITTED,o1\n"
        )

    bare, _ = _init_bare_state_repo(tmp_path / "us_restore_repo", "state-shadow-us", files)
    ws = tmp_path / "us_ws_restore"
    ws.mkdir()
    res, bot_ran = _run_restore_chained_with_bot_sentinel(restore_sec, bare, "state-shadow-us", ws, tmp_path)
    assert res.returncode != 0, f"Expected US restore failure for {failure_mode}"
    assert not bot_ran, f"US bot must NOT execute after restore failure ({failure_mode})"


def test_daily_persist_blocks_stale_overwrite_and_permits_matching_sha(tmp_path):
    _, _, persist_sec = _daily_sections()
    ws = tmp_path / "ws"
    _write_valid_india_fixture(ws, include_optional_csvs=False, header_only=True)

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
    etf_obj = json.loads((ws / "trading_system" / "data" / "etf_gold_state.json").read_text(encoding="utf-8"))
    etf_obj["nav"] = 77500.0
    (ws / "trading_system" / "data" / "etf_gold_state.json").write_text(json.dumps(etf_obj), encoding="utf-8")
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
        (data_dir / "us_qc_long6_trades.csv").write_text(
            "timestamp,session_date,mode,symbol,side,quantity,price_hint,status,order_id\n",
            encoding="utf-8",
        )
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
    _write_valid_us_fixture(ws, state_overrides=valid_v2, header_only=True)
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
