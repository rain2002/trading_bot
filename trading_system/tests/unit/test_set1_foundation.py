import json
import math
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pandas as pd
import pytest

from trading_system.app.accounting.reconciliation import ReconciliationService
from trading_system.app.accounting.unitized_nav import UnitizedNAVEngine
from trading_system.app.data.validator import DataValidator
from trading_system.app.execution.paper import PaperExecutionAdapter
from trading_system.app.risk.cro import ChiefRiskOfficer, read_pretrade_cro_authorization


def test_shared_cro_authorization_rejects_future_and_out_of_range_scales(tmp_path):
    now = datetime(2026, 12, 15, 16, 0, 0, tzinfo=timezone.utc)

    # Future-dated timestamp (>5 min ahead) -> fail closed
    future_path = tmp_path / "future_manager.json"
    future_path.write_text(
        json.dumps(
            {
                "is_halted": False,
                "is_stale": False,
                "last_update": (now + timedelta(hours=2)).isoformat(),
                "max_duration_scale": 1.0,
                "cro_status": {"can_enter_new_trades": True, "exposure_scale_factor": 1.0},
            }
        ),
        encoding="utf-8",
    )
    res_future = read_pretrade_cro_authorization(manager_path=str(future_path), as_of=now)
    assert res_future["authorized"] is False
    assert res_future["reason"] == "FUTURE_TIMESTAMP"
    assert res_future["exposure_scale_factor"] == 0.0

    # Out-of-range scale (> 1.0 or < 0.0 or NaN) -> fail closed
    for bad_scale in (1.5, -0.2, float("nan")):
        bad_path = tmp_path / "bad_scale.json"
        bad_path.write_text(
            json.dumps(
                {
                    "is_halted": False,
                    "is_stale": False,
                    "last_update": (now - timedelta(minutes=10)).isoformat(),
                    "max_duration_scale": 1.0,
                    "cro_status": {"can_enter_new_trades": True, "exposure_scale_factor": bad_scale},
                }
            ),
            encoding="utf-8",
        )
        res_bad = read_pretrade_cro_authorization(manager_path=str(bad_path), as_of=now)
        assert res_bad["authorized"] is False
        assert res_bad["can_enter_new_trades"] is False
        assert res_bad["max_duration_scale"] == 0.0


def test_cro_boss_ping_records_audit_trail(tmp_path):
    now = datetime(2026, 12, 15, 20, 0, 0, tzinfo=timezone.utc)
    cro = ChiefRiskOfficer(state_file=str(tmp_path / "cro_state.json"))
    cro.register_boss_ping(timestamp=now, actor="rain2002", run_id="49637509064")

    audit = cro.state.get("last_boss_ping_audit")
    assert isinstance(audit, dict)
    assert audit["actor"] == "rain2002"
    assert audit["run_id"] == "49637509064"
    assert audit["timestamp"] == now.isoformat()
    assert audit["new_boss_away_active"] is False


def test_accounting_and_reconciliation_audit(tmp_path):
    # Unitized NAV engine tracks initial capital and unit NAV consistently
    nav_engine = UnitizedNAVEngine(
        ledger_path=str(tmp_path / "unit_ledger.json"),
        initial_capital=80000.0,
    )
    metrics = nav_engine.get_fund_performance_metrics()
    assert metrics["total_units"] == pytest.approx(800.0)
    assert metrics["nav_per_unit"] == pytest.approx(100.0)

    # ReconciliationService detects mismatch and halts (returns False) without auto-correcting
    broker = MagicMock()
    broker.get_positions.return_value = {"GOLDBEES.NS": 178.0, "MON100.NS": 66.0}

    pos1 = MagicMock(symbol="GOLDBEES.NS", quantity=178.0)
    pos2 = MagicMock(symbol="MON100.NS", quantity=60.0)  # mismatch: DB=60, Broker=66
    db = MagicMock()
    db.query.return_value.all.return_value = [pos1, pos2]

    svc = ReconciliationService(broker=broker, db_session=db)
    assert svc.reconcile() is False

    pos2.quantity = 66.0
    assert svc.reconcile() is True


def test_paper_execution_realistic_fills_rejection_and_idempotency():
    adapter = PaperExecutionAdapter(slippage_bps=5.0, fixed_fee=1.0, spread_bps=5.0, max_fill_ratio=0.5)

    # Invalid price -> REJECTED
    rej = adapter.submit_order({"client_order_id": "ord-bad", "symbol": "AAPL", "quantity": 10, "price_hint": 0.0})
    assert rej["status"] == "REJECTED"
    assert rej["filled_quantity"] == 0.0

    # Partial fill with slippage + spread
    part = adapter.submit_order({"client_order_id": "ord-1", "symbol": "AAPL", "quantity": 10, "price_hint": 100.0})
    assert part["status"] == "PARTIAL_FILL"
    assert part["filled_quantity"] == pytest.approx(5.0)
    assert part["fill_price"] == pytest.approx(100.10)  # 100 * (1 + 10 bps)

    # Idempotent retry on same client_order_id returns identical receipt
    retry = adapter.submit_order({"client_order_id": "ord-1", "symbol": "AAPL", "quantity": 10, "price_hint": 100.0})
    assert retry == part

    # Order status & cancel lifecycle
    assert adapter.get_order_status("ord-1")["status"] == "PARTIAL_FILL"
    assert adapter.cancel_order("ord-1") is True
    assert adapter.get_order_status("ord-1")["status"] == "CANCELLED"
    assert adapter.cancel_order("ord-bad") is False


def test_point_in_time_data_validator_sorts_and_blocks_future_rows():
    t1 = pd.Timestamp("2026-12-10", tz="UTC")
    t2 = pd.Timestamp("2026-12-11", tz="UTC")
    t3 = pd.Timestamp("2026-12-15", tz="UTC")

    # Deliberately unsorted + includes future row beyond as_of=t2
    df = pd.DataFrame(
        {
            "open": [105.0, 100.0, 110.0],
            "high": [106.0, 102.0, 112.0],
            "low": [104.0, 99.0, 109.0],
            "close": [105.5, 101.0, 111.0],
            "volume": [1000, 1200, 1500],
        },
        index=[t2, t1, t3],
    )

    cleaned = DataValidator.validate_ohlcv(df, "NIFTYBEES.NS", as_of=t2)
    assert list(cleaned.index) == [t1, t2]
    assert cleaned.index.is_monotonic_increasing
