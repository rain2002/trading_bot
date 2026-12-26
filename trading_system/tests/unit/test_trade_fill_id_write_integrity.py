"""Regression tests for writer-side India trade fill_id integrity."""

from datetime import datetime, timezone
import csv

import pytest

from trading_system.app.bots.bond_cash_bot import BondCashPaperRunner
from trading_system.app.bots.etf_gold_bot import ETFGoldsPaperRunner
from trading_system.app.bots.recovery_integrity import append_trade_idempotent, validate_trade_fill_id


@pytest.mark.parametrize("bad_id", [None, "", "   ", "\t\n", "nan", "NaN", "None", "none", "null"])
def test_validate_and_append_rejects_unusable_fill_id_for_trades(tmp_path, bad_id):
    trades_csv = str(tmp_path / "trades.csv")
    with pytest.raises(ValueError, match="FAIL_CLOSED"):
        validate_trade_fill_id(bad_id)

    for side in ("BUY", "SELL"):
        with pytest.raises(ValueError, match="FAIL_CLOSED"):
            append_trade_idempotent(
                trades_file=trades_csv,
                bot_name="ETF_AND_GOLD",
                symbol="GOLDBEES.NS",
                side=side,
                shares=10,
                price=100.0,
                total_cost=1001.0,
                fees=1.0,
                tax=0.0,
                fill_id=bad_id,
            )
    assert not (tmp_path / "trades.csv").exists()


def test_append_trims_valid_fill_id_and_deduplicates_whitespace_variants(tmp_path):
    trades_csv = tmp_path / "trades.csv"
    assert append_trade_idempotent(
        trades_file=str(trades_csv),
        bot_name="ETF_AND_GOLD",
        symbol="GOLDBEES.NS",
        side="BUY",
        shares=5,
        price=100.0,
        total_cost=500.5,
        fees=0.5,
        fill_id="  FILL-123  ",
    ) is True
    assert append_trade_idempotent(
        trades_file=str(trades_csv),
        bot_name="ETF_AND_GOLD",
        symbol="GOLDBEES.NS",
        side="BUY",
        shares=5,
        price=100.0,
        total_cost=500.5,
        fees=0.5,
        fill_id="FILL-123",
    ) is False

    with trades_csv.open("r", encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 1
    assert rows[0]["fill_id"] == "FILL-123"


def test_historical_empty_fill_id_row_preserved_when_appending_new_trade(tmp_path):
    trades_csv = tmp_path / "legacy_trades.csv"
    trades_csv.write_text(
        "timestamp,bot,symbol,side,shares,price,trade_value,fees_paid,tax_paid,net_cash_impact,fill_id\n"
        "2026-11-15 05:46:43,ETF_AND_GOLD,GOLDBEES.NS,BUY,178,111.91,19919.98,13.65,0.0,19933.63,\n",
        encoding="utf-8",
    )
    wrote = append_trade_idempotent(
        trades_file=str(trades_csv),
        bot_name="ETF_AND_GOLD",
        symbol="NIFTYBEES.NS",
        side="BUY",
        shares=1,
        price=250.0,
        total_cost=250.25,
        fees=0.25,
        fill_id="ETF-NEW-1",
    )
    assert wrote is True
    with trades_csv.open("r", encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert len(rows) == 2
    assert rows[0]["fill_id"] == ""
    assert rows[1]["fill_id"] == "ETF-NEW-1"


def test_cash_event_legitimate_id_accepted_and_placeholder_rejected(tmp_path):
    trades_csv = tmp_path / "bond_trades.csv"
    assert append_trade_idempotent(
        trades_file=str(trades_csv),
        bot_name="BOND_AND_CASH",
        symbol="LIQUIDBEES.NS",
        side="DIVIDEND_CARRY",
        shares=0,
        price=1000.0,
        total_cost=-4.52,
        fees=0.0,
        fill_id="CARRY-2026-12-26",
    ) is True
    assert append_trade_idempotent(
        trades_file=str(trades_csv),
        bot_name="BOND_AND_CASH",
        symbol="LIQUIDBEES.NS",
        side="DIVIDEND_CARRY",
        shares=0,
        price=1000.0,
        total_cost=-4.52,
        fees=0.0,
        fill_id="CARRY-2026-12-26",
    ) is False

    for bad_id in ("   ", "nan", "None"):
        with pytest.raises(ValueError, match="FAIL_CLOSED"):
            append_trade_idempotent(
                trades_file=str(trades_csv),
                bot_name="BOND_AND_CASH",
                symbol="LIQUIDBEES.NS",
                side="DIVIDEND_CARRY",
                shares=0,
                price=1000.0,
                total_cost=-4.52,
                fees=0.0,
                fill_id=bad_id,
            )


def _make_etf_bot(tmp_path):
    return ETFGoldsPaperRunner(
        state_file=str(tmp_path / "etf_state.json"),
        trades_file=str(tmp_path / "etf_trades.csv"),
        equity_log_file=str(tmp_path / "etf_equity.csv"),
        order_journal_file=str(tmp_path / "etf_orders.db"),
    )


def _make_bond_bot(tmp_path):
    return BondCashPaperRunner(
        state_file=str(tmp_path / "bond_state.json"),
        trades_file=str(tmp_path / "bond_trades.csv"),
        equity_log_file=str(tmp_path / "bond_equity.csv"),
        order_journal_file=str(tmp_path / "bond_orders.db"),
    )


@pytest.mark.parametrize("bad_id", [None, "", "   ", "nan", "None"])
@pytest.mark.parametrize("bot_kind", ["etf", "bond"])
def test_bots_reject_unusable_fill_id_before_mutating_state(tmp_path, bot_kind, bad_id):
    bot = _make_etf_bot(tmp_path) if bot_kind == "etf" else _make_bond_bot(tmp_path)
    cash_before = bot.state["cash"]
    positions_before = dict(bot.state["positions"])
    now_dt = datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc)
    sym = "GOLDBEES.NS" if bot_kind == "etf" else "LIQUIDBEES.NS"

    bad_receipt = {
        "order_id": "ORD-BAD-1",
        "fills": [{"fill_id": bad_id, "fill_qty": 1.0, "fill_price": 100.0, "fill_fees": 0.1}],
    }
    with pytest.raises(ValueError, match="FAIL_CLOSED"):
        bot._apply_order_fill(sym, "BUY", bad_receipt, now_dt)

    # Also fail closed on explicit corrupted last_fill_id instead of masking with #cum
    bad_cum_receipt = {
        "order_id": "ORD-BAD-2",
        "last_fill_id": bad_id,
        "cumulative_filled_quantity": 1.0,
        "fill_price": 100.0,
        "total_fees": 0.1,
    }
    if bad_id is not None:
        with pytest.raises(ValueError, match="FAIL_CLOSED"):
            bot._apply_order_fill(sym, "BUY", bad_cum_receipt, now_dt)

    assert bot.state["cash"] == cash_before
    assert bot.state["positions"] == positions_before
    assert not bot.state.get("applied_fill_ids")


@pytest.mark.parametrize("bot_kind", ["etf", "bond"])
def test_bots_partial_fills_and_restart_recovery_preserve_valid_ids(tmp_path, bot_kind):
    bot = _make_etf_bot(tmp_path) if bot_kind == "etf" else _make_bond_bot(tmp_path)
    sym = "GOLDBEES.NS" if bot_kind == "etf" else "LIQUIDBEES.NS"
    now_dt = datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc)
    px = 100.0 if bot_kind == "etf" else 1000.0

    partial_receipt = {
        "order_id": "ORD-PART-1",
        "fills": [
            {"fill_id": "ORD-PART-1#f1", "fill_qty": 2.0, "fill_price": px, "fill_fees": 0.2},
            {"fill_id": "ORD-PART-1#f2", "fill_qty": 3.0, "fill_price": px, "fill_fees": 0.3},
        ],
    }
    applied_first = bot._apply_order_fill(sym, "BUY", partial_receipt, now_dt)
    assert applied_first == 5
    # Re-applying the same partial fills (simulated restart) must be a no-op
    applied_second = bot._apply_order_fill(sym, "BUY", partial_receipt, now_dt)
    assert applied_second == 0

    with open(bot.trades_file, "r", encoding="utf-8", newline="") as fh:
        rows = list(csv.DictReader(fh))
    assert [r["fill_id"] for r in rows] == ["ORD-PART-1#f1", "ORD-PART-1#f2"]
    assert bot.state["applied_fill_ids"] == ["ORD-PART-1#f1", "ORD-PART-1#f2"]
    assert bot.state["positions"][sym]["shares"] == 5

    # Cumulative fallback uses validated order_id#cum when receipt has no fill_id fields
    cum_receipt = {
        "order_id": "ORD-CUM-1",
        "cumulative_filled_quantity": 1.0,
        "fill_price": px,
        "total_fees": 0.1,
    }
    assert bot._apply_order_fill(sym, "BUY", cum_receipt, now_dt) == 1
    assert bot._apply_order_fill(sym, "BUY", cum_receipt, now_dt) == 0
    assert "ORD-CUM-1#cum" in bot.state["applied_fill_ids"]


@pytest.mark.parametrize("bad_second_id", [None, "", "   ", "nan", "None"])
@pytest.mark.parametrize("bot_kind", ["etf", "bond"])
def test_multi_fill_receipt_validates_all_ids_atomically_before_mutation(tmp_path, bot_kind, bad_second_id):
    bot = _make_etf_bot(tmp_path) if bot_kind == "etf" else _make_bond_bot(tmp_path)
    sym = "GOLDBEES.NS" if bot_kind == "etf" else "LIQUIDBEES.NS"
    px = 100.0 if bot_kind == "etf" else 1000.0
    now_dt = datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc)
    cash_before = bot.state["cash"]
    positions_before = dict(bot.state["positions"])

    mixed_receipt = {
        "order_id": "ORD-MIX-1",
        "fills": [
            {"fill_id": "ORD-MIX-1#valid-first", "fill_qty": 2.0, "fill_price": px, "fill_fees": 0.2},
            {"fill_id": bad_second_id, "fill_qty": 3.0, "fill_price": px, "fill_fees": 0.3},
        ],
    }
    with pytest.raises(ValueError, match="FAIL_CLOSED"):
        bot._apply_order_fill(sym, "BUY", mixed_receipt, now_dt)

    # First valid fill must NOT have mutated state or written a CSV row
    assert bot.state["cash"] == cash_before
    assert bot.state["positions"] == positions_before
    assert not bot.state.get("applied_fill_ids")
    assert not (tmp_path / f"{bot_kind}_trades.csv").exists()


@pytest.mark.parametrize("bot_kind", ["etf", "bond"])
def test_real_restart_recovery_does_not_reapply_persisted_partial_fills(tmp_path, bot_kind):
    bot = _make_etf_bot(tmp_path) if bot_kind == "etf" else _make_bond_bot(tmp_path)
    sym = "GOLDBEES.NS" if bot_kind == "etf" else "LIQUIDBEES.NS"
    px = 100.0 if bot_kind == "etf" else 1000.0
    prefix = "ETF" if bot_kind == "etf" else "BOND"
    now_dt = datetime(2026, 12, 26, 10, 0, tzinfo=timezone.utc)

    # Explicitly configure adapter for partial fills before submitting the order
    bot.order_journal.max_fill_ratio = 0.4
    receipt1 = bot.order_journal.submit_order(
        {
            "client_order_id": f"{prefix}-RESTART-1",
            "symbol": sym,
            "quantity": 5,
            "price_hint": px,
            "fee_bps": 10.0,
            "flat_fee": 0.0,
        }
    )
    assert receipt1["status"] == "PARTIAL_FILL"
    assert receipt1["cumulative_filled_quantity"] == 2.0
    assert receipt1["remaining_quantity"] == 3.0
    fills_after_first = bot.order_journal.get_all_fills()
    assert len(fills_after_first) == 1

    applied1 = bot._apply_order_fill(sym, "BUY", receipt1, now_dt, is_incremental=False)
    assert applied1 == 2

    # Advance the actual open order to produce a second distinct SQLite fill
    receipt2 = bot.order_journal.fill_remaining(
        receipt1["order_id"],
        fill_qty=3,
        price_hint=px,
        fee_bps=10.0,
    )
    assert receipt2["status"] == "FILLED"
    assert receipt2["cumulative_filled_quantity"] == 5.0
    assert receipt2["remaining_quantity"] == 0.0
    fills_after_second = bot.order_journal.get_all_fills()
    assert len(fills_after_second) == 2
    assert len({f["fill_id"] for f in fills_after_second}) == 2

    applied2 = bot._apply_order_fill(sym, "BUY", receipt2, now_dt, is_incremental=True)
    assert applied2 == 3
    assert applied1 + applied2 == 5
    bot._save_state()

    cash_saved = bot.state["cash"]
    positions_saved = dict(bot.state["positions"])
    applied_ids_saved = list(bot.state["applied_fill_ids"])
    assert len(applied_ids_saved) == 2
    assert len(set(applied_ids_saved)) == 2
    assert set(applied_ids_saved) == {f["fill_id"] for f in fills_after_second}
    with open(bot.trades_file, "r", encoding="utf-8", newline="") as fh:
        rows_saved = list(csv.DictReader(fh))
    assert len(rows_saved) == 2
    assert {r["fill_id"] for r in rows_saved} == set(applied_ids_saved)
    assert all(r["fill_id"].strip() for r in rows_saved)

    # Fresh runner instance over the exact same persisted files triggers normal constructor startup recovery
    restarted = _make_etf_bot(tmp_path) if bot_kind == "etf" else _make_bond_bot(tmp_path)

    assert restarted.state["cash"] == cash_saved
    assert restarted.state["positions"] == positions_saved
    assert restarted.state["applied_fill_ids"] == applied_ids_saved
    assert len(restarted.order_journal.get_all_fills()) == 2
    with open(restarted.trades_file, "r", encoding="utf-8", newline="") as fh:
        rows_after = list(csv.DictReader(fh))
    assert rows_after == rows_saved
