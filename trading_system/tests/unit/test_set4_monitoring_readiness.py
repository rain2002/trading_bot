"""Unit tests for Set 4: Degradation Monitoring & Live Deployment Readiness (Tasks 19-24)."""

import numpy as np
import pandas as pd
import pytest

from trading_system.app.monitoring.readiness import (
    audit_execution_quality,
    compare_paper_vs_backtest,
    compute_next_capital_stage,
    detect_strategy_degradation,
    enforce_execution_mode_gate,
    evaluate_live_readiness_gate,
    generate_research_approval_report,
    run_kill_switch_drill,
)
from trading_system.app.risk.cro import ChiefRiskOfficer


def test_task19_and_task20_paper_vs_bt_and_degradation():
    rng = np.random.default_rng(5)
    healthy_rets = pd.Series(0.0006 + np.sin(np.arange(90)) * 0.003)
    cmp_ok = compare_paper_vs_backtest(healthy_rets, expected_backtest_cagr=0.14, expected_backtest_sharpe=1.0)
    assert cmp_ok.aligned is True
    assert detect_strategy_degradation(healthy_rets, window=63)["status"] == "HEALTHY"

    decayed_rets = pd.Series(rng.normal(-0.003, 0.015, size=90))
    cmp_bad = compare_paper_vs_backtest(decayed_rets, expected_backtest_cagr=0.14, expected_backtest_sharpe=1.0)
    assert cmp_bad.aligned is False
    deg = detect_strategy_degradation(decayed_rets, window=63)
    assert deg["status"] == "RETIRED"
    assert deg["scale"] == 0.0


def test_task21_and_task22_execution_audit_and_approval_report():
    orders = [
        {"order_id": "o1", "status": "FILLED", "avg_fill_price": 100.10, "filled_quantity": 10.0},
        {"order_id": "o2", "status": "FILLED", "avg_fill_price": 100.05, "filled_quantity": 10.0},
    ]
    intended = {"o1": 100.0, "o2": 100.0}
    rep = audit_execution_quality(orders, intended)
    assert rep["healthy"] is True
    assert rep["avg_slippage_bps"] < 15.0

    bad_orders = [{"order_id": "o1", "status": "REJECTED", "avg_fill_price": 0.0}]
    assert audit_execution_quality(bad_orders)["healthy"] is False

    md = generate_research_approval_report(
        {
            "experiment_id": "EXP-001",
            "strategy_family": "macro_asset_allocation",
            "fingerprint": "abc123",
            "commit_hash": "925b770",
            "hypothesis": "Risk parity reduces drawdown",
            "oos_start": "2024-01-01",
            "oos_end": "2024-12-31",
            "net_cagr": 0.14,
            "net_sharpe": 1.05,
            "max_drawdown": -0.15,
            "deflated_sharpe": 0.92,
            "status": "PASSED_WFA",
        },
        "BEATS_ETF_AND_GOLD",
    )
    assert "EXP-001" in md
    assert "Human approval required" in md


def test_task23_and_task24_readiness_gate_scaling_and_kill_switch_drill(tmp_path):
    # Not ready when incubation < 60 or missing human sign-off
    blocked = evaluate_live_readiness_gate(
        verified_incubation_days=31,
        missed_sessions=0,
        worst_reconciliation_gap_pct=0.0,
        cro_is_halted=False,
        is_stale=False,
        execution_healthy=True,
        oos_net_sharpe=1.05,
        oos_max_dd=-0.15,
        human_signed_off=False,
    )
    assert blocked.ready is False
    assert blocked.mode == "PAPER_ONLY"
    assert compute_next_capital_stage("STAGE_0_PAPER", 0, blocked) == ("STAGE_0_PAPER", 0.0)

    ready = evaluate_live_readiness_gate(
        verified_incubation_days=91,
        missed_sessions=0,
        worst_reconciliation_gap_pct=0.0,
        cro_is_halted=False,
        is_stale=False,
        execution_healthy=True,
        oos_net_sharpe=1.05,
        oos_max_dd=-0.15,
        human_signed_off=True,
    )
    assert ready.ready is True
    assert ready.mode == "LIVE_ELIGIBLE"
    # Sequential stage enforcement: STAGE_0_PAPER -> STAGE_1_10PCT (cannot jump straight to STAGE_2_25PCT!)
    assert compute_next_capital_stage("STAGE_0_PAPER", 35, ready) == ("STAGE_1_10PCT", 0.10)
    assert compute_next_capital_stage("STAGE_1_10PCT", 35, ready) == ("STAGE_2_25PCT", 0.25)

    # NaN / invalid numeric inputs must fail closed in readiness gate
    nan_gate = evaluate_live_readiness_gate(
        verified_incubation_days=91,
        missed_sessions=0,
        worst_reconciliation_gap_pct=float("nan"),
        cro_is_halted=False,
        is_stale=False,
        execution_healthy=True,
        oos_net_sharpe=1.05,
        oos_max_dd=-0.15,
        human_signed_off=True,
    )
    assert nan_gate.ready is False
    assert nan_gate.mode == "PAPER_ONLY"

    # Execution audit fails closed on empty orders, missing intended prices, partial-missing prices,
    # missing/non-positive fill quantities, or outstanding orders
    assert audit_execution_quality([])["healthy"] is False
    assert audit_execution_quality([{"order_id": "o1", "status": "FILLED", "avg_fill_price": 100.0}])["healthy"] is False
    assert audit_execution_quality(
        [{"order_id": "o1", "status": "FILLED", "avg_fill_price": 100.0, "filled_quantity": 10.0}, {"order_id": "o2", "status": "FILLED", "avg_fill_price": 100.0, "filled_quantity": 10.0}],
        intended_prices={"o1": 100.0},
    )["healthy"] is False
    assert audit_execution_quality(
        [{"order_id": "o1", "status": "FILLED", "avg_fill_price": 100.0}],
        intended_prices={"o1": 100.0},
    )["reason"] == "MISSING_OR_INVALID_FILL_QUANTITY"
    assert audit_execution_quality(
        [{"order_id": "o1", "status": "FILLED", "avg_fill_price": 100.0, "filled_quantity": 0.0}],
        intended_prices={"o1": 100.0},
    )["reason"] == "MISSING_OR_INVALID_FILL_QUANTITY"
    assert audit_execution_quality(
        [{"order_id": "o1", "status": "PARTIAL_FILL", "avg_fill_price": 100.0, "filled_quantity": 5.0, "remaining_quantity": 5.0}],
        intended_prices={"o1": 100.0},
    )["healthy"] is False

    # Stale LiveReadinessResult, invalid TTL, or unsafe/stale submission-time risk snapshot must fail closed
    from dataclasses import replace
    from datetime import datetime, timezone
    stale_ready = replace(ready, evaluated_at="2020-01-01T00:00:00Z")
    with pytest.raises(RuntimeError, match="Stale LiveReadinessResult"):
        enforce_execution_mode_gate("LIVE", stale_ready, has_live_broker=True)
    with pytest.raises(RuntimeError, match="Invalid max_readiness_age_seconds"):
        enforce_execution_mode_gate("LIVE", ready, has_live_broker=True, max_readiness_age_seconds=-5.0)
    with pytest.raises(RuntimeError, match="Invalid max_readiness_age_seconds"):
        enforce_execution_mode_gate("LIVE", ready, has_live_broker=True, max_readiness_age_seconds=900.0)
    with pytest.raises(RuntimeError, match="live_risk_snapshot required"):
        enforce_execution_mode_gate("LIVE", ready, has_live_broker=True, live_risk_snapshot=None)
    with pytest.raises(RuntimeError, match="Stale submission-time risk snapshot"):
        enforce_execution_mode_gate(
            "LIVE",
            ready,
            has_live_broker=True,
            live_risk_snapshot={
                "snapshot_timestamp": "2020-01-01T00:00:00Z",
                "cro_is_halted": False,
                "is_stale": False,
                "execution_healthy": True,
                "worst_reconciliation_gap_pct": 0.0,
            },
        )
    with pytest.raises(RuntimeError, match="CRO halt"):
        enforce_execution_mode_gate(
            "LIVE",
            ready,
            has_live_broker=True,
            live_risk_snapshot={"cro_is_halted": True, "is_stale": False, "execution_healthy": True, "worst_reconciliation_gap_pct": 0.0},
        )
    with pytest.raises(RuntimeError, match="Invalid CRO exposure_scale_factor"):
        enforce_execution_mode_gate(
            "LIVE",
            ready,
            has_live_broker=True,
            live_risk_snapshot={
                "snapshot_timestamp": datetime.now(timezone.utc).isoformat(),
                "cro_is_halted": False,
                "cro_exposure_scale_factor": 0.0,
                "is_stale": False,
                "execution_healthy": True,
                "worst_reconciliation_gap_pct": 0.0,
            },
        )
    # Authoritative risk_snapshot_provider passes when fresh and authorized
    enforce_execution_mode_gate(
        "LIVE",
        ready,
        has_live_broker=True,
        risk_snapshot_provider=lambda: {
            "snapshot_timestamp": datetime.now(timezone.utc).isoformat(),
            "cro_is_halted": False,
            "cro_throttle_level": "NONE",
            "cro_exposure_scale_factor": 1.0,
            "is_stale": False,
            "execution_healthy": True,
            "worst_reconciliation_gap_pct": 0.0,
        },
    )

    # Non-boolean inputs must fail closed in readiness gate
    non_bool_gate = evaluate_live_readiness_gate(
        verified_incubation_days=91,
        missed_sessions=0,
        worst_reconciliation_gap_pct=0.0,
        cro_is_halted=False,
        is_stale=False,
        execution_healthy=True,
        oos_net_sharpe=1.05,
        oos_max_dd=-0.15,
        human_signed_off=1,  # type: ignore[arg-type]
    )
    assert non_bool_gate.ready is False
    assert any("INVALID_BOOLEAN_INPUT" in b for b in non_bool_gate.blockers)

    # Durable CapitalRampLedger derived from verified session records
    from trading_system.app.monitoring.readiness import CapitalRampLedger
    ramp = CapitalRampLedger(str(tmp_path / "ramp.json"))
    with pytest.raises(RuntimeError, match="advance_from_sessions"):
        ramp.advance(14, ready)

    def _make_sessions(start_idx: int, count: int, clean: bool = True):
        base = pd.Timestamp("2026-01-01")
        return [
            {
                "session_id": f"SESS-{start_idx + i:03d}",
                "session_date": str((base + pd.Timedelta(days=start_idx + i)).date()),
                "clean": clean,
                "cro_halted": False,
                "reconciliation_gap_pct": 0.0,
            }
            for i in range(count)
        ]

    assert ramp.advance_from_sessions(_make_sessions(0, 14), ready) == ("STAGE_1_10PCT", 0.10)
    assert ramp.state["stage_clean_days"] == 0
    # Duplicate session_id must fail closed
    with pytest.raises(ValueError, match="Duplicate session_id"):
        ramp.advance_from_sessions(_make_sessions(0, 1), ready)

    ramp2 = CapitalRampLedger(str(tmp_path / "ramp.json"))
    assert ramp2.state["current_stage"] == "STAGE_1_10PCT"
    assert ramp2.advance_from_sessions(_make_sessions(14, 10), ready) == ("STAGE_1_10PCT", 0.10)
    assert ramp2.state["stage_clean_days"] == 10
    assert ramp2.advance_from_sessions(_make_sessions(24, 20), ready) == ("STAGE_2_25PCT", 0.25)
    assert ramp2.state["stage_clean_days"] == 0

    # Authoritative manager_ledger.csv provenance test (explicit columns required; idempotent across restarts)
    ledger_csv = tmp_path / "manager_ledger.csv"
    pd.DataFrame(
        [
            {"date": f"2026-02-{d:02d}", "status": "OK", "reconciliation_gap_pct": 0.0, "cro_halted": False}
            for d in range(1, 15)
        ]
    ).to_csv(ledger_csv, index=False)
    ramp_ledger = CapitalRampLedger(str(tmp_path / "ramp_ledger.json"))
    assert ramp_ledger.advance_from_manager_ledger(str(ledger_csv), ready) == ("STAGE_1_10PCT", 0.10)
    # Re-running after restart on same ledger is idempotent (no double counting)
    ramp_ledger_restart = CapitalRampLedger(str(tmp_path / "ramp_ledger.json"))
    assert ramp_ledger_restart.advance_from_manager_ledger(str(ledger_csv), ready) == ("STAGE_1_10PCT", 0.10)
    assert ramp_ledger_restart.state["stage_clean_days"] == 0

    # Ledger missing required cro_halted or reconciliation_gap_pct, duplicate dates, or negative gap must fail closed
    bad_ledger = tmp_path / "bad_ledger.csv"
    pd.DataFrame([{"date": "2026-02-01", "status": "OK"}]).to_csv(bad_ledger, index=False)
    with pytest.raises(ValueError, match="missing required columns"):
        ramp_ledger_restart.advance_from_manager_ledger(str(bad_ledger), ready)

    dup_date_ledger = tmp_path / "dup_ledger.csv"
    pd.DataFrame(
        [
            {"date": "2026-03-01", "status": "OK", "reconciliation_gap_pct": 0.0, "cro_halted": False},
            {"date": "2026-03-01", "status": "OK", "reconciliation_gap_pct": 0.0, "cro_halted": False},
        ]
    ).to_csv(dup_date_ledger, index=False)
    with pytest.raises(ValueError, match="duplicate session dates"):
        ramp_ledger_restart.advance_from_manager_ledger(str(dup_date_ledger), ready)

    neg_gap_ledger = tmp_path / "neg_ledger.csv"
    pd.DataFrame(
        [{"date": "2026-03-02", "status": "OK", "reconciliation_gap_pct": -0.001, "cro_halted": False}]
    ).to_csv(neg_gap_ledger, index=False)
    with pytest.raises(ValueError, match="negative reconciliation_gap_pct"):
        ramp_ledger_restart.advance_from_manager_ledger(str(neg_gap_ledger), ready)

    # build_authoritative_risk_snapshot fails closed when operational records are omitted or stale
    from trading_system.app.monitoring.readiness import build_authoritative_risk_snapshot
    incomplete_snap = build_authoritative_risk_snapshot()
    assert incomplete_snap["execution_healthy"] is False
    assert incomplete_snap["worst_reconciliation_gap_pct"] is None
    with pytest.raises(RuntimeError, match="FAIL_CLOSED"):
        enforce_execution_mode_gate("LIVE", ready, has_live_broker=True, live_risk_snapshot=incomplete_snap)

    # Stale ledger evidence (> max_evidence_age_days exact elapsed time) or future-dated ledger fails closed
    stale_ledger_snap = build_authoritative_risk_snapshot(
        ledger_csv_path=str(ledger_csv),
        as_of=datetime(2026, 2, 19, 12, 0, tzinfo=timezone.utc),  # 5.5 days after 2026-02-14
    )
    assert stale_ledger_snap["worst_reconciliation_gap_pct"] is None
    future_ledger_snap = build_authoritative_risk_snapshot(
        ledger_csv_path=str(ledger_csv),
        as_of=datetime(2026, 2, 1, 0, 0, tzinfo=timezone.utc),
    )
    assert future_ledger_snap["worst_reconciliation_gap_pct"] is None

    # Pending order with missing remaining_quantity or stale journal fails closed
    import sqlite3
    bad_db = tmp_path / "bad_orders.db"
    conn = sqlite3.connect(str(bad_db))
    conn.execute("CREATE TABLE paper_orders (status TEXT, remaining_quantity REAL, created_at TEXT)")
    conn.execute("INSERT INTO paper_orders VALUES ('PARTIAL_FILL', NULL, ?)", (datetime.now(timezone.utc).isoformat(),))
    conn.commit()
    conn.close()
    bad_j_snap = build_authoritative_risk_snapshot(
        ledger_csv_path=str(ledger_csv),
        order_journal_db_path=str(bad_db),
        as_of=datetime(2026, 2, 15, 0, 0, tzinfo=timezone.utc),
    )
    assert bad_j_snap["execution_healthy"] is False


def test_cro_exposure_scaling_constrains_order_quantities(tmp_path):
    from datetime import datetime, timezone
    from trading_system.app.bots.etf_gold_bot import ETFGoldsPaperRunner

    quotes = {"NIFTYBEES.NS": 100.0, "MID150BEES.NS": 100.0, "MON100.NS": 100.0, "GOLDBEES.NS": 100.0, "LTGILTBEES.NS": 100.0}
    inav = {"MON100.NS": (100.0, datetime.now(timezone.utc))}

    r_full = ETFGoldsPaperRunner(
        state_file=str(tmp_path / "s_full.json"),
        trades_file=str(tmp_path / "t_full.csv"),
        equity_log_file=str(tmp_path / "e_full.csv"),
    )
    r_full.run_daily_cycle(quotes=quotes, inav_quotes=inav, cro_can_enter=True, cro_exposure_scale=1.0)
    risky_full = sum(p["shares"] for s, p in r_full.state["positions"].items() if s != "LTGILTBEES.NS")

    r_half = ETFGoldsPaperRunner(
        state_file=str(tmp_path / "s_half.json"),
        trades_file=str(tmp_path / "t_half.csv"),
        equity_log_file=str(tmp_path / "e_half.csv"),
    )
    r_half.run_daily_cycle(quotes=quotes, inav_quotes=inav, cro_can_enter=True, cro_exposure_scale=0.5)
    risky_half = sum(p["shares"] for s, p in r_half.state["positions"].items() if s != "LTGILTBEES.NS")

    # CRO halt (cro_can_enter=False) blocks new risky buys
    r_halt = ETFGoldsPaperRunner(
        state_file=str(tmp_path / "s_halt.json"),
        trades_file=str(tmp_path / "t_halt.csv"),
        equity_log_file=str(tmp_path / "e_halt.csv"),
    )
    r_halt.run_daily_cycle(quotes=quotes, inav_quotes=inav, cro_can_enter=False, cro_exposure_scale=0.0)
    risky_halt = sum(p["shares"] for s, p in r_halt.state["positions"].items() if s != "LTGILTBEES.NS")

    assert risky_full > 0
    assert risky_half == pytest.approx(risky_full * 0.5, rel=0.05)
    assert risky_halt == 0

    # Full real-path _build_risk_snapshot() test with manager_state.json + manager_ledger.csv + journal
    import json
    from trading_system.app.monitoring.readiness import build_authoritative_risk_snapshot, enforce_execution_mode_gate, evaluate_live_readiness_gate
    now_iso = datetime.now(timezone.utc).isoformat()
    (tmp_path / "manager_state.json").write_text(
        json.dumps(
            {
                "is_halted": False,
                "is_stale": False,
                "throttle_level": 0,
                "combined_fund_nav": 100000.0,
                "last_update": now_iso,
                "cro_status": {
                    "can_enter_new_trades": True,
                    "exposure_scale_factor": 1.0,
                },
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "cro_state.json").write_text(
        json.dumps(
            {
                "high_water_mark": 100000.0,
                "start_of_day_nav": 100000.0,
                "last_boss_ping": now_iso,
                "emergency_halt_active": False,
                "confirmed_regime": "TRENDING_BULL",
                "regime_candidate": None,
                "regime_candidate_count": 0,
            }
        ),
        encoding="utf-8",
    )
    pd.DataFrame(
        [{"date": datetime.now(timezone.utc).date().isoformat(), "status": "OK", "reconciliation_gap_pct": 0.0, "cro_halted": False}]
    ).to_csv(tmp_path / "manager_ledger.csv", index=False)
    snap = r_full._build_risk_snapshot()
    assert snap["cro_is_halted"] is False
    assert snap["execution_healthy"] is True
    assert snap["worst_reconciliation_gap_pct"] == pytest.approx(0.0)
    ready = evaluate_live_readiness_gate(
        verified_incubation_days=91,
        missed_sessions=0,
        worst_reconciliation_gap_pct=0.0,
        cro_is_halted=False,
        is_stale=False,
        execution_healthy=True,
        oos_net_sharpe=1.05,
        oos_max_dd=-0.15,
        human_signed_off=True,
    )
    enforce_execution_mode_gate("LIVE", ready, has_live_broker=True, risk_snapshot_provider=r_full._build_risk_snapshot)

    # Old REJECTED order with nonzero remaining_quantity + fresh journal heartbeat -> healthy
    import sqlite3
    old_rej_db = tmp_path / "old_rej.db"
    conn = sqlite3.connect(str(old_rej_db))
    conn.execute("CREATE TABLE paper_orders (status TEXT, remaining_quantity REAL, created_at TEXT)")
    conn.execute("CREATE TABLE journal_heartbeat (id INTEGER PRIMARY KEY, updated_at TEXT NOT NULL)")
    conn.execute("INSERT INTO paper_orders VALUES ('REJECTED', 5.0, '2026-01-01T00:00:00+00:00')")
    conn.execute("INSERT INTO journal_heartbeat VALUES (1, ?)", (now_iso,))
    conn.commit()
    conn.close()
    old_rej_snap = build_authoritative_risk_snapshot(
        manager_path=str(tmp_path / "manager_state.json"),
        ledger_csv_path=str(tmp_path / "manager_ledger.csv"),
        order_journal_db_path=str(old_rej_db),
    )
    assert old_rej_snap["execution_healthy"] is True

    # Kill-switch drill is strictly non-destructive to cro.state
    cro = ChiefRiskOfficer(state_file=str(tmp_path / "cro_drill.json"))
    orig_hwm = cro.state["high_water_mark"]
    drill = run_kill_switch_drill(cro, current_nav=100_000.0, hwm_nav=100_000.0)
    assert drill["drill_passed"] is True
    assert drill["is_halted"] is True
    assert cro.state["high_water_mark"] == orig_hwm
    assert cro.state.get("emergency_halt_active", False) is False


def test_bond_cash_runner_blocks_live_mode_fail_closed(tmp_path):
    from trading_system.app.bots.bond_cash_bot import BondCashPaperRunner

    runner = BondCashPaperRunner(
        state_file=str(tmp_path / "bond_state.json"),
        trades_file=str(tmp_path / "bond_trades.csv"),
        equity_log_file=str(tmp_path / "bond_equity.csv"),
        execution_mode="LIVE",
        readiness_result=None,
    )
    with pytest.raises(RuntimeError, match="FAIL_CLOSED"):
        runner.run_daily_cycle(quotes={"LIQUIDBEES.NS": 1000.0, "LTGILTBEES.NS": 30.0}, market_data={})
    with pytest.raises(RuntimeError, match="FAIL_CLOSED"):
        runner.process_open_partial_orders(100.0, "2026-12-16")

