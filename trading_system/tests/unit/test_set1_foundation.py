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
                "throttle_level": 0,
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
                    "throttle_level": 0,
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
    cro.register_boss_ping(timestamp=now, actor="rain2002", run_id="49637509064", authorized_actors=["rain2002"])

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


def test_durable_order_journal_persists_across_restarts(tmp_path):
    journal_file = str(tmp_path / "order_journal.json")
    adapter1 = PaperExecutionAdapter(slippage_bps=0.0, fixed_fee=2.5, journal_path=journal_file)
    rec1 = adapter1.submit_order({"client_order_id": "persist-1", "symbol": "MSFT", "quantity": 10, "price_hint": 200.0})
    assert rec1["status"] == "FILLED"

    # Simulate process restart with a brand new adapter instance
    adapter2 = PaperExecutionAdapter(slippage_bps=50.0, fixed_fee=99.0, journal_path=journal_file)
    rec2 = adapter2.submit_order({"client_order_id": "persist-1", "symbol": "MSFT", "quantity": 10, "price_hint": 200.0})
    assert rec2 == rec1
    assert adapter2.get_order_status("persist-1")["fees"] == 2.5


def test_paper_broker_rejects_oversized_buy_and_uncovered_sell():
    from trading_system.app.broker.paper import PaperBrokerAdapter

    broker = PaperBrokerAdapter(initial_capital=1000.0)
    # Buy exceeding cash -> rejected, cash and positions unchanged
    bad_buy = broker.place_order(symbol="AAPL", qty=20, side="BUY", price=100.0)
    assert bad_buy["success"] is False
    assert broker.cash == 1000.0
    assert broker.get_positions() == {}

    # Sell without holding -> rejected, cash unchanged
    bad_sell = broker.place_order(symbol="AAPL", qty=5, side="SELL", price=100.0)
    assert bad_sell["success"] is False
    assert broker.cash == 1000.0


def test_backtesters_deduct_fees_handle_partial_fills_and_execute_next_bar():
    from trading_system.app.backtesting.multi_asset_engine import MultiAssetBacktester
    from trading_system.app.portfolio.basic import BasicPortfolio

    portfolio = BasicPortfolio(initial_cash=10000.0)
    dates = pd.to_datetime(["2026-12-10", "2026-12-11"], utc=True)
    df = pd.DataFrame(
        {
            "open": [100.0, 120.0],
            "high": [105.0, 125.0],
            "low": [99.0, 118.0],
            "close": [102.0, 122.0],
            "volume": [1000, 1000],
        },
        index=dates,
    )

    data_provider = MagicMock()
    data_provider.fetch_historical_data.return_value = df

    strategy = MagicMock()
    strategy.generate_signals.return_value = {"AAPL": 1}

    constructor = MagicMock()
    constructor.generate_target_weights.return_value = {"AAPL": 0.5}

    risk_engine = MagicMock()
    risk_engine.evaluate_trade.return_value = True

    adapter = PaperExecutionAdapter(slippage_bps=0.0, fixed_fee=5.0, max_fill_ratio=0.5)
    db = MagicMock()

    bt = MultiAssetBacktester(
        data_provider=data_provider,
        strategy=strategy,
        portfolio=portfolio,
        risk_engine=risk_engine,
        portfolio_constructor=constructor,
        execution_adapter=adapter,
        db_session=db,
        execute_next_bar=True,
    )
    bt.run(["AAPL"], dates[0], dates[-1], experiment_id="EXP-SET11")

    # Bar 0 signal executes at Bar 1 open (120.0) and progresses partial fill to completion ($5 * 2 = $10 fees)
    assert portfolio.positions.get("AAPL", 0.0) > 0.0
    assert portfolio.total_fees == pytest.approx(10.0)
    assert db.add.called


def test_cro_strict_schema_and_append_only_audit_log(tmp_path):
    now = datetime(2026, 12, 15, 16, 0, 0, tzinfo=timezone.utc)

    # Missing is_halted / throttle_level -> fail closed
    incomplete_path = tmp_path / "incomplete_manager.json"
    incomplete_path.write_text(
        json.dumps(
            {
                "last_update": (now - timedelta(minutes=5)).isoformat(),
                "cro_status": {"can_enter_new_trades": True, "exposure_scale_factor": 1.0},
            }
        ),
        encoding="utf-8",
    )
    res = read_pretrade_cro_authorization(manager_path=str(incomplete_path), as_of=now)
    assert res["authorized"] is False
    assert res["reason"] == "MISSING_OR_INVALID_SAFETY_FLAGS"

    # Append-only audit log + actor allowlist
    cro = ChiefRiskOfficer(state_file=str(tmp_path / "cro_audit.json"))
    cro.register_boss_ping(timestamp=now, actor="rain2002", run_id="101", authorized_actors=["rain2002"])
    cro.register_boss_ping(timestamp=now + timedelta(minutes=5), actor="rain2002", run_id="102", authorized_actors=["rain2002"])
    assert len(cro.state["boss_ping_audit_log"]) == 2
    assert cro.state["boss_ping_audit_log"][0]["run_id"] == "101"
    assert cro.state["boss_ping_audit_log"][1]["run_id"] == "102"

    with pytest.raises(PermissionError):
        cro.register_boss_ping(timestamp=now, actor="intruder", run_id="999", authorized_actors=["rain2002"])


def test_set12_sqlite_journal_partial_lifecycle_and_idempotency_conflict(tmp_path):
    from trading_system.app.broker.paper import PaperBrokerAdapter

    # require_durable=True without journal_path fails closed
    with pytest.raises(ValueError):
        PaperExecutionAdapter(require_durable=True)

    db_path = str(tmp_path / "orders.db")
    adapter = PaperExecutionAdapter(slippage_bps=0.0, fixed_fee=2.0, max_fill_ratio=0.4, journal_path=db_path)

    # Partial fill tracks requested, cumulative filled, remaining, avg price, and fees
    p1 = adapter.submit_order({"client_order_id": "life-1", "symbol": "NVDA", "quantity": 10, "price_hint": 100.0})
    assert p1["status"] == "PARTIAL_FILL"
    assert p1["requested_quantity"] == pytest.approx(10.0)
    assert p1["cumulative_filled_quantity"] == pytest.approx(4.0)
    assert p1["remaining_quantity"] == pytest.approx(6.0)
    assert p1["total_fees"] == pytest.approx(2.0)

    # Conflicting reuse of client_order_id -> REJECTED with IDEMPOTENCY_CONFLICT
    conflict = adapter.submit_order({"client_order_id": "life-1", "symbol": "AAPL", "quantity": 10, "price_hint": 100.0})
    assert conflict["status"] == "REJECTED"
    assert conflict["reason"] == "IDEMPOTENCY_CONFLICT"

    # Progress partial fill to completion after simulated restart
    adapter_restarted = PaperExecutionAdapter(slippage_bps=0.0, fixed_fee=2.0, max_fill_ratio=0.4, journal_path=db_path)
    p2 = adapter_restarted.fill_remaining("life-1", price_hint=110.0)
    assert p2["status"] == "FILLED"
    assert p2["cumulative_filled_quantity"] == pytest.approx(10.0)
    assert p2["remaining_quantity"] == pytest.approx(0.0)
    assert p2["avg_fill_price"] == pytest.approx(106.0)  # (4*100 + 6*110) / 10
    assert p2["total_fees"] == pytest.approx(4.0)

    # PaperBrokerAdapter idempotency conflict check
    broker = PaperBrokerAdapter(initial_capital=10000.0)
    ok = broker.place_order(symbol="AAPL", qty=5, side="BUY", price=100.0, client_order_id="brk-1")
    assert ok["success"] is True
    bad = broker.place_order(symbol="MSFT", qty=5, side="BUY", price=100.0, client_order_id="brk-1")
    assert bad["success"] is False
    assert "Idempotency conflict" in bad["error"]


def test_set12_cro_requires_allowlist_and_multi_asset_respects_symbol_calendar(tmp_path, monkeypatch):
    from trading_system.app.backtesting.multi_asset_engine import MultiAssetBacktester
    from trading_system.app.portfolio.basic import BasicPortfolio

    monkeypatch.delenv("CRO_AUTHORIZED_ACTORS", raising=False)
    cro = ChiefRiskOfficer(state_file=str(tmp_path / "cro_no_allow.json"))
    with pytest.raises(PermissionError):
        cro.register_boss_ping(actor="rain2002")

    # Symbol A trades on Day 0 and Day 2 (skips Day 1 holiday); Symbol B trades Day 0 and Day 1
    d0 = pd.Timestamp("2026-12-10", tz="UTC")
    d1 = pd.Timestamp("2026-12-11", tz="UTC")
    d2 = pd.Timestamp("2026-12-14", tz="UTC")

    df_a = pd.DataFrame(
        {"open": [100.0, 105.0], "high": [102.0, 108.0], "low": [99.0, 104.0], "close": [101.0, 106.0], "volume": [100, 100]},
        index=[d0, d2],
    )
    df_b = pd.DataFrame(
        {"open": [50.0, 52.0], "high": [51.0, 53.0], "low": [49.0, 51.0], "close": [50.0, 52.0], "volume": [100, 100]},
        index=[d0, d1],
    )

    data_provider = MagicMock()
    data_provider.fetch_historical_data.side_effect = lambda sym, s, e: df_a if sym == "SYM_A" else df_b

    strategy = MagicMock()
    strategy.generate_signals.return_value = {"SYM_A": 1, "SYM_B": 1}

    constructor = MagicMock()
    constructor.generate_target_weights.return_value = {"SYM_A": 0.4, "SYM_B": 0.4}

    risk_engine = MagicMock()
    risk_engine.evaluate_trade.return_value = True

    portfolio = BasicPortfolio(initial_cash=10000.0)
    adapter = PaperExecutionAdapter(slippage_bps=0.0, fixed_fee=1.0)
    bt = MultiAssetBacktester(
        data_provider=data_provider,
        strategy=strategy,
        portfolio=portfolio,
        risk_engine=risk_engine,
        portfolio_constructor=constructor,
        execution_adapter=adapter,
        execute_next_bar=True,
    )
    bt.run(["SYM_A", "SYM_B"], d0, d2, experiment_id="EXP-CAL")
    # SYM_A executes on its own next bar (d2 open = 105) even though d1 is a holiday for SYM_A
    assert portfolio.positions.get("SYM_A", 0.0) > 0.0
    assert portfolio.positions.get("SYM_B", 0.0) > 0.0


def test_set121_price_fingerprint_conflict_synchronous_full_and_etf_journal(tmp_path):
    from trading_system.app.bots.etf_gold_bot import ETFGoldsPaperRunner

    db_path = str(tmp_path / "sync_full.db")
    adapter = PaperExecutionAdapter(slippage_bps=0.0, fixed_fee=1.0, journal_path=db_path, require_durable=True)
    with adapter._connect() as conn:
        sync_mode = conn.execute("PRAGMA synchronous;").fetchone()[0]
    assert sync_mode == 2  # FULL

    ok = adapter.submit_order({"client_order_id": "px-1", "symbol": "AAPL", "quantity": 5, "price_hint": 100.0})
    assert ok["status"] == "FILLED"
    # Same symbol/qty/side but different price_hint -> must reject as IDEMPOTENCY_CONFLICT
    diff_px = adapter.submit_order({"client_order_id": "px-1", "symbol": "AAPL", "quantity": 5, "price_hint": 105.0})
    assert diff_px["status"] == "REJECTED"
    assert diff_px["reason"] == "IDEMPOTENCY_CONFLICT"

    # ETFGoldsPaperRunner wires a durable SQLite order journal
    runner = ETFGoldsPaperRunner(
        state_file=str(tmp_path / "etf_state.json"),
        trades_file=str(tmp_path / "etf_trades.csv"),
        equity_log_file=str(tmp_path / "etf_eq.csv"),
    )
    assert runner.order_journal.journal_path.endswith("etf_gold_orders.db")
    assert runner.order_journal.submit_order(
        {"client_order_id": "etf-test-1", "symbol": "GOLDBEES.NS", "quantity": 10, "price_hint": 103.0}
    )["status"] == "FILLED"


def test_set122_partial_fill_cost_basis_and_authoritative_bot_journals(tmp_path):
    from trading_system.app.bots.bond_cash_bot import BondCashPaperRunner
    from trading_system.app.bots.etf_gold_bot import ETFGoldsPaperRunner
    from trading_system.app.portfolio.basic import BasicPortfolio

    # 1. Partial-fill cost basis across different fill prices (4 @ 100 + 6 @ 110 = 1060)
    db_path = str(tmp_path / "cost_basis.db")
    adapter = PaperExecutionAdapter(slippage_bps=0.0, fixed_fee=2.0, max_fill_ratio=0.4, journal_path=db_path)
    portfolio = BasicPortfolio(initial_cash=2000.0)

    f1 = adapter.submit_order({"client_order_id": "cb-1", "symbol": "AAPL", "quantity": 10, "price_hint": 100.0})
    portfolio.update_position("AAPL", f1["filled_quantity"], f1["fill_price"], fees=f1["fees"])

    f2 = adapter.fill_remaining("cb-1", price_hint=110.0)
    delta_qty = f2["cumulative_filled_quantity"] - f1["cumulative_filled_quantity"]
    delta_fees = f2["total_fees"] - f1["fees"]
    assert f2["last_fill_price"] == pytest.approx(110.0)
    portfolio.update_position("AAPL", delta_qty, f2["last_fill_price"], fees=delta_fees)

    assert portfolio.positions["AAPL"] == pytest.approx(10.0)
    assert portfolio.cash == pytest.approx(2000.0 - (4 * 100.0 + 6 * 110.0 + 4.0))

    # 2. BondCashPaperRunner wires durable SQLite journal and authoritative order execution
    bond_runner = BondCashPaperRunner(
        state_file=str(tmp_path / "bond_state.json"),
        trades_file=str(tmp_path / "bond_trades.csv"),
        equity_log_file=str(tmp_path / "bond_eq.csv"),
    )
    assert bond_runner.order_journal.journal_path.endswith("bond_cash_orders.db")

    # 3. Rejected order from authoritative journal cannot mutate ETF bot cash/positions
    etf_runner = ETFGoldsPaperRunner(
        state_file=str(tmp_path / "etf_state.json"),
        trades_file=str(tmp_path / "etf_trades.csv"),
        equity_log_file=str(tmp_path / "etf_eq.csv"),
    )
    initial_cash = etf_runner.state["cash"]
    etf_runner.order_journal.submit_order = MagicMock(
        return_value={"order_id": "rej", "status": "REJECTED", "filled_quantity": 0.0, "fill_price": 0.0, "reason": "TEST_REJECT"}
    )
    quotes = {"GOLDBEES.NS": 100.0, "MON100.NS": 200.0, "NIFTYBEES.NS": 250.0, "MID150BEES.NS": 200.0, "LTGILTBEES.NS": 30.0}
    inav = {"MON100.NS": (200.0, datetime.now(timezone.utc))}
    etf_runner.run_daily_cycle(
        quotes=quotes,
        inav_quotes=inav,
        cro_can_enter=True,
        cro_exposure_scale=1.0,
    )
    assert etf_runner.state["cash"] == pytest.approx(initial_cash)
    assert etf_runner.state["positions"] == {}


def test_set123_gitignore_allows_production_order_dbs():
    import subprocess
    from pathlib import Path
    repo_root = Path(__file__).resolve().parents[3]
    for db_rel in ("trading_system/data/etf_gold_orders.db", "trading_system/data/bond_cash_orders.db"):
        res = subprocess.run(["git", "check-ignore", "-v", db_rel], cwd=str(repo_root), capture_output=True, text=True)
        # Exit 1 = no matching rule (not ignored); exit 0 with leading '!' rule = explicitly unignored
        assert res.returncode == 1 or f"!{db_rel}" in res.stdout, f"{db_rel} is still ignored: {res.stdout}"


def test_set123_etf_and_bond_full_fill_and_fee_reconciliation(tmp_path):
    import pandas as pd
    from trading_system.app.bots.bond_cash_bot import BondCashPaperRunner
    from trading_system.app.bots.etf_gold_bot import ETFGoldsPaperRunner

    # 1. ETF full buy + sell cycle with SQLite fee == trade_log fee reconciliation
    etf = ETFGoldsPaperRunner(
        state_file=str(tmp_path / "etf_state.json"),
        trades_file=str(tmp_path / "etf_trades.csv"),
        equity_log_file=str(tmp_path / "etf_eq.csv"),
    )
    quotes = {"GOLDBEES.NS": 100.0, "MON100.NS": 200.0, "NIFTYBEES.NS": 250.0, "MID150BEES.NS": 200.0, "LTGILTBEES.NS": 30.0}
    inav = {"MON100.NS": (200.0, datetime.now(timezone.utc))}
    res = etf.run_daily_cycle(quotes=quotes, inav_quotes=inav, cro_can_enter=True, cro_exposure_scale=1.0)
    assert res["status"] == "SUCCESS"
    assert len(etf.state["positions"]) == 5

    trades_df = pd.read_csv(tmp_path / "etf_trades.csv")
    assert len(trades_df) == 5
    for oid, applied_qty in etf.state["applied_order_fills"].items():
        rec = etf.order_journal.get_order_status(oid)
        assert rec is not None
        assert rec["status"] == "FILLED"
        assert rec["total_fees"] > 0
        matching_rows = trades_df[trades_df["symbol"] == rec["symbol"]]
        assert len(matching_rows) == 1
        assert float(matching_rows.iloc[0]["fees_paid"]) == pytest.approx(rec["total_fees"], abs=1e-2)
        assert int(matching_rows.iloc[0]["shares"]) == int(applied_qty)

    # Trigger a sell by doubling GOLDBEES.NS price and moving last_rebalance_date back 35 days
    etf.state["last_rebalance_date"] = (datetime.now(timezone.utc) - timedelta(days=35)).isoformat()
    quotes_sell = dict(quotes)
    quotes_sell["GOLDBEES.NS"] = 220.0
    res2 = etf.run_daily_cycle(quotes=quotes_sell, inav_quotes=inav, cro_can_enter=True, cro_exposure_scale=1.0)
    assert res2["status"] == "SUCCESS"
    trades_df2 = pd.read_csv(tmp_path / "etf_trades.csv")
    assert "SELL" in set(trades_df2["side"])
    sell_oids = [oid for oid in etf.state["applied_order_fills"] if "-SELL-" in oid]
    assert len(sell_oids) >= 1
    for oid in sell_oids:
        rec = etf.order_journal.get_order_status(oid)
        assert rec["status"] == "FILLED"
        assert rec["total_fees"] > 0

    # 2. Bond/Cash full buy + sell cycle with SQLite fee == trade_log fee reconciliation
    bond = BondCashPaperRunner(
        state_file=str(tmp_path / "bond_state.json"),
        trades_file=str(tmp_path / "bond_trades.csv"),
        equity_log_file=str(tmp_path / "bond_eq.csv"),
    )
    b_quotes = {"LIQUIDBEES.NS": 1000.0, "LTGILTBEES.NS": 30.0}
    eod_dt = datetime.now(timezone.utc) - timedelta(days=1)
    b_res = bond.run_daily_cycle(quotes=b_quotes, market_data={}, as_of=eod_dt)
    assert b_res["status"] == "SUCCESS"
    assert len(bond.state["positions"]) == 1
    b_trades = pd.read_csv(tmp_path / "bond_trades.csv")
    assert len(b_trades) == 1
    for oid in bond.state["applied_order_fills"]:
        rec = bond.order_journal.get_order_status(oid)
        assert rec["status"] == "FILLED"
        assert rec["total_fees"] > 0
        row = b_trades[b_trades["symbol"] == rec["symbol"]].iloc[0]
        fee_col = "fees_paid" if "fees_paid" in b_trades.columns else "fees"
        assert float(row[fee_col]) == pytest.approx(rec["total_fees"], abs=1e-2)


def test_set123_partial_fill_delta_replay_and_progression(tmp_path):
    from trading_system.app.bots.etf_gold_bot import ETFGoldsPaperRunner

    etf = ETFGoldsPaperRunner(
        state_file=str(tmp_path / "etf_state.json"),
        trades_file=str(tmp_path / "etf_trades.csv"),
        equity_log_file=str(tmp_path / "etf_eq.csv"),
    )
    etf.order_journal.max_fill_ratio = 0.5
    now_dt = datetime.now(timezone.utc)

    receipt = etf.order_journal.submit_order({
        "client_order_id": "ETF-PARTIAL-1",
        "symbol": "GOLDBEES.NS",
        "quantity": 100,
        "price_hint": 100.0,
        "fee_bps": 10.0,
        "flat_fee": 0.0,
    })
    assert receipt["status"] == "PARTIAL_FILL"
    assert receipt["filled_quantity"] == pytest.approx(50.0)

    applied1 = etf._apply_order_fill("GOLDBEES.NS", "BUY", receipt, now_dt, is_incremental=False)
    assert applied1 == 50
    assert etf.state["positions"]["GOLDBEES.NS"]["shares"] == 50
    cash_after_1 = etf.state["cash"]

    # Replaying the exact same PARTIAL_FILL receipt must apply 0 shares (no double count!)
    applied_replay = etf._apply_order_fill("GOLDBEES.NS", "BUY", receipt, now_dt, is_incremental=False)
    assert applied_replay == 0
    assert etf.state["positions"]["GOLDBEES.NS"]["shares"] == 50
    assert etf.state["cash"] == pytest.approx(cash_after_1)

    # Progress remaining 50 shares at INR 110.0 via process_open_partial_orders
    progressed = etf.process_open_partial_orders({"GOLDBEES.NS": 110.0}, now_dt)
    assert progressed == 1
    assert etf.state["positions"]["GOLDBEES.NS"]["shares"] == 100
    assert etf.state["positions"]["GOLDBEES.NS"]["entry_price"] == pytest.approx(105.0)
    final_rec = etf.order_journal.get_order_status("ETF-PARTIAL-1")
    assert final_rec["status"] == "FILLED"
    assert final_rec["remaining_quantity"] == pytest.approx(0.0)


def test_set123_crash_recovery_after_journal_commit(tmp_path):
    from trading_system.app.bots.etf_gold_bot import ETFGoldsPaperRunner

    state_f = str(tmp_path / "etf_state.json")
    trades_f = str(tmp_path / "etf_trades.csv")
    eq_f = str(tmp_path / "etf_eq.csv")

    runner1 = ETFGoldsPaperRunner(state_file=state_f, trades_file=trades_f, equity_log_file=eq_f)
    initial_cash = runner1.state["cash"]

    # Simulate crash during _save_state AFTER SQLite journal already committed
    runner1._save_state = MagicMock(side_effect=RuntimeError("simulated disk crash"))
    quotes = {"GOLDBEES.NS": 100.0, "MON100.NS": 200.0, "NIFTYBEES.NS": 250.0, "MID150BEES.NS": 200.0, "LTGILTBEES.NS": 30.0}
    inav = {"MON100.NS": (200.0, datetime.now(timezone.utc))}
    with pytest.raises(RuntimeError, match="simulated disk crash"):
        runner1.run_daily_cycle(quotes=quotes, inav_quotes=inav, cro_can_enter=True, cro_exposure_scale=1.0)

    # Restart from persisted JSON (still pre-trade) + existing SQLite journal (has committed orders):
    # Set 1.2.5 startup replay immediately recovers the 5 unapplied fills into state!
    runner2 = ETFGoldsPaperRunner(state_file=state_f, trades_file=trades_f, equity_log_file=eq_f)
    assert len(runner2.state["positions"]) == 5
    assert runner2.state["cash"] < initial_cash
    cash_replayed = runner2.state["cash"]

    # Re-running the cycle does not double-apply any order
    res = runner2.run_daily_cycle(quotes=quotes, inav_quotes=inav, cro_can_enter=True, cro_exposure_scale=1.0)
    assert res["status"] == "SUCCESS"
    assert len(runner2.state["positions"]) == 5
    assert runner2.state["cash"] == pytest.approx(cash_replayed)

    # A second run on the same day does not double-apply any order
    cash_settled = runner2.state["cash"]
    positions_settled = dict(runner2.state["positions"])
    runner2.run_daily_cycle(quotes=quotes, inav_quotes=inav, cro_can_enter=True, cro_exposure_scale=1.0)
    assert runner2.state["cash"] == pytest.approx(cash_settled)
    assert runner2.state["positions"] == positions_settled


def test_set124_missing_journal_recovery_and_fail_closed(tmp_path):
    from trading_system.app.bots.etf_gold_bot import ETFGoldsPaperRunner

    state_f = tmp_path / "etf_state.json"
    trades_f = tmp_path / "etf_trades.csv"
    eq_f = tmp_path / "etf_eq.csv"
    db_f = tmp_path / "etf_gold_orders.db"

    runner1 = ETFGoldsPaperRunner(state_file=str(state_f), trades_file=str(trades_f), equity_log_file=str(eq_f))
    quotes = {"GOLDBEES.NS": 100.0, "MON100.NS": 200.0, "NIFTYBEES.NS": 250.0, "MID150BEES.NS": 200.0, "LTGILTBEES.NS": 30.0}
    inav = {"MON100.NS": (200.0, datetime.now(timezone.utc))}
    runner1.run_daily_cycle(quotes=quotes, inav_quotes=inav, cro_can_enter=True, cro_exposure_scale=1.0)
    assert db_f.exists()

    # 1. Delete SQLite journal while state.json + trades.csv exist -> reconstructs cleanly
    db_f.unlink()
    runner_reconstructed = ETFGoldsPaperRunner(state_file=str(state_f), trades_file=str(trades_f), equity_log_file=str(eq_f))
    assert runner_reconstructed.order_journal.has_orders() is True

    # 2. Delete BOTH SQLite journal AND trades.csv while state.json has positions -> fails closed
    db_f.unlink()
    trades_f.unlink()
    with pytest.raises(RuntimeError, match="FAIL_CLOSED: SQLite executed fill history is missing/empty"):
        ETFGoldsPaperRunner(state_file=str(state_f), trades_file=str(trades_f), equity_log_file=str(eq_f))


def test_set124_pending_partial_order_reauthorization_guards(tmp_path):
    from trading_system.app.bots.etf_gold_bot import ETFGoldsPaperRunner

    etf = ETFGoldsPaperRunner(
        state_file=str(tmp_path / "etf_state.json"),
        trades_file=str(tmp_path / "etf_trades.csv"),
        equity_log_file=str(tmp_path / "etf_eq.csv"),
    )
    etf.order_journal.max_fill_ratio = 0.5
    now_dt = datetime.now(timezone.utc)

    receipt = etf.order_journal.submit_order({
        "client_order_id": "ETF-REAUTH-1",
        "symbol": "GOLDBEES.NS",
        "quantity": 100,
        "price_hint": 100.0,
        "fee_bps": 10.0,
        "flat_fee": 0.0,
    })
    etf._apply_order_fill("GOLDBEES.NS", "BUY", receipt, now_dt, is_incremental=False)
    assert etf.state["positions"]["GOLDBEES.NS"]["shares"] == 50

    # 1. Halted CRO blocks progression
    assert etf.process_open_partial_orders({"GOLDBEES.NS": 100.0}, now_dt, cro_can_enter=False, cro_exposure_scale=1.0) == 0
    assert etf.process_open_partial_orders({"GOLDBEES.NS": 100.0}, now_dt, cro_can_enter=True, cro_exposure_scale=0.0) == 0
    assert etf.state["positions"]["GOLDBEES.NS"]["shares"] == 50

    # 2. Insufficient cash blocks progression
    saved_cash = etf.state["cash"]
    etf.state["cash"] = 10.0
    assert etf.process_open_partial_orders({"GOLDBEES.NS": 100.0}, now_dt, cro_can_enter=True, cro_exposure_scale=1.0) == 0
    etf.state["cash"] = saved_cash

    # 3. Stale order (> max_order_age_hours) is cancelled rather than filled
    stale_now = now_dt + timedelta(hours=48)
    assert etf.process_open_partial_orders({"GOLDBEES.NS": 100.0}, stale_now, max_order_age_hours=36.0) == 0
    assert etf.order_journal.get_order_status("ETF-REAUTH-1")["status"] == "CANCELLED"


def test_set124_fill_id_level_idempotency(tmp_path):
    from trading_system.app.bots.etf_gold_bot import ETFGoldsPaperRunner

    etf = ETFGoldsPaperRunner(
        state_file=str(tmp_path / "etf_state.json"),
        trades_file=str(tmp_path / "etf_trades.csv"),
        equity_log_file=str(tmp_path / "etf_eq.csv"),
    )
    etf.order_journal.max_fill_ratio = 0.5
    now_dt = datetime.now(timezone.utc)

    r1 = etf.order_journal.submit_order({
        "client_order_id": "ETF-FILLID-1",
        "symbol": "GOLDBEES.NS",
        "quantity": 20,
        "price_hint": 100.0,
        "fee_bps": 10.0,
        "flat_fee": 0.0,
    })
    assert r1["fill_id"] == "ETF-FILLID-1#fill-1"
    assert etf._apply_order_fill("GOLDBEES.NS", "BUY", r1, now_dt, is_incremental=False) == 10
    assert "ETF-FILLID-1#fill-1" in etf.state["applied_fill_ids"]

    # Even if applied_order_fills were cleared, applied_fill_ids still blocks duplicate application
    etf.state["applied_order_fills"].clear()
    assert etf._apply_order_fill("GOLDBEES.NS", "BUY", r1, now_dt, is_incremental=False) == 0
    assert etf.state["positions"]["GOLDBEES.NS"]["shares"] == 10

    # Incremental fill gets #fill-2 and applies the remaining 10 shares
    assert etf.process_open_partial_orders({"GOLDBEES.NS": 105.0}, now_dt) == 1
    assert "ETF-FILLID-1#fill-2" in etf.state["applied_fill_ids"]
    assert etf.state["positions"]["GOLDBEES.NS"]["shares"] == 20
    fills = etf.order_journal.get_order_fills("ETF-FILLID-1")
    assert len(fills) == 2


def test_set125_startup_replays_missing_filled_order_after_crash(tmp_path):
    from trading_system.app.bots.etf_gold_bot import ETFGoldsPaperRunner

    state_f = str(tmp_path / "etf_state.json")
    trades_f = str(tmp_path / "etf_trades.csv")
    eq_f = str(tmp_path / "etf_eq.csv")

    r1 = ETFGoldsPaperRunner(state_file=state_f, trades_file=trades_f, equity_log_file=eq_f)
    initial_cash = r1.state["cash"]
    # Simulate order committed to SQLite (already FILLED), then crash BEFORE _save_state()
    rec = r1.order_journal.submit_order({
        "client_order_id": "ETF-CRASH-FILLED-1",
        "symbol": "GOLDBEES.NS",
        "quantity": 10,
        "price_hint": 100.0,
        "fee_bps": 10.0,
        "flat_fee": 0.0,
    })
    assert rec["status"] == "FILLED"

    # Restart: startup must replay the unapplied FILLED fill into cash, positions, and applied_fill_ids
    r2 = ETFGoldsPaperRunner(state_file=state_f, trades_file=trades_f, equity_log_file=eq_f)
    assert r2.state["positions"]["GOLDBEES.NS"]["shares"] == 10
    assert r2.state["cash"] == pytest.approx(initial_cash - (10 * 100.0 + 1.0))
    assert "ETF-CRASH-FILLED-1#fill-1" in r2.state["applied_fill_ids"]

    # Second restart must not double-apply
    r3 = ETFGoldsPaperRunner(state_file=state_f, trades_file=trades_f, equity_log_file=eq_f)
    assert r3.state["positions"]["GOLDBEES.NS"]["shares"] == 10
    assert r3.state["cash"] == pytest.approx(r2.state["cash"])


def test_set125_incomplete_journal_fails_closed(tmp_path):
    import json
    from trading_system.app.bots.etf_gold_bot import ETFGoldsPaperRunner

    state_f = tmp_path / "etf_state.json"
    trades_f = tmp_path / "etf_trades.csv"
    eq_f = tmp_path / "etf_eq.csv"

    r1 = ETFGoldsPaperRunner(state_file=str(state_f), trades_file=str(trades_f), equity_log_file=str(eq_f))
    r1.order_journal.submit_order({
        "client_order_id": "ETF-INC-1",
        "symbol": "GOLDBEES.NS",
        "quantity": 20,
        "price_hint": 100.0,
        "fee_bps": 0.0,
        "flat_fee": 0.0,
    })
    # Corrupt state to claim 50 shares while SQLite only has 20 shares
    r1.state["positions"]["GOLDBEES.NS"] = {"shares": 50, "entry_price": 100.0, "last_price": 100.0}
    r1.state["applied_fill_ids"] = ["ETF-INC-1#fill-1"]
    state_f.write_text(json.dumps(r1.state))

    with pytest.raises(RuntimeError, match="does not reconcile with portfolio shares"):
        ETFGoldsPaperRunner(state_file=str(state_f), trades_file=str(trades_f), equity_log_file=str(eq_f))


def test_set125_retried_multi_fill_uses_individual_fill_fees(tmp_path):
    from trading_system.app.bots.etf_gold_bot import ETFGoldsPaperRunner

    etf = ETFGoldsPaperRunner(
        state_file=str(tmp_path / "etf_state.json"),
        trades_file=str(tmp_path / "etf_trades.csv"),
        equity_log_file=str(tmp_path / "etf_eq.csv"),
    )
    etf.order_journal.max_fill_ratio = 0.5
    now_dt = datetime.now(timezone.utc)

    r1 = etf.order_journal.submit_order({
        "client_order_id": "ETF-MULTIFEE-1",
        "symbol": "GOLDBEES.NS",
        "quantity": 20,
        "price_hint": 100.0,
        "fee_bps": 100.0,
        "flat_fee": 0.0,
    })
    etf._apply_order_fill("GOLDBEES.NS", "BUY", r1, now_dt)
    cash_after_1 = etf.state["cash"]  # deducted 10*100 + 10.0 fee = 1010.0

    # Progress #fill-2 in DB without applying yet, then replay full order receipt
    r2 = etf.order_journal.fill_remaining("ETF-MULTIFEE-1", price_hint=100.0, fee_bps=150.0, flat_fee=0.0)
    assert r2["total_fees"] == pytest.approx(25.0)
    # Apply via receipt (non-incremental path): must only deduct #fill-2's 15.0 fee, NOT 25.0!
    etf._apply_order_fill("GOLDBEES.NS", "BUY", r2, now_dt, is_incremental=False)
    assert etf.state["positions"]["GOLDBEES.NS"]["shares"] == 20
    assert etf.state["cash"] == pytest.approx(cash_after_1 - (10 * 100.0 + 15.0))


def test_set125_fingerprint_includes_fee_assumptions(tmp_path):
    adapter = PaperExecutionAdapter(slippage_bps=0.0, fixed_fee=1.0, journal_path=str(tmp_path / "fp.db"))
    ok = adapter.submit_order({"client_order_id": "fp-fee-1", "symbol": "AAPL", "quantity": 5, "price_hint": 100.0, "fee_bps": 10.0})
    assert ok["status"] == "FILLED"
    conflict = adapter.submit_order({"client_order_id": "fp-fee-1", "symbol": "AAPL", "quantity": 5, "price_hint": 100.0, "fee_bps": 25.0})
    assert conflict["status"] == "REJECTED"
    assert conflict["reason"] == "IDEMPOTENCY_CONFLICT"


def test_set125_invalid_timestamp_cancels_partial_order(tmp_path):
    from trading_system.app.bots.etf_gold_bot import ETFGoldsPaperRunner

    etf = ETFGoldsPaperRunner(
        state_file=str(tmp_path / "etf_state.json"),
        trades_file=str(tmp_path / "etf_trades.csv"),
        equity_log_file=str(tmp_path / "etf_eq.csv"),
    )
    etf.order_journal.max_fill_ratio = 0.5
    now_dt = datetime.now(timezone.utc)
    r1 = etf.order_journal.submit_order({
        "client_order_id": "ETF-BADTS-1",
        "symbol": "GOLDBEES.NS",
        "quantity": 20,
        "price_hint": 100.0,
        "fee_bps": 0.0,
        "flat_fee": 0.0,
    })
    etf._apply_order_fill("GOLDBEES.NS", "BUY", r1, now_dt)

    with etf.order_journal._conn_ctx() as conn:
        conn.execute("UPDATE paper_orders SET created_at = 'not-a-timestamp' WHERE order_id = 'ETF-BADTS-1'")

    assert etf.process_open_partial_orders({"GOLDBEES.NS": 100.0}, now_dt) == 0
    assert etf.order_journal.get_order_status("ETF-BADTS-1")["status"] == "CANCELLED"


def test_set126_crash_boundaries_and_double_recovery_idempotency(tmp_path):
    import pandas as pd
    from trading_system.app.bots.bond_cash_bot import BondCashPaperRunner
    from trading_system.app.bots.etf_gold_bot import ETFGoldsPaperRunner

    # A. ETF: Crash after CSV append before JSON persistence -> no duplicate CSV row, idempotent 2nd run
    state_f = str(tmp_path / "etf_state.json")
    trades_f = str(tmp_path / "etf_trades.csv")
    eq_f = str(tmp_path / "etf_eq.csv")
    r1 = ETFGoldsPaperRunner(state_file=state_f, trades_file=trades_f, equity_log_file=eq_f)
    initial_cash = r1.state["cash"]
    r1._save_state = MagicMock(side_effect=RuntimeError("crash after csv"))
    rec = r1.order_journal.submit_order({
        "client_order_id": "ETF-CSVCRASH-1",
        "symbol": "GOLDBEES.NS",
        "quantity": 10,
        "price_hint": 100.0,
        "fee_bps": 10.0,
        "flat_fee": 0.0,
    })
    r1._apply_order_fill("GOLDBEES.NS", "BUY", rec, datetime.now(timezone.utc))
    with pytest.raises(RuntimeError, match="crash after csv"):
        r1._save_state()

    # CSV already has 1 row, JSON still empty
    assert len(pd.read_csv(trades_f)) == 1
    r2 = ETFGoldsPaperRunner(state_file=state_f, trades_file=trades_f, equity_log_file=eq_f)
    assert r2.state["positions"]["GOLDBEES.NS"]["shares"] == 10
    assert r2.state["cash"] == pytest.approx(initial_cash - 1001.0)
    assert len(pd.read_csv(trades_f)) == 1  # NOT duplicated!

    # Second recovery run changes nothing
    r3 = ETFGoldsPaperRunner(state_file=state_f, trades_file=trades_f, equity_log_file=eq_f)
    assert r3.state["cash"] == pytest.approx(r2.state["cash"])
    assert r3.state["positions"] == r2.state["positions"]
    assert len(pd.read_csv(trades_f)) == 1

    # B. ETF: Crash after portfolio update before CSV logging
    r3._save_state = MagicMock(side_effect=RuntimeError("crash before csv"))
    r3.log_trade = MagicMock(side_effect=RuntimeError("csv write failed"))
    rec2 = r3.order_journal.submit_order({
        "client_order_id": "ETF-PRECSV-1",
        "symbol": "MON100.NS",
        "quantity": 5,
        "price_hint": 200.0,
        "fee_bps": 10.0,
        "flat_fee": 0.0,
    })
    with pytest.raises(RuntimeError, match="csv write failed"):
        r3._apply_order_fill("MON100.NS", "BUY", rec2, datetime.now(timezone.utc))
    r4 = ETFGoldsPaperRunner(state_file=state_f, trades_file=trades_f, equity_log_file=eq_f)
    assert r4.state["positions"]["MON100.NS"]["shares"] == 5
    assert len(pd.read_csv(trades_f)) == 2

    # C. Bond/Cash: Crash after SQLite commit before JSON save
    b_state = str(tmp_path / "bond_state.json")
    b_trades = str(tmp_path / "bond_trades.csv")
    b_eq = str(tmp_path / "bond_eq.csv")
    b1 = BondCashPaperRunner(state_file=b_state, trades_file=b_trades, equity_log_file=b_eq)
    b_init = b1.state["cash"]
    b1.order_journal.submit_order({
        "client_order_id": "BOND-CRASH-1",
        "symbol": "LIQUIDBEES.NS",
        "quantity": 10,
        "price_hint": 1000.0,
        "fee_bps": 10.0,
        "flat_fee": 0.0,
    })
    b2 = BondCashPaperRunner(state_file=b_state, trades_file=b_trades, equity_log_file=b_eq)
    assert b2.state["positions"]["LIQUIDBEES.NS"]["shares"] == 10
    assert b2.state["cash"] == pytest.approx(b_init - 10010.0)
    assert len(pd.read_csv(b_trades)) == 1


def test_set126_rejected_order_only_and_missing_position_fail_closed(tmp_path):
    import json
    from trading_system.app.bots.etf_gold_bot import ETFGoldsPaperRunner

    # 1. Rejected order in SQLite with active positions in JSON (and no fills) -> must FAIL CLOSED
    s1 = tmp_path / "s1.json"
    t1 = tmp_path / "t1.csv"
    e1 = tmp_path / "e1.csv"
    r1 = ETFGoldsPaperRunner(state_file=str(s1), trades_file=str(t1), equity_log_file=str(e1))
    r1.order_journal.submit_order({"client_order_id": "REJ-ONLY", "symbol": "GOLDBEES.NS", "quantity": 0, "price_hint": -1.0})
    r1.state["positions"]["GOLDBEES.NS"] = {"shares": 10, "entry_price": 100.0, "last_price": 100.0}
    s1.write_text(json.dumps(r1.state))
    with pytest.raises(RuntimeError, match="executed fill history is missing"):
        ETFGoldsPaperRunner(state_file=str(s1), trades_file=str(t1), equity_log_file=str(e1))

    # 2. Missing position in portfolio JSON while SQLite has fill -> must FAIL CLOSED
    s2 = tmp_path / "s2.json"
    t2 = tmp_path / "t2.csv"
    e2 = tmp_path / "e2.csv"
    r2 = ETFGoldsPaperRunner(state_file=str(s2), trades_file=str(t2), equity_log_file=str(e2))
    rec = r2.order_journal.submit_order({
        "client_order_id": "ETF-MISS-POS",
        "symbol": "GOLDBEES.NS",
        "quantity": 10,
        "price_hint": 100.0,
        "fee_bps": 0.0,
        "flat_fee": 0.0,
    })
    r2._apply_order_fill("GOLDBEES.NS", "BUY", rec, datetime.now(timezone.utc))
    r2._save_state()
    # Corrupt JSON by deleting GOLDBEES.NS from positions while keeping applied_fill_ids
    r2.state["positions"].pop("GOLDBEES.NS")
    s2.write_text(json.dumps(r2.state))
    with pytest.raises(RuntimeError, match="does not reconcile with portfolio shares"):
        ETFGoldsPaperRunner(state_file=str(s2), trades_file=str(t2), equity_log_file=str(e2))


def test_set126_historical_sell_uses_original_fill_timestamp_for_tax(tmp_path):
    import pandas as pd
    from trading_system.app.bots.etf_gold_bot import ETFGoldsPaperRunner

    s_f = str(tmp_path / "s.json")
    t_f = str(tmp_path / "t.csv")
    e_f = str(tmp_path / "e.csv")
    r1 = ETFGoldsPaperRunner(state_file=s_f, trades_file=t_f, equity_log_file=e_f)
    buy_dt = datetime(2025, 1, 1, 10, 0, 0, tzinfo=timezone.utc)
    buy_rec = r1.order_journal.submit_order({
        "client_order_id": "ETF-HIST-BUY",
        "symbol": "GOLDBEES.NS",
        "quantity": 10,
        "price_hint": 100.0,
        "fee_bps": 0.0,
        "flat_fee": 0.0,
    })
    r1._apply_order_fill("GOLDBEES.NS", "BUY", buy_rec, buy_dt)
    r1._save_state()

    # Commit a SELL fill with original timestamp 2025-06-01 (151 days -> STCG 15%, NOT 2026 LTCG 12.5%)
    sell_rec = r1.order_journal.submit_order({
        "client_order_id": "ETF-HIST-SELL",
        "symbol": "GOLDBEES.NS",
        "quantity": -10,
        "price_hint": 200.0,
        "fee_bps": 0.0,
        "flat_fee": 0.0,
    })
    assert sell_rec["status"] == "FILLED"
    with r1.order_journal._conn_ctx() as conn:
        conn.execute(
            "UPDATE paper_fills SET created_at = '2025-06-01 10:00:00' WHERE order_id = 'ETF-HIST-SELL'"
        )

    r2 = ETFGoldsPaperRunner(state_file=s_f, trades_file=t_f, equity_log_file=e_f)
    df = pd.read_csv(t_f)
    sell_row = df[df["side"] == "SELL"].iloc[0]
    # Gain = (200 - 100) * 10 = 1000; STCG 15% = 150.0 (not LTCG 125.0)
    assert float(sell_row["tax_paid"]) == pytest.approx(150.0)
    assert str(sell_row["timestamp"]).startswith("2025-06-01")


def test_set126_multiple_partial_fills_restart_recovery(tmp_path):
    import pandas as pd
    from trading_system.app.bots.etf_gold_bot import ETFGoldsPaperRunner

    s_f = str(tmp_path / "s.json")
    t_f = str(tmp_path / "t.csv")
    e_f = str(tmp_path / "e.csv")
    r1 = ETFGoldsPaperRunner(state_file=s_f, trades_file=t_f, equity_log_file=e_f)
    init_cash = r1.state["cash"]
    r1.order_journal.max_fill_ratio = 0.5
    r1.order_journal.submit_order({
        "client_order_id": "ETF-MP-1",
        "symbol": "GOLDBEES.NS",
        "quantity": 20,
        "price_hint": 100.0,
        "fee_bps": 10.0,
        "flat_fee": 0.0,
    })
    r1.order_journal.fill_remaining("ETF-MP-1", price_hint=110.0, fee_bps=10.0, flat_fee=0.0)

    # Crash before JSON save -> restart replays both partial fills with exact weighted cost basis & fees
    r2 = ETFGoldsPaperRunner(state_file=s_f, trades_file=t_f, equity_log_file=e_f)
    assert r2.state["positions"]["GOLDBEES.NS"]["shares"] == 20
    assert r2.state["positions"]["GOLDBEES.NS"]["entry_price"] == pytest.approx(105.0)
    assert r2.state["cash"] == pytest.approx(init_cash - (1000.0 + 1.0 + 1100.0 + 1.1))
    assert len(pd.read_csv(t_f)) == 2


def test_set127_invalid_fill_timestamp_fails_closed(tmp_path):
    from trading_system.app.bots.etf_gold_bot import ETFGoldsPaperRunner

    s_f = str(tmp_path / "s.json")
    t_f = str(tmp_path / "t.csv")
    e_f = str(tmp_path / "e.csv")
    r1 = ETFGoldsPaperRunner(state_file=s_f, trades_file=t_f, equity_log_file=e_f)
    r1.order_journal.submit_order({
        "client_order_id": "ETF-BAD-FILL-TS",
        "symbol": "GOLDBEES.NS",
        "quantity": 10,
        "price_hint": 100.0,
        "fee_bps": 0.0,
        "flat_fee": 0.0,
    })
    with r1.order_journal._conn_ctx() as conn:
        conn.execute("UPDATE paper_fills SET created_at = 'not-a-date' WHERE order_id = 'ETF-BAD-FILL-TS'")

    with pytest.raises(ValueError, match="FAIL_CLOSED: Invalid historical fill timestamp"):
        ETFGoldsPaperRunner(state_file=s_f, trades_file=t_f, equity_log_file=e_f)


def test_set127_1to1_trade_log_reconciliation_catches_duplicate_and_unexpected(tmp_path):
    import pandas as pd
    from trading_system.app.bots.etf_gold_bot import ETFGoldsPaperRunner

    s_f = str(tmp_path / "s.json")
    t_f = str(tmp_path / "t.csv")
    e_f = str(tmp_path / "e.csv")
    r1 = ETFGoldsPaperRunner(state_file=s_f, trades_file=t_f, equity_log_file=e_f)
    rec = r1.order_journal.submit_order({
        "client_order_id": "ETF-1TO1-1",
        "symbol": "GOLDBEES.NS",
        "quantity": 10,
        "price_hint": 100.0,
        "fee_bps": 0.0,
        "flat_fee": 0.0,
    })
    r1._apply_order_fill("GOLDBEES.NS", "BUY", rec, datetime.now(timezone.utc))
    r1._save_state()

    # 1. Duplicate fill_id row in CSV -> fails closed
    df = pd.read_csv(t_f, dtype={"fill_id": str})
    pd.concat([df, df], ignore_index=True).to_csv(t_f, index=False)
    with pytest.raises(RuntimeError, match="Duplicate fill_id detected"):
        ETFGoldsPaperRunner(state_file=s_f, trades_file=t_f, equity_log_file=e_f)

    # 2. Equal count but wrong/unexpected fill_id -> fails closed
    df_bad = df.copy()
    df_bad.loc[0, "fill_id"] = "UNEXPECTED-FILL-999"
    df_bad.to_csv(t_f, index=False)
    with pytest.raises(RuntimeError, match="Trade log missing fill_id"):
        ETFGoldsPaperRunner(state_file=s_f, trades_file=t_f, equity_log_file=e_f)


def test_set127_independent_sqlite_fill_tax_reconciliation(tmp_path):
    import pandas as pd
    from trading_system.app.bots.etf_gold_bot import ETFGoldsPaperRunner

    s_f = str(tmp_path / "s.json")
    t_f = str(tmp_path / "t.csv")
    e_f = str(tmp_path / "e.csv")
    r1 = ETFGoldsPaperRunner(state_file=s_f, trades_file=t_f, equity_log_file=e_f)
    buy_rec = r1.order_journal.submit_order({
        "client_order_id": "ETF-TAX-BUY",
        "symbol": "GOLDBEES.NS",
        "quantity": 10,
        "price_hint": 100.0,
        "fee_bps": 0.0,
        "flat_fee": 0.0,
    })
    r1._apply_order_fill("GOLDBEES.NS", "BUY", buy_rec, datetime(2025, 1, 1, tzinfo=timezone.utc))
    sell_rec = r1.order_journal.submit_order({
        "client_order_id": "ETF-TAX-SELL",
        "symbol": "GOLDBEES.NS",
        "quantity": -10,
        "price_hint": 200.0,
        "fee_bps": 0.0,
        "flat_fee": 0.0,
    })
    r1._apply_order_fill("GOLDBEES.NS", "SELL", sell_rec, datetime(2025, 6, 1, tzinfo=timezone.utc))
    r1._save_state()

    # Verify fill_tax is persisted directly in SQLite
    fills = r1.order_journal.get_order_fills("ETF-TAX-SELL")
    assert fills[0]["fill_tax"] == pytest.approx(150.0)

    # Tamper with CSV tax_paid -> independent SQLite fill_tax check catches mismatch
    df = pd.read_csv(t_f, dtype={"fill_id": str})
    df.loc[df["side"] == "SELL", "tax_paid"] = 0.0
    df.to_csv(t_f, index=False)
    with pytest.raises(RuntimeError, match="Tax ledger mismatch"):
        ETFGoldsPaperRunner(state_file=s_f, trades_file=t_f, equity_log_file=e_f)


def test_set127_locked_atomic_csv_logging(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    import pandas as pd
    from trading_system.app.bots.recovery_integrity import append_trade_idempotent

    t_f = str(tmp_path / "concurrent_trades.csv")
    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(
            pool.map(
                lambda _: append_trade_idempotent(
                    trades_file=t_f,
                    bot_name="ETF_AND_GOLD",
                    symbol="GOLDBEES.NS",
                    side="BUY",
                    shares=10,
                    price=100.0,
                    total_cost=1001.0,
                    fees=1.0,
                    tax=0.0,
                    fill_id="CONC-FILL-1",
                ),
                range(8),
            )
        )
    assert results.count(True) == 1
    assert len(pd.read_csv(t_f)) == 1
    assert not (tmp_path / "concurrent_trades.csv.lock").exists()


def test_set128_swapped_per_fill_tax_and_record_fill_tax_rowcount(tmp_path):
    import pandas as pd
    from trading_system.app.bots.etf_gold_bot import ETFGoldsPaperRunner

    s_f = str(tmp_path / "s.json")
    t_f = str(tmp_path / "t.csv")
    e_f = str(tmp_path / "e.csv")
    r1 = ETFGoldsPaperRunner(state_file=s_f, trades_file=t_f, equity_log_file=e_f)

    # record_fill_tax on nonexistent fill_id must fail closed
    with pytest.raises(RuntimeError, match="record_fill_tax expected 1 updated row"):
        r1.order_journal.record_fill_tax("NONEXISTENT#fill-1", 10.0)

    buy_rec = r1.order_journal.submit_order({
        "client_order_id": "ETF-SWAP-BUY",
        "symbol": "GOLDBEES.NS",
        "quantity": 20,
        "price_hint": 100.0,
        "fee_bps": 0.0,
        "flat_fee": 0.0,
    })
    r1._apply_order_fill("GOLDBEES.NS", "BUY", buy_rec, datetime(2025, 1, 1, tzinfo=timezone.utc))

    # Two sells with different taxes
    s1 = r1.order_journal.submit_order({"client_order_id": "ETF-SWAP-S1", "symbol": "GOLDBEES.NS", "quantity": -10, "price_hint": 150.0, "fee_bps": 0.0, "flat_fee": 0.0})
    r1._apply_order_fill("GOLDBEES.NS", "SELL", s1, datetime(2025, 3, 1, tzinfo=timezone.utc))
    s2 = r1.order_journal.submit_order({"client_order_id": "ETF-SWAP-S2", "symbol": "GOLDBEES.NS", "quantity": -10, "price_hint": 200.0, "fee_bps": 0.0, "flat_fee": 0.0})
    r1._apply_order_fill("GOLDBEES.NS", "SELL", s2, datetime(2025, 4, 1, tzinfo=timezone.utc))
    r1._save_state()

    # Swap tax_paid between S1 and S2 in CSV (aggregate total unchanged!) -> per-fill check MUST fail closed
    df = pd.read_csv(t_f, dtype={"fill_id": str})
    t1 = float(df.loc[df["fill_id"] == "ETF-SWAP-S1#fill-1", "tax_paid"].iloc[0])
    t2 = float(df.loc[df["fill_id"] == "ETF-SWAP-S2#fill-1", "tax_paid"].iloc[0])
    df.loc[df["fill_id"] == "ETF-SWAP-S1#fill-1", "tax_paid"] = t2
    df.loc[df["fill_id"] == "ETF-SWAP-S2#fill-1", "tax_paid"] = t1
    df.to_csv(t_f, index=False)

    with pytest.raises(RuntimeError, match="Content mismatch for fill_id="):
        ETFGoldsPaperRunner(state_file=s_f, trades_file=t_f, equity_log_file=e_f)


def test_set128_stale_lock_recovery_and_active_lock_timeout(tmp_path):
    import os
    import socket
    import time
    from trading_system.app.bots.recovery_integrity import _file_lock

    target = str(tmp_path / "trades.csv")
    lock_path = f"{target}.lock"

    # 1. Stale lock owned by a dead PID older than stale_after_s is recovered cleanly
    with open(lock_path, "w") as f:
        f.write(f"{socket.gethostname()}|99999999|0.0")
    old_ts = time.time() - 120.0
    os.utime(lock_path, (old_ts, old_ts))
    with _file_lock(target, timeout_s=0.5, stale_after_s=1.0):
        assert os.path.exists(lock_path)
    assert not os.path.exists(lock_path)

    # 2. Fresh active lock times out fail-closed
    with open(lock_path, "w") as f:
        f.write(f"{socket.gethostname()}|{os.getpid()}|now")
    with pytest.raises(TimeoutError, match="FAIL_CLOSED: Timed out acquiring trade log lock"):
        with _file_lock(target, timeout_s=0.1, stale_after_s=60.0):
            pass


def test_set128_crash_after_tax_before_csv_and_double_recovery_both_bots(tmp_path):
    import pandas as pd
    from trading_system.app.bots.bond_cash_bot import BondCashPaperRunner
    from trading_system.app.bots.etf_gold_bot import ETFGoldsPaperRunner

    for RunnerCls, sym, qty, px_buy, px_sell in (
        (ETFGoldsPaperRunner, "GOLDBEES.NS", 10, 100.0, 200.0),
        (BondCashPaperRunner, "LTGILTBEES.NS", 10, 100.0, 200.0),
    ):
        sub = tmp_path / sym.replace(".", "_")
        sub.mkdir()
        s_f = str(sub / "state.json")
        t_f = str(sub / "trades.csv")
        e_f = str(sub / "eq.csv")

        r1 = RunnerCls(state_file=s_f, trades_file=t_f, equity_log_file=e_f)
        b_rec = r1.order_journal.submit_order({"client_order_id": f"{sym}-B", "symbol": sym, "quantity": qty, "price_hint": px_buy, "fee_bps": 0.0, "flat_fee": 0.0})
        r1._apply_order_fill(sym, "BUY", b_rec, datetime(2025, 1, 1, tzinfo=timezone.utc))
        r1._save_state()

        # Simulate SELL where record_fill_tax succeeds, then crash BEFORE CSV/state save
        s_rec = r1.order_journal.submit_order({"client_order_id": f"{sym}-S", "symbol": sym, "quantity": -qty, "price_hint": px_sell, "fee_bps": 0.0, "flat_fee": 0.0})
        with r1.order_journal._conn_ctx() as conn:
            conn.execute("UPDATE paper_fills SET created_at = '2025-06-01 10:00:00' WHERE order_id = ?", (f"{sym}-S",))
        r1.log_trade = MagicMock(side_effect=RuntimeError("crash after tax before csv"))
        with pytest.raises(RuntimeError, match="crash after tax before csv"):
            r1._apply_order_fill(sym, "SELL", s_rec, datetime(2025, 6, 1, 10, 0, 0, tzinfo=timezone.utc))

        # Restart recovers cleanly (including SQLite fill_tax and CSV)
        r2 = RunnerCls(state_file=s_f, trades_file=t_f, equity_log_file=e_f)
        assert sym not in r2.state["positions"]
        assert len(pd.read_csv(t_f)) == 2
        cash_r2 = r2.state["cash"]

        # Second restart changes nothing
        r3 = RunnerCls(state_file=s_f, trades_file=t_f, equity_log_file=e_f)
        assert r3.state["cash"] == pytest.approx(cash_r2)
        assert r3.state["positions"] == r2.state["positions"]
        assert len(pd.read_csv(t_f)) == 2


def test_set129_bond_carry_ledger_and_crash_replay(tmp_path):
    import pandas as pd
    from trading_system.app.bots.bond_cash_bot import BondCashPaperRunner

    s_f = str(tmp_path / "b_state.json")
    t_f = str(tmp_path / "b_trades.csv")
    e_f = str(tmp_path / "b_eq.csv")

    b1 = BondCashPaperRunner(state_file=s_f, trades_file=t_f, equity_log_file=e_f)
    b_quotes = {"LIQUIDBEES.NS": 1000.0, "LTGILTBEES.NS": 30.0}
    day1 = datetime(2026, 12, 14, 10, 30, tzinfo=timezone.utc)
    res1 = b1.run_daily_cycle(quotes=b_quotes, market_data={}, as_of=day1)
    assert res1["status"] == "SUCCESS"

    # Day 2 accrues daily carry and records it in SQLite paper_cash_events
    day2 = datetime(2026, 12, 15, 10, 30, tzinfo=timezone.utc)
    res2 = b1.run_daily_cycle(quotes=b_quotes, market_data={}, as_of=day2)
    assert res2["daily_carry_credited"] > 0
    events = b1.order_journal.get_all_cash_events()
    assert len(events) == 1
    assert events[0]["event_type"] == "DIVIDEND_CARRY"
    assert events[0]["amount"] == pytest.approx(res2["daily_carry_credited"])

    # Restart reconciles cash + carry + fills cleanly; second restart changes nothing
    b2 = BondCashPaperRunner(state_file=s_f, trades_file=t_f, equity_log_file=e_f)
    assert b2.state["cash"] == pytest.approx(b1.state["cash"])
    assert b2.state["total_carry_earned"] == pytest.approx(b1.state["total_carry_earned"])

    # Crash after recording a new carry event in SQLite before saving JSON -> restart replays it
    b2.order_journal.record_cash_event("CARRY-2026-12-16", "DIVIDEND_CARRY", 5.25, "2026-12-16", "LIQUIDBEES.NS")
    b3 = BondCashPaperRunner(state_file=s_f, trades_file=t_f, equity_log_file=e_f)
    assert b3.state["cash"] == pytest.approx(b2.state["cash"] + 5.25)
    assert b3.state["total_carry_earned"] == pytest.approx(b2.state["total_carry_earned"] + 5.25)
    assert "CARRY-2026-12-16" in b3.state["applied_cash_event_ids"]
    assert len(pd.read_csv(t_f)) == 3


def test_set129_ownership_aware_lock_protects_live_pid_and_races_dead_pid(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    import os
    import socket
    import time
    from trading_system.app.bots.recovery_integrity import _file_lock

    target = str(tmp_path / "race.csv")
    lock_path = f"{target}.lock"

    # 1. Live PID holding an aged lock (> stale_after_s) MUST NOT be evicted
    with open(lock_path, "w") as f:
        f.write(f"{socket.gethostname()}|{os.getpid()}|0.0")
    old_ts = time.time() - 120.0
    os.utime(lock_path, (old_ts, old_ts))
    with pytest.raises(TimeoutError, match="FAIL_CLOSED: Timed out acquiring trade log lock"):
        with _file_lock(target, timeout_s=0.1, stale_after_s=0.05):
            pass
    os.unlink(lock_path)

    # 2. Competing threads racing to reclaim an aged lock owned by a dead PID
    with open(lock_path, "w") as f:
        f.write(f"{socket.gethostname()}|99999999|0.0")
    os.utime(lock_path, (old_ts, old_ts))

    def _acquire_and_count(i: int) -> int:
        with _file_lock(target, timeout_s=2.0, stale_after_s=0.05):
            time.sleep(0.01)
            return i

    with ThreadPoolExecutor(max_workers=4) as pool:
        res = list(pool.map(_acquire_and_count, range(4)))
    assert sorted(res) == [0, 1, 2, 3]
    assert not os.path.exists(lock_path)


def test_set1210_cash_event_1to1_reconciliation_and_conflict(tmp_path):
    import pandas as pd
    from trading_system.app.bots.bond_cash_bot import BondCashPaperRunner

    s_f = str(tmp_path / "b_state.json")
    t_f = str(tmp_path / "b_trades.csv")
    e_f = str(tmp_path / "b_eq.csv")

    b1 = BondCashPaperRunner(state_file=s_f, trades_file=t_f, equity_log_file=e_f)
    b_quotes = {"LIQUIDBEES.NS": 1000.0, "LTGILTBEES.NS": 30.0}
    b1.run_daily_cycle(quotes=b_quotes, market_data={}, as_of=datetime(2026, 12, 14, 10, 30, tzinfo=timezone.utc))
    res2 = b1.run_daily_cycle(quotes=b_quotes, market_data={}, as_of=datetime(2026, 12, 15, 10, 30, tzinfo=timezone.utc))
    amt = res2["daily_carry_credited"]

    # 1. Identical duplicate event_id is idempotent (returns False); conflicting amount fails closed
    assert b1.order_journal.record_cash_event("CARRY-2026-12-15", "DIVIDEND_CARRY", amt, "2026-12-15", "LIQUIDBEES.NS") is False
    with pytest.raises(RuntimeError, match="FAIL_CLOSED: CASH_EVENT_CONFLICT"):
        b1.order_journal.record_cash_event("CARRY-2026-12-15", "DIVIDEND_CARRY", amt + 10.0, "2026-12-15", "LIQUIDBEES.NS")

    # 2. Tamper CSV cash event amount -> 1-to-1 cash-event reconciliation fails closed
    df = pd.read_csv(t_f, dtype={"fill_id": str})
    df.loc[df["fill_id"] == "CARRY-2026-12-15", "net_cash_impact"] = -999.0
    df.to_csv(t_f, index=False)
    with pytest.raises(RuntimeError, match="Cash event mismatch"):
        BondCashPaperRunner(state_file=s_f, trades_file=t_f, equity_log_file=e_f)


def test_set1210_carry_replay_restores_last_carry_date_and_same_session_idempotency(tmp_path):
    from trading_system.app.bots.bond_cash_bot import BondCashPaperRunner

    s_f = str(tmp_path / "b_state.json")
    t_f = str(tmp_path / "b_trades.csv")
    e_f = str(tmp_path / "b_eq.csv")

    b1 = BondCashPaperRunner(state_file=s_f, trades_file=t_f, equity_log_file=e_f)
    b_quotes = {"LIQUIDBEES.NS": 1000.0, "LTGILTBEES.NS": 30.0}
    b1.run_daily_cycle(quotes=b_quotes, market_data={}, as_of=datetime(2026, 12, 14, 10, 30, tzinfo=timezone.utc))

    # Crash after SQLite carry insert before JSON save
    b1.order_journal.record_cash_event("CARRY-2026-12-15", "DIVIDEND_CARRY", 4.5, "2026-12-15", "LIQUIDBEES.NS")
    b2 = BondCashPaperRunner(state_file=s_f, trades_file=t_f, equity_log_file=e_f)
    assert b2.state["last_carry_date"] == "2026-12-15"

    # Running another cycle on the same session date reports 0.0 newly credited carry
    res_repeat = b2.run_daily_cycle(quotes=b_quotes, market_data={}, as_of=datetime(2026, 12, 15, 10, 30, tzinfo=timezone.utc))
    assert res_repeat["daily_carry_credited"] == pytest.approx(0.0)


def test_set1210_remote_host_expired_lease_reclamation(tmp_path):
    import os
    import time
    from trading_system.app.bots.recovery_integrity import _file_lock

    target = str(tmp_path / "remote.csv")
    lock_path = f"{target}.lock"

    # 1. Active (unexpired) remote lease -> times out fail-closed
    with open(lock_path, "w") as f:
        f.write(f"remote-runner-2|4321|{time.time() + 60.0:.3f}|abc123")
    with pytest.raises(TimeoutError, match="FAIL_CLOSED: Timed out acquiring trade log lock"):
        with _file_lock(target, timeout_s=0.1, stale_after_s=60.0):
            pass

    # 2. Expired remote lease -> safely reclaimed atomically
    with open(lock_path, "w") as f:
        f.write(f"remote-runner-2|4321|{time.time() - 10.0:.3f}|abc123")
    with _file_lock(target, timeout_s=0.5, stale_after_s=60.0):
        assert os.path.exists(lock_path)
    assert not os.path.exists(lock_path)


def test_set1211_lease_renewal_and_fencing_token_check(tmp_path):
    import time
    from trading_system.app.bots.recovery_integrity import _file_lock

    target = str(tmp_path / "lease.csv")
    with _file_lock(target, timeout_s=1.0, stale_after_s=0.15) as lease:
        _, _, exp1, _ = lease.read_owner()
        time.sleep(0.25)
        _, _, exp2, _ = lease.read_owner()
        assert exp2 > exp1
        lease.assert_valid()

        # Simulate fencing token stolen by a competing writer
        with open(lease.lock_path, "w", encoding="utf-8") as lf:
            lf.write(f"other-host|999|{time.time() + 60.0:.3f}|STOLENTOK")
        with pytest.raises(RuntimeError, match="FAIL_CLOSED: Lock fencing token lost"):
            lease.assert_valid()


def test_set1211_cash_event_date_reconciliation(tmp_path):
    import pandas as pd
    from trading_system.app.bots.bond_cash_bot import BondCashPaperRunner

    s_f = str(tmp_path / "b_state.json")
    t_f = str(tmp_path / "b_trades.csv")
    e_f = str(tmp_path / "b_eq.csv")

    b1 = BondCashPaperRunner(state_file=s_f, trades_file=t_f, equity_log_file=e_f)
    b_quotes = {"LIQUIDBEES.NS": 1000.0, "LTGILTBEES.NS": 30.0}
    b1.run_daily_cycle(quotes=b_quotes, market_data={}, as_of=datetime(2026, 12, 14, 10, 30, tzinfo=timezone.utc))
    b1.run_daily_cycle(quotes=b_quotes, market_data={}, as_of=datetime(2026, 12, 15, 10, 30, tzinfo=timezone.utc))

    # Tamper CSV cash-event date while keeping amount/type/symbol identical -> fails closed
    df = pd.read_csv(t_f, dtype={"fill_id": str})
    df.loc[df["fill_id"] == "CARRY-2026-12-15", "timestamp"] = "2026-12-10 00:00:00"
    df.to_csv(t_f, index=False)
    with pytest.raises(RuntimeError, match="Cash event mismatch"):
        BondCashPaperRunner(state_file=s_f, trades_file=t_f, equity_log_file=e_f)


def test_set1212_atomic_write_guard_blocks_stolen_lease_and_ambiguous_legacy(tmp_path):
    import time
    from trading_system.app.bots.recovery_integrity import _file_lock, _reconcile_cash_events_1to1

    target = str(tmp_path / "fenced.csv")
    with _file_lock(target, timeout_s=1.0, stale_after_s=0.2) as lease:
        assert lease.renew() is True
        # Steal fencing token in lease DB before atomic_write_guard()
        conn = lease._connect_lease_db()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute("UPDATE lock_leases SET fence_token = 'COMPETITOR' WHERE resource = ?", (target,))
            conn.execute("COMMIT;")
        finally:
            conn.close()

        with pytest.raises(RuntimeError, match="Lock fencing token missing or lost in lease DB"):
            with lease.atomic_write_guard():
                pass

    # Ambiguous legacy cash-event match without fill_id must fail closed
    events = [
        {"event_id": "E1", "event_type": "DIVIDEND_CARRY", "symbol": "LIQUIDBEES.NS", "amount": 4.5, "event_date": "2026-12-15"},
        {"event_id": "E2", "event_type": "DIVIDEND_CARRY", "symbol": "LIQUIDBEES.NS", "amount": 4.5, "event_date": "2026-12-15"},
    ]
    csv_rows = [
        {"side": "DIVIDEND_CARRY", "symbol": "LIQUIDBEES.NS", "net_cash_impact": -4.5, "timestamp": "2026-12-15 10:00:00"},
        {"side": "DIVIDEND_CARRY", "symbol": "LIQUIDBEES.NS", "net_cash_impact": -4.5, "timestamp": "2026-12-15 10:00:00"},
    ]
    with pytest.raises(RuntimeError, match="Ambiguous legacy cash-event match"):
        _reconcile_cash_events_1to1(events, csv_rows)


def test_set1_missing_lease_row_fails_closed(tmp_path):
    from trading_system.app.bots.recovery_integrity import _file_lock

    target = str(tmp_path / "missing_row.csv")
    with _file_lock(target, timeout_s=1.0, stale_after_s=0.2) as lease:
        conn = lease._connect_lease_db()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute("DELETE FROM lock_leases WHERE resource = ?", (target,))
            conn.execute("COMMIT;")
        finally:
            conn.close()

        with pytest.raises(RuntimeError, match="Lock fencing token missing or lost in lease DB"):
            lease.assert_valid()


def test_set1_distinct_timestamp_legacy_carry_reconciles_1to1():
    from trading_system.app.bots.recovery_integrity import _reconcile_cash_events_1to1

    # Mirrors real origin/state Nov 17 Bond/Cash carry events (session 2026-11-16 & 2026-11-17)
    events = [
        {
            "event_id": "BOND-CASH-2026-11-17-DIVIDEND_CARRY-0",
            "event_type": "DIVIDEND_CARRY",
            "symbol": "LIQUIDBEES.NS",
            "amount": 4.5,
            "event_date": "2026-11-17",
            "created_at": "2026-11-17 00:31:37",
        },
        {
            "event_id": "BOND-CASH-2026-11-17-DIVIDEND_CARRY-1",
            "event_type": "DIVIDEND_CARRY",
            "symbol": "LIQUIDBEES.NS",
            "amount": 4.5,
            "event_date": "2026-11-17",
            "created_at": "2026-11-17 19:12:16",
        },
    ]
    csv_rows = [
        {"side": "DIVIDEND_CARRY", "symbol": "LIQUIDBEES.NS", "net_cash_impact": -4.5, "timestamp": "2026-11-17 00:31:37"},
        {"side": "DIVIDEND_CARRY", "symbol": "LIQUIDBEES.NS", "net_cash_impact": -4.5, "timestamp": "2026-11-17 19:12:16"},
    ]
    _reconcile_cash_events_1to1(events, csv_rows)

    # Identical timestamps remain strictly ambiguous and must fail closed
    dup_csv = [
        {"side": "DIVIDEND_CARRY", "symbol": "LIQUIDBEES.NS", "net_cash_impact": -4.5, "timestamp": "2026-11-17 00:31:37"},
        {"side": "DIVIDEND_CARRY", "symbol": "LIQUIDBEES.NS", "net_cash_impact": -4.5, "timestamp": "2026-11-17 00:31:37"},
    ]
    with pytest.raises(RuntimeError, match="Ambiguous legacy cash-event match"):
        _reconcile_cash_events_1to1(events, dup_csv)











