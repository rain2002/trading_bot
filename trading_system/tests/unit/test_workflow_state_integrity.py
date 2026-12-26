"""
Zero-dependency validation tests for state-integrity safeguards in active
GitHub Actions workflows (`daily_multi_bot_pipeline.yml` and
`paper_us_qc_long6_alpaca.yml`).
"""

from pathlib import Path
import json
import re
import subprocess
import sys


REPO_ROOT = Path(__file__).resolve().parents[3]
DAILY_WF = REPO_ROOT / ".github" / "workflows" / "daily_multi_bot_pipeline.yml"
US_WF = REPO_ROOT / ".github" / "workflows" / "paper_us_qc_long6_alpaca.yml"


def test_daily_multi_bot_workflow_state_integrity():
    content = DAILY_WF.read_text(encoding="utf-8")
    restore_idx = content.index('- name: "Restore Paper State Artifacts from State Branch"')
    preflight_idx = content.index('- name: "Preflight - Register Human Boss Check-In')
    persist_idx = content.index('- name: "Step 4 - Persist All Paper State Artifacts to State Branch"')

    restore_sec = content[restore_idx:preflight_idx]
    persist_sec = content[persist_idx:]

    # Restore requires core state JSONs & SQLite order journals when origin/state exists
    assert "id: restore_state" in restore_sec
    assert "set -euo pipefail" in restore_sec
    assert "|| true" not in restore_sec
    assert "git ls-remote --exit-code --heads origin state" in restore_sec
    for req in (
        "trading_system/data/etf_gold_state.json",
        "trading_system/data/etf_gold_orders.db",
        "trading_system/data/bond_cash_state.json",
        "trading_system/data/bond_cash_orders.db",
        "trading_system/data/manager_state.json",
        "trading_system/data/cro_state.json",
    ):
        assert req in restore_sec
    assert "FATAL: Required state file missing on origin/state" in restore_sec

    # Persist must be guarded by restore_state success and never fallback clone->init
    assert "if: success() && steps.restore_state.outcome == 'success'" in persist_sec
    assert "set -euo pipefail" in persist_sec
    assert "git ls-remote --exit-code --heads" in persist_sec
    assert 'if [ "$ls_rc" -eq 2 ]' in persist_sec
    assert "Refusing to initialize replacement state repo" in persist_sec
    assert "if git clone" not in persist_sec
    assert "--force" not in persist_sec


def test_us_alpaca_workflow_state_integrity_and_validator(tmp_path):
    content = US_WF.read_text(encoding="utf-8")
    restore_idx = content.index('- name: "Restore US QC_US_LONG6 State from state-shadow-us Branch"')
    run_idx = content.index('- name: "Run QC_US_LONG6 Alpaca Paper Cycle"')
    persist_idx = content.index('- name: "Persist State to state-shadow-us Branch"')
    notify_idx = content.index('- name: "Notify Discord on US Workflow Failure"')

    restore_sec = content[restore_idx:run_idx]
    persist_sec = content[persist_idx:notify_idx]

    assert "id: restore_state" in restore_sec
    assert "set -euo pipefail" in restore_sec
    assert "|| true" not in restore_sec
    assert "git ls-remote --exit-code --heads origin state-shadow-us" in restore_sec
    assert "Required state file missing on state-shadow-us" in restore_sec
    assert "if: always() && steps.restore_state.outcome == 'success'" in persist_sec
    assert "Refusing to initialize replacement state repo" in persist_sec
    assert "if git clone" not in persist_sec
    assert "--force" not in persist_sec

    # Execute the embedded Python core-state validator directly
    match = re.search(r"python - <<'PY'\n(.*?)\n[ \t]*PY", restore_sec, re.DOTALL)
    assert match
    raw_lines = match.group(1).splitlines()
    non_empty = [ln for ln in raw_lines if ln.strip()]
    min_indent = min(len(ln) - len(ln.lstrip(" ")) for ln in non_empty)
    validator_code = "\n".join(ln[min_indent:] if len(ln) >= min_indent else ln for ln in raw_lines)

    def _run(payload):
        data_dir = tmp_path / "trading_system" / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        sf = data_dir / "us_qc_long6_state.json"
        if payload is None:
            if sf.exists():
                sf.unlink()
        else:
            sf.write_text(payload, encoding="utf-8")
        return subprocess.run([sys.executable, "-c", validator_code], cwd=str(tmp_path), capture_output=True, text=True)

    valid_v2 = {
        "schema_version": 2,
        "migration_status": "MIGRATED",
        "strategy_id": "QC_US_LONG6_ALPACA_PAPER",
        "last_rebal_ym": "2026-12",
        "risk_off": False,
        "rebal_pending": False,
        "hwm": 100000.0,
    }
    assert _run(json.dumps(valid_v2)).returncode == 0
    for bad in (
        None,
        "",
        "{bad",
        json.dumps({**valid_v2, "migration_status": "PENDING_MANUAL_REVIEW"}),
        json.dumps({**valid_v2, "risk_off": "false"}),
        json.dumps({**valid_v2, "hwm": -5.0}),
        json.dumps({**valid_v2, "last_rebal_ym": "2026-99"}),
    ):
        assert _run(bad).returncode != 0
