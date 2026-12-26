import numpy as np
import pandas as pd

from trading_system.scripts.run_us_qc_long6_alpaca import (
    compute_qc_long6_rankings,
    compute_rebalance_orders,
    evaluate_spy_regime,
    select_with_buffer,
)


def test_evaluate_spy_regime_risk_off_and_recovery():
    # 210 days uptrend -> Risk-ON (False)
    up = pd.Series(np.linspace(100.0, 150.0, 220))
    assert evaluate_spy_regime(up) is False

    # Sharp 10-day drop below 200-SMA -> Risk-OFF (True)
    down = pd.Series(list(np.linspace(100.0, 150.0, 210)) + [115.0, 114.0, 113.0, 112.0])
    assert evaluate_spy_regime(down) is True


def test_compute_qc_long6_rankings_and_buffer():
    rng = np.random.default_rng(42)
    dates = pd.bdate_range("2025-01-01", periods=260)
    close_data = {}
    vol_data = {}
    quality_meta = {}
    for i in range(25):
        sym = f"STK{i:02d}"
        drift = 0.0002 + i * 0.00015
        rets = rng.normal(drift, 0.012, size=len(dates))
        close_data[sym] = 50.0 * np.cumprod(1.0 + rets)
        vol_data[sym] = np.full(len(dates), 1_000_000.0)
        quality_meta[sym] = {"roe": 0.18, "gm": 0.45, "de": 0.5, "mcap": 20_000_000_000.0}

    close_df = pd.DataFrame(close_data, index=dates)
    vol_df = pd.DataFrame(vol_data, index=dates)

    mom_ranked, lowvol_ranked, _ = compute_qc_long6_rankings(close_df, vol_df, quality_meta=quality_meta)
    assert len(mom_ranked) == 20
    assert len(lowvol_ranked) == 20

    # STK00 held and inside top-20 buffer should be retained when selecting top 10
    held = [mom_ranked[15]]
    selected = select_with_buffer(mom_ranked, held, top_n=10, buffer_n=20)
    assert len(selected) == 10
    assert mom_ranked[15] in selected


def test_compute_rebalance_orders_sells_first_then_cash_capped_buys():
    selected = [f"S{i}" for i in range(10)]
    prices = {f"S{i}": 100.0 for i in range(10)}
    prices["OLD"] = 100.0

    # When an exited stock is held, only sells are returned first
    sells, buys = compute_rebalance_orders(
        selected=selected,
        positions={"OLD": 50.0},
        prices=prices,
        equity=100_000.0,
        settled_cash=95_000.0,
    )
    assert len(sells) == 1 and sells[0]["symbol"] == "OLD" and sells[0]["quantity"] == 50
    assert buys == []

    # Once exited stocks are gone, buys stay within 94% gross / 5.5% cash buffer
    sells2, buys2 = compute_rebalance_orders(
        selected=selected,
        positions={},
        prices=prices,
        equity=100_000.0,
        settled_cash=100_000.0,
    )
    assert sells2 == []
    assert len(buys2) == 10
    total_spend = sum(o["quantity"] * o["price_hint"] for o in buys2)
    assert total_spend <= 94_500.0


# ---------------------------------------------------------------------------
# P0 Order Lifecycle, Reconciliation & Recovery Regression Tests (Mocked)
# ---------------------------------------------------------------------------

def _make_mock_panels(n_tickers: int = 15, n_days: int = 260, end_date: str = "2026-12-24"):
    rng = np.random.default_rng(7)
    dates = pd.bdate_range(end=end_date, periods=n_days, tz="UTC")
    closes = {"SPY": pd.Series(np.linspace(400.0, 500.0, n_days), index=dates)}
    vols = {"SPY": pd.Series(np.full(n_days, 50_000_000.0), index=dates)}
    tickers = []
    for i in range(n_tickers):
        sym = f"STK{i:02d}"
        tickers.append(sym)
        closes[sym] = pd.Series(100.0 * np.cumprod(1.0 + rng.normal(0.0005, 0.01, size=n_days)), index=dates)
        vols[sym] = pd.Series(np.full(n_days, 1_000_000.0), index=dates)
    return tickers, pd.DataFrame(closes, index=dates), pd.DataFrame(vols, index=dates)


class _MockBroker:
    _is_mock_test = True

    def __init__(self, equity=100_000.0, cash=100_000.0, positions=None, open_orders=None, recent_orders=None):
        self.base_url = "https://paper-api.alpaca.markets"
        self.equity = equity
        self.cash = cash
        self.positions = dict(positions or {})
        self.open_orders = list(open_orders or [])
        self.recent_orders = list(recent_orders or [])
        self.fail_status_lookup = False

    def is_connected(self):
        return True

    def get_account_details(self):
        return {"equity": self.equity, "cash": self.cash, "buying_power": self.cash}

    def get_positions(self):
        return dict(self.positions)

    def get_open_orders(self):
        if self.fail_status_lookup:
            raise RuntimeError("Alpaca open orders 503")
        return list(self.open_orders)

    def get_recent_orders(self, limit=500):
        if self.fail_status_lookup:
            raise RuntimeError("Alpaca recent orders 503")
        return list(self.recent_orders)

    def get_all_orders_complete(self, page_size=500, max_pages=20):
        if self.fail_status_lookup:
            raise RuntimeError("Alpaca recent orders 503")
        return {"orders": list(self.recent_orders), "complete": True, "authenticated": True}

    def get_order_by_client_order_id(self, client_order_id):
        if self.fail_status_lookup:
            raise RuntimeError("Alpaca order lookup 503")
        for o in self.open_orders + self.recent_orders:
            if o.get("client_order_id") == client_order_id:
                return dict(o)
        return None


class _MockExecutor:
    def __init__(self, broker: _MockBroker, mode: str = "SUBMITTED"):
        self.base_url = "https://paper-api.alpaca.markets"
        self.broker = broker
        self.mode = mode
        self.submitted = []

    def submit_order(self, order):
        self.submitted.append(dict(order))
        if self.mode == "REJECTED":
            return {"status": "REJECTED", "error": "insufficient buying power"}
        if self.mode == "DUPLICATE_CLIENT_ORDER_ID":
            return {"status": "DUPLICATE_CLIENT_ORDER_ID", "error": "client_order_id must be unique"}
        oid = f"ord-{len(self.submitted)}"
        self.broker.open_orders.append({
            "id": oid,
            "client_order_id": order["client_order_id"],
            "symbol": order["symbol"],
            "side": order["side"].upper(),
            "qty": order["quantity"],
            "filled_qty": 0,
            "filled_avg_price": 0.0,
            "status": "NEW",
            "submitted_at": "2026-12-25T16:00:00Z",
        })
        return {"status": "SUBMITTED", "order_id": oid, "filled_quantity": 0, "fill_price": 0.0}


def _patch_paths(monkeypatch, tmp_path):
    import trading_system.scripts.run_us_qc_long6_alpaca as mod
    monkeypatch.setattr(mod, "DATA_DIR", str(tmp_path))
    monkeypatch.setattr(mod, "STATE_FILE", str(tmp_path / "state.json"))
    monkeypatch.setattr(mod, "TRADES_CSV", str(tmp_path / "trades.csv"))
    monkeypatch.setattr(mod, "EQUITY_LOG_CSV", str(tmp_path / "equity.csv"))
    return mod


def test_submission_remains_open_keeps_rebal_pending_and_prevents_duplicates(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    import pytest

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    broker = _MockBroker()
    executor = _MockExecutor(broker)
    t0 = datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc)

    # Cycle 1: orders submitted (HTTP 200/201) -> rebal_pending MUST remain True
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    st1 = mod._load_state()
    assert st1["rebal_pending"] is True
    assert len(executor.submitted) == 10
    cids_1 = {o["client_order_id"] for o in executor.submitted}
    # Deterministic client_order_id: contains rebalance_id, NOT HHMMSS
    assert all("2026-12-MOM" in cid and "160000" not in cid for cid in cids_1)

    # Cycle 2 (same rebalance, orders still open): ZERO duplicate buys submitted
    t1 = datetime(2026, 12, 25, 17, 30, 0, tzinfo=timezone.utc)
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t1,
    )
    assert len(executor.submitted) == 10
    assert mod._load_state()["rebal_pending"] is True


def test_partial_fill_fill_between_runs_cancel_expire_and_completion(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    broker = _MockBroker()
    executor = _MockExecutor(broker)
    t0 = datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc)

    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    # Partially fill first order and fully fill all others between runs
    first_ord = broker.open_orders[0]
    half_qty = max(1, first_ord["qty"] // 2)
    first_ord["status"] = "PARTIALLY_FILLED"
    first_ord["filled_qty"] = half_qty
    first_ord["filled_avg_price"] = 101.25
    broker.positions[first_ord["symbol"]] = half_qty
    new_open = [first_ord]
    for o in broker.open_orders[1:]:
        o["status"] = "FILLED"
        o["filled_qty"] = o["qty"]
        o["filled_avg_price"] = 100.0
        broker.recent_orders.append(o)
        broker.positions[o["symbol"]] = o["qty"]
    broker.open_orders = new_open
    broker.cash = 10_000.0

    # Cycle 2: partial order reconciled; no duplicate submitted; rebal_pending stays True
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    st2 = mod._load_state()
    assert st2["rebal_pending"] is True
    assert st2["order_intents"][first_ord["client_order_id"]]["status"] == "PARTIALLY_FILLED"
    assert st2["order_intents"][first_ord["client_order_id"]]["filled_qty"] == half_qty
    assert st2["order_intents"][first_ord["client_order_id"]]["avg_fill_price"] == 101.25
    assert len(executor.submitted) == 10

    # Now mark remaining order FILLED with full position target -> rebal_pending clears
    first_ord["status"] = "FILLED"
    first_ord["filled_qty"] = first_ord["qty"]
    broker.positions[first_ord["symbol"]] = first_ord["qty"]
    broker.recent_orders.append(first_ord)
    broker.open_orders = []
    broker.cash = 6_000.0

    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    st3 = mod._load_state()
    assert st3["order_intents"][first_ord["client_order_id"]]["status"] == "FILLED"
    assert st3["rebal_pending"] is False


def test_open_sell_prevents_duplicate_sell_and_blocks_buys(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    broker = _MockBroker(
        positions={"OLD_EXIT": 100.0},
        open_orders=[{
            "id": "sell-open-1",
            "client_order_id": "qc6-2026-12-MOM-OLD_EXIT-sell-a1",
            "symbol": "OLD_EXIT",
            "side": "SELL",
            "qty": 100,
            "filled_qty": 0,
            "filled_avg_price": 0.0,
            "status": "NEW",
            "submitted_at": "2026-12-25T15:00:00Z",
        }],
    )
    closes["OLD_EXIT"] = pd.Series(50.0, index=closes.index)
    vols["OLD_EXIT"] = pd.Series(1_000_000.0, index=vols.index)
    executor = _MockExecutor(broker)
    t0 = datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc)

    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    assert executor.submitted == []
    assert mod._load_state()["rebal_pending"] is True


def test_canceled_expired_rejected_status_lookup_failure_and_duplicate_cid(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    import pytest

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    broker = _MockBroker()
    t0 = datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc)

    # 1. Rejection fails closed & keeps rebal_pending True
    rej_exec = _MockExecutor(broker, mode="REJECTED")
    with pytest.raises(RuntimeError, match="failed to submit"):
        mod.run_cycle(
            skip_fundamentals=True, broker=broker, executor=rej_exec,
            closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
        )
    st_rej = mod._load_state()
    assert st_rej["rebal_pending"] is True
    assert any(r["status"] == "REJECTED" for r in st_rej["order_intents"].values())

    # 2. Broker status lookup failure fails closed
    broker.fail_status_lookup = True
    with pytest.raises(RuntimeError, match="503"):
        mod.run_cycle(
            skip_fundamentals=True, broker=broker, executor=_MockExecutor(broker),
            closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
        )
    broker.fail_status_lookup = False

    # 3. Canceled / expired orders allow legitimate retry with incremented attempt (a2)
    first_cid = next(iter(st_rej["order_intents"].keys()))
    sym = st_rej["order_intents"][first_cid]["symbol"]
    st_rej["order_intents"][first_cid]["status"] = "CANCELED"
    mod._save_state(st_rej)
    ok_exec = _MockExecutor(broker)
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=ok_exec,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    retried = [o for o in ok_exec.submitted if o["symbol"] == sym]
    assert retried and retried[0]["client_order_id"].endswith("-a2")

    # 4. Non-paper endpoint rejected (both adapter and run_cycle)
    from trading_system.app.execution.alpaca_live import AlpacaExecutionAdapter
    with pytest.raises(RuntimeError, match="PAPER_ONLY"):
        AlpacaExecutionAdapter("k", "s", base_url="https://api.alpaca.markets", paper_only=True)
    # Non-paper endpoint rejected by run_cycle
    bad_broker = _MockBroker()
    bad_broker.base_url = "https://api.alpaca.markets"
    with pytest.raises(RuntimeError, match="PAPER_ONLY"):
        mod.run_cycle(
            skip_fundamentals=True, broker=bad_broker, executor=_MockExecutor(bad_broker),
            closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
        )


def test_duplicate_client_order_id_reconciles_existing_broker_order(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    t0 = datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc)
    rebal_id = "2026-12-MOM"

    # Pre-seed broker with recent ACCEPTED orders for all universe tickers (not in open_orders),
    # simulating an earlier POST whose response was lost locally before state persisted.
    dup_broker = _MockBroker(
        recent_orders=[
            {
                "id": f"existing-ord-{t}",
                "client_order_id": f"qc6-{rebal_id}-{t}-buy-a1",
                "symbol": t,
                "side": "BUY",
                "qty": 50,
                "filled_qty": 0,
                "filled_avg_price": 0.0,
                "status": "ACCEPTED",
                "submitted_at": "2026-12-25T16:00:00Z",
            }
            for t in tickers
        ]
    )
    dup_exec = _MockExecutor(dup_broker, mode="DUPLICATE_CLIENT_ORDER_ID")
    mod.run_cycle(
        skip_fundamentals=True, broker=dup_broker, executor=dup_exec,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    st = mod._load_state()
    assert dup_exec.submitted
    assert st["rebal_pending"] is True
    for submitted in dup_exec.submitted:
        cid = submitted["client_order_id"]
        assert st["order_intents"][cid]["order_id"] == f"existing-ord-{submitted['symbol']}"
        assert st["order_intents"][cid]["status"] == "ACCEPTED"


def test_cancel_pending_buy_orders_fails_closed_on_error(monkeypatch):
    import pytest
    from trading_system.app.broker.alpaca import AlpacaBrokerAdapter
    from trading_system.app.common.interfaces import OrderExecutionError

    broker = AlpacaBrokerAdapter(api_key="real-key", api_secret="real-secret")
    monkeypatch.setattr(broker, "get_open_orders", lambda: [{"id": "ord-buy-1", "side": "BUY"}])

    class _FailResp:
        status_code = 500
        text = "internal error"

    monkeypatch.setattr("trading_system.app.broker.alpaca.requests.delete", lambda *a, **kw: _FailResp())
    with pytest.raises(OrderExecutionError, match="Failed to cancel pending buy order"):
        broker.cancel_pending_buy_orders()


def test_filled_order_with_stale_position_snapshot_keeps_rebal_pending(tmp_path, monkeypatch):
    """
    A terminal FILLED order whose broker position snapshot has not yet updated
    MUST NOT falsely clear rebal_pending AND MUST NOT submit any duplicate (-a2) order.
    """
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    broker = _MockBroker()
    executor = _MockExecutor(broker)
    t0 = datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc)

    # Cycle 1: submit initial buys
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    assert len(executor.submitted) == 10
    first_ord = dict(broker.open_orders[0])

    # Move all orders to FILLED in broker recent_orders, but leave broker.positions EMPTY (stale snapshot)
    broker.recent_orders = [
        {**o, "status": "FILLED", "filled_qty": o["qty"], "filled_avg_price": 100.0}
        for o in broker.open_orders
    ]
    broker.open_orders = []
    broker.positions = {}

    executor.submitted.clear()
    t1 = datetime(2026, 12, 25, 16, 5, 0, tzinfo=timezone.utc)
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t1,
    )
    st = mod._load_state()
    assert st["order_intents"][first_ord["client_order_id"]]["status"] == "FILLED"
    # Critical invariants: ZERO duplicate orders AND rebalance must NOT be falsely marked complete
    assert executor.submitted == []
    assert st["rebal_pending"] is True


def test_delayed_position_update_and_catchup_no_double_count(tmp_path, monkeypatch):
    """
    Across repeated cycles with delayed position updates, zero duplicate orders
    are submitted. When positions catch up, fills are NOT counted twice and
    rebal_pending clears only after target positions are verified.
    """
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    broker = _MockBroker()
    executor = _MockExecutor(broker)
    t0 = datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc)

    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    filled_orders = [
        {**o, "status": "FILLED", "filled_qty": o["qty"], "filled_avg_price": float(closes[o["symbol"]].dropna().iloc[-1])}
        for o in broker.open_orders
    ]
    broker.recent_orders = filled_orders
    broker.open_orders = []
    broker.positions = {}

    # Repeated stale cycles (Cycles 2 & 3): zero duplicates, stays pending
    for minutes in (5, 10):
        executor.submitted.clear()
        mod.run_cycle(
            skip_fundamentals=True, broker=broker, executor=executor,
            closes_override=closes, vols_override=vols, universe_override=tickers,
            now_utc_override=datetime(2026, 12, 25, 16, minutes, 0, tzinfo=timezone.utc),
        )
        assert executor.submitted == []
        assert mod._load_state()["rebal_pending"] is True

    # Positions catch up to exact filled quantities and settled cash reflects buys
    caught_up_pos = {o["symbol"]: float(o["qty"]) for o in filled_orders}
    invested = sum(o["qty"] * float(closes[o["symbol"]].dropna().iloc[-1]) for o in filled_orders)
    broker.positions = caught_up_pos
    broker.cash = max(0.0, 100_000.0 - invested)

    st_before = mod._load_state()
    eff_pos, disc = mod.reconcile_positions_with_fills(st_before, st_before["active_rebalance_id"], broker.positions)
    assert disc == {}
    # Verify fills are NOT doubled
    for o in filled_orders:
        assert eff_pos[o["symbol"]] == float(o["qty"])

    executor.submitted.clear()
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2026, 12, 25, 16, 15, 0, tzinfo=timezone.utc),
    )
    assert executor.submitted == []
    assert mod._load_state()["rebal_pending"] is False


def test_partial_fill_stale_positions_only_considers_unfilled_remainder(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    broker = _MockBroker()
    executor = _MockExecutor(broker)
    t0 = datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc)

    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    target_ord = dict(broker.open_orders[0])
    sym = target_ord["symbol"]
    intended_qty = int(target_ord["qty"])
    partial_qty = max(1, intended_qty // 3)
    other_orders = [dict(o) for o in broker.open_orders[1:]]

    # Other 9 orders fill & settle; target_ord is PARTIALLY_FILLED while its position is still 0 (stale)
    broker.positions = {o["symbol"]: float(o["qty"]) for o in other_orders}
    invested_other = sum(o["qty"] * float(closes[o["symbol"]].dropna().iloc[-1]) for o in other_orders)
    broker.cash = max(0.0, 100_000.0 - invested_other)
    broker.recent_orders = [
        {**o, "status": "FILLED", "filled_qty": o["qty"], "filled_avg_price": float(closes[o["symbol"]].dropna().iloc[-1])}
        for o in other_orders
    ]
    broker.open_orders = [
        {**target_ord, "status": "PARTIALLY_FILLED", "filled_qty": partial_qty, "filled_avg_price": float(closes[sym].dropna().iloc[-1])}
    ]

    # Cycle 2: PARTIALLY_FILLED + stale positions -> zero new orders, pending True
    executor.submitted.clear()
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2026, 12, 25, 16, 5, 0, tzinfo=timezone.utc),
    )
    assert executor.submitted == []
    assert mod._load_state()["rebal_pending"] is True

    # Cycle 3: Order CANCELED with partial_qty filled, positions STILL stale (missing sym) -> zero orders
    broker.recent_orders.append(
        {**target_ord, "status": "CANCELED", "filled_qty": partial_qty, "filled_avg_price": float(closes[sym].dropna().iloc[-1])}
    )
    broker.open_orders = []
    executor.submitted.clear()
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2026, 12, 25, 16, 10, 0, tzinfo=timezone.utc),
    )
    assert executor.submitted == []
    assert mod._load_state()["rebal_pending"] is True

    # Cycle 4: Positions catch up to partial_qty -> ONLY the unfilled remainder is bought
    broker.positions[sym] = float(partial_qty)
    broker.cash = max(0.0, broker.cash - partial_qty * float(closes[sym].dropna().iloc[-1]))
    executor.submitted.clear()
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2026, 12, 25, 16, 15, 0, tzinfo=timezone.utc),
    )
    sym_buys = [o for o in executor.submitted if o["symbol"] == sym and o["side"].upper() == "BUY"]
    assert len(sym_buys) == 1
    assert sym_buys[0]["quantity"] < intended_qty
    assert sym_buys[0]["quantity"] <= intended_qty - partial_qty + 1
    assert sym_buys[0]["client_order_id"].endswith("-a2")


def test_contradictory_position_snapshot_defers_all_new_orders(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    broker = _MockBroker()
    executor = _MockExecutor(broker)
    t0 = datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc)

    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    first_ord = dict(broker.open_orders[0])
    broker.recent_orders = [
        {**o, "status": "FILLED", "filled_qty": o["qty"], "filled_avg_price": 100.0}
        for o in broker.open_orders
    ]
    broker.open_orders = []
    # Contradiction: confirmed cumulative fill for first_ord is qty, but broker reports qty + 50 extra shares!
    broker.positions = {o["symbol"]: float(o["qty"]) for o in broker.recent_orders}
    broker.positions[first_ord["symbol"]] += 50.0

    executor.submitted.clear()
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2026, 12, 25, 16, 5, 0, tzinfo=timezone.utc),
    )
    assert executor.submitted == []
    assert mod._load_state()["rebal_pending"] is True


def test_sell_fill_with_stale_position_snapshot_no_duplicate_sell(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    closes["OLD_EXIT"] = pd.Series(50.0, index=closes.index)
    vols["OLD_EXIT"] = pd.Series(1_000_000.0, index=vols.index)

    broker = _MockBroker(positions={"OLD_EXIT": 100.0}, cash=5_000.0, equity=10_000.0)
    executor = _MockExecutor(broker)
    t0 = datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc)

    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    sell_cid = next(o["client_order_id"] for o in executor.submitted if o["symbol"] == "OLD_EXIT")

    # Broker reports sell FILLED, but position snapshot STILL shows OLD_EXIT: 100.0 (stale)
    broker.recent_orders = [
        {**o, "status": "FILLED", "filled_qty": 100, "filled_avg_price": 50.0}
        for o in broker.open_orders
        if o["client_order_id"] == sell_cid
    ]
    broker.open_orders = []
    broker.positions = {"OLD_EXIT": 100.0}

    executor.submitted.clear()
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2026, 12, 25, 16, 5, 0, tzinfo=timezone.utc),
    )
    assert executor.submitted == []
    assert mod._load_state()["rebal_pending"] is True

    # Positions catch up: OLD_EXIT removed -> buys proceed, zero duplicate sell
    broker.positions = {}
    broker.cash = 10_000.0
    executor.submitted.clear()
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2026, 12, 25, 16, 10, 0, tzinfo=timezone.utc),
    )
    assert all(o["symbol"] != "OLD_EXIT" for o in executor.submitted)
    assert any(o["side"].upper() == "BUY" for o in executor.submitted)


def test_restart_after_fill_before_position_update_no_duplicate_order(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    broker1 = _MockBroker()
    exec1 = _MockExecutor(broker1)
    t0 = datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc)

    mod.run_cycle(
        skip_fundamentals=True, broker=broker1, executor=exec1,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    filled_orders = [
        {**o, "status": "FILLED", "filled_qty": o["qty"], "filled_avg_price": 100.0}
        for o in broker1.open_orders
    ]

    # Simulate fresh process restart: new broker & executor instances reading persisted state from disk
    broker2 = _MockBroker(positions={}, recent_orders=filled_orders, open_orders=[])
    exec2 = _MockExecutor(broker2)
    mod.run_cycle(
        skip_fundamentals=True, broker=broker2, executor=exec2,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2026, 12, 25, 16, 20, 0, tzinfo=timezone.utc),
    )
    assert exec2.submitted == []
    assert mod._load_state()["rebal_pending"] is True


def test_cross_rebalance_filled_stale_positions_blocks_new_rebalance_b(tmp_path, monkeypatch):
    """Rebalance A FILLED with stale empty positions; rebalance B starts -> zero duplicate orders."""
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    broker = _MockBroker()
    executor = _MockExecutor(broker)
    t0 = datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc)

    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    broker.recent_orders = [
        {**o, "status": "FILLED", "filled_qty": o["qty"], "filled_avg_price": 100.0}
        for o in broker.open_orders
    ]
    broker.open_orders = []
    broker.positions = {}

    # Force a brand-new active_rebalance_id (Rebalance B) while A's fills are still unreconciled
    st = mod._load_state()
    st["active_rebalance_id"] = "2026-12-MOM-B"
    st["rebal_pending"] = True
    mod._save_state(st)

    executor.submitted.clear()
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2026, 12, 25, 16, 30, 0, tzinfo=timezone.utc),
    )
    assert executor.submitted == []
    assert mod._load_state()["rebal_pending"] is True


def test_cross_rebalance_regime_flip_defers_orders_until_prior_fills_reconcile(tmp_path, monkeypatch):
    """Regime flip creates a new active_rebalance_id while prior fills are stale -> zero duplicate orders."""
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    broker = _MockBroker()
    executor = _MockExecutor(broker)
    t0 = datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc)

    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    rebal_a_id = mod._load_state()["active_rebalance_id"]
    broker.recent_orders = [
        {**o, "status": "FILLED", "filled_qty": o["qty"], "filled_avg_price": 100.0}
        for o in broker.open_orders
    ]
    broker.open_orders = []
    broker.positions = {}

    # Trigger a genuine SPY regime flip to RISK_OFF (sustained drop far below 200-day SMA)
    closes_flip = closes.copy()
    closes_flip["SPY"] = closes_flip["SPY"].copy()
    closes_flip.iloc[-15:, closes_flip.columns.get_loc("SPY")] = 200.0

    executor.submitted.clear()
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes_flip, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2026, 12, 26, 16, 0, 0, tzinfo=timezone.utc),
    )
    st = mod._load_state()
    assert st["active_rebalance_id"] != rebal_a_id
    assert st["risk_off"] is True
    assert executor.submitted == []
    assert st["rebal_pending"] is True


def test_cross_rebalance_monthly_rollover_defers_orders_until_prior_fills_reconcile(tmp_path, monkeypatch):
    """Monthly rollover (2026-12 -> 2027-01) while 2026-12 fills are stale -> zero duplicate orders."""
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels(end_date="2026-12-31")
    broker = _MockBroker()
    executor = _MockExecutor(broker)
    t0 = datetime(2026, 12, 31, 16, 0, 0, tzinfo=timezone.utc)

    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    assert mod._load_state()["active_rebalance_id"].startswith("2026-12")
    broker.recent_orders = [
        {**o, "status": "FILLED", "filled_qty": o["qty"], "filled_avg_price": 100.0}
        for o in broker.open_orders
    ]
    broker.open_orders = []
    broker.positions = {}

    executor.submitted.clear()
    t1 = datetime(2027, 1, 2, 16, 0, 0, tzinfo=timezone.utc)
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t1,
    )
    st = mod._load_state()
    assert st["active_rebalance_id"].startswith("2027-01")
    assert executor.submitted == []
    assert st["rebal_pending"] is True


def test_multiple_fills_across_rebalance_ids_reconcile_without_double_count():
    import trading_system.scripts.run_us_qc_long6_alpaca as mod

    state = {
        "active_rebalance_id": "2027-01-MOM",
        "rebalance_baseline_id": "2026-12-MOM",
        "rebalance_baseline_positions": {"AAPL": 0.0},
        "order_intents": {
            "cid-a": {
                "rebalance_id": "2026-12-MOM",
                "symbol": "AAPL",
                "side": "BUY",
                "filled_qty": 30.0,
                "reconciled_filled_qty": 0.0,
                "status": "FILLED",
            },
            "cid-b": {
                "rebalance_id": "2027-01-MOM",
                "symbol": "AAPL",
                "side": "BUY",
                "filled_qty": 20.0,
                "reconciled_filled_qty": 0.0,
                "status": "FILLED",
            },
        },
    }
    # Stale broker position (0) -> discrepancy expects 50 total
    eff_stale, disc_stale = mod.reconcile_positions_with_fills(state, "2027-01-MOM", {"AAPL": 0.0})
    assert "AAPL" in disc_stale
    assert disc_stale["AAPL"]["expected"] == 50.0
    assert eff_stale["AAPL"] == 50.0

    # Broker catches up to 50 -> reconciled, no double-counting
    eff_ok, disc_ok = mod.reconcile_positions_with_fills(state, "2027-01-MOM", {"AAPL": 50.0})
    assert disc_ok == {}
    assert eff_ok["AAPL"] == 50.0
    assert state["rebalance_baseline_positions"]["AAPL"] == 50.0
    assert state["order_intents"]["cid-a"]["reconciled_filled_qty"] == 30.0
    assert state["order_intents"]["cid-b"]["reconciled_filled_qty"] == 20.0

    # Repeated reconciliation after catch-up MUST NOT add fills a second time
    eff_again, disc_again = mod.reconcile_positions_with_fills(state, "2027-01-MOM", {"AAPL": 50.0})
    assert disc_again == {}
    assert eff_again["AAPL"] == 50.0


def test_partial_fill_in_rebalance_a_followed_by_b_retries_only_unfilled_exposure(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels(end_date="2026-12-31")
    broker = _MockBroker()
    executor = _MockExecutor(broker)
    t0 = datetime(2026, 12, 31, 16, 0, 0, tzinfo=timezone.utc)

    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    target_ord = dict(broker.open_orders[0])
    sym = target_ord["symbol"]
    intended_qty = int(target_ord["qty"])
    partial_qty = max(1, intended_qty // 3)
    other_orders = [dict(o) for o in broker.open_orders[1:]]

    # 9 orders filled & settled; target_ord CANCELED with partial_qty filled while position snapshot is stale (missing sym)
    broker.positions = {o["symbol"]: float(o["qty"]) for o in other_orders}
    invested_other = sum(o["qty"] * float(closes[o["symbol"]].dropna().iloc[-1]) for o in other_orders)
    broker.cash = max(0.0, 100_000.0 - invested_other)
    broker.recent_orders = [
        {**o, "status": "FILLED", "filled_qty": o["qty"], "filled_avg_price": float(closes[o["symbol"]].dropna().iloc[-1])}
        for o in other_orders
    ] + [
        {**target_ord, "status": "CANCELED", "filled_qty": partial_qty, "filled_avg_price": float(closes[sym].dropna().iloc[-1])}
    ]
    broker.open_orders = []

    # Monthly rollover into 2027-01 (Rebalance B) while sym is still stale -> zero new orders
    executor.submitted.clear()
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2027, 1, 2, 16, 0, 0, tzinfo=timezone.utc),
    )
    assert executor.submitted == []
    assert mod._load_state()["rebal_pending"] is True

    # Positions catch up to partial_qty -> only the unfilled remainder may be bought
    broker.positions[sym] = float(partial_qty)
    broker.cash = max(0.0, broker.cash - partial_qty * float(closes[sym].dropna().iloc[-1]))
    executor.submitted.clear()
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2027, 1, 3, 16, 0, 0, tzinfo=timezone.utc),
    )
    sym_buys = [o for o in executor.submitted if o["symbol"] == sym and o["side"].upper() == "BUY"]
    assert len(sym_buys) == 1
    assert sym_buys[0]["quantity"] < intended_qty
    assert sym_buys[0]["quantity"] <= intended_qty - partial_qty + 1


def test_sell_fill_in_rebalance_a_followed_by_b_no_duplicate_sell(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels(end_date="2026-12-31")
    closes["OLD_EXIT"] = pd.Series(50.0, index=closes.index)
    vols["OLD_EXIT"] = pd.Series(1_000_000.0, index=vols.index)

    broker = _MockBroker(positions={"OLD_EXIT": 100.0}, cash=5_000.0, equity=10_000.0)
    executor = _MockExecutor(broker)
    t0 = datetime(2026, 12, 31, 16, 0, 0, tzinfo=timezone.utc)

    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    sell_cid = next(o["client_order_id"] for o in executor.submitted if o["symbol"] == "OLD_EXIT")

    # Sell fills in A, broker still reports OLD_EXIT: 100.0, and monthly rollover starts B
    broker.recent_orders = [
        {**o, "status": "FILLED", "filled_qty": 100, "filled_avg_price": 50.0}
        for o in broker.open_orders
        if o["client_order_id"] == sell_cid
    ]
    broker.open_orders = []
    broker.positions = {"OLD_EXIT": 100.0}

    executor.submitted.clear()
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2027, 1, 2, 16, 0, 0, tzinfo=timezone.utc),
    )
    assert executor.submitted == []
    assert mod._load_state()["rebal_pending"] is True

    # Positions catch up: OLD_EXIT gone -> buys proceed with ZERO duplicate sell
    broker.positions = {}
    broker.cash = 10_000.0
    executor.submitted.clear()
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2027, 1, 3, 16, 0, 0, tzinfo=timezone.utc),
    )
    assert all(o["symbol"] != "OLD_EXIT" for o in executor.submitted)
    assert any(o["side"].upper() == "BUY" for o in executor.submitted)


def test_restart_across_rebalance_change_before_position_catchup(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels(end_date="2026-12-31")
    broker1 = _MockBroker()
    exec1 = _MockExecutor(broker1)
    t0 = datetime(2026, 12, 31, 16, 0, 0, tzinfo=timezone.utc)

    mod.run_cycle(
        skip_fundamentals=True, broker=broker1, executor=exec1,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    filled_orders = [
        {**o, "status": "FILLED", "filled_qty": o["qty"], "filled_avg_price": 100.0}
        for o in broker1.open_orders
    ]

    # Fresh restart in the next month while positions remain stale/empty
    broker2 = _MockBroker(positions={}, recent_orders=filled_orders, open_orders=[])
    exec2 = _MockExecutor(broker2)
    mod.run_cycle(
        skip_fundamentals=True, broker=broker2, executor=exec2,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2027, 1, 2, 16, 0, 0, tzinfo=timezone.utc),
    )
    assert exec2.submitted == []
    assert mod._load_state()["rebal_pending"] is True


def test_corrupted_baseline_and_malformed_broker_positions_fail_closed(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    import pytest

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    t0 = datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc)

    # 1. NaN, +inf, -inf, negative, bool, string broker position quantities fail closed before order planning
    for bad_val in (float("nan"), float("inf"), float("-inf"), -5.0, True, "bad"):
        broker = _MockBroker(positions={"AAPL": bad_val})
        executor = _MockExecutor(broker)
        with pytest.raises(RuntimeError, match="Fail-Closed"):
            mod.run_cycle(
                skip_fundamentals=True, broker=broker, executor=executor,
                closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
            )
        assert executor.submitted == []

    # 2. Corrupted persisted baseline fails closed
    for bad_baseline in ("corrupt", {"AAPL": float("nan")}, {"AAPL": float("inf")}, {"AAPL": -1.0}):
        state = {
            "active_rebalance_id": "2026-12-MOM",
            "rebalance_baseline_positions": bad_baseline,
            "order_intents": {},
        }
        with pytest.raises(RuntimeError, match="Fail-Closed"):
            mod.reconcile_positions_with_fills(state, "2026-12-MOM", {"AAPL": 0.0})


def test_normal_consecutive_rebalances_after_prior_fills_reconcile(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels(end_date="2026-12-15")
    broker = _MockBroker()
    executor = _MockExecutor(broker)

    # Month 1: submit 10 buys
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2026, 12, 15, 16, 0, 0, tzinfo=timezone.utc),
    )
    filled_m1 = [
        {**o, "status": "FILLED", "filled_qty": o["qty"], "filled_avg_price": float(closes[o["symbol"]].dropna().iloc[-1])}
        for o in broker.open_orders
    ]
    broker.recent_orders = filled_m1
    broker.open_orders = []
    broker.positions = {o["symbol"]: float(o["qty"]) for o in filled_m1}
    invested_m1 = sum(o["qty"] * float(closes[o["symbol"]].dropna().iloc[-1]) for o in filled_m1)
    broker.cash = max(0.0, 100_000.0 - invested_m1)

    # Settle Month 1
    executor.submitted.clear()
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2026, 12, 16, 16, 0, 0, tzinfo=timezone.utc),
    )
    assert mod._load_state()["rebal_pending"] is False
    assert executor.submitted == []

    # Month 2: rollover succeeds cleanly because Month 1 fills are fully reconciled (fresh Dec 31 panel)
    _, closes_m2, vols_m2 = _make_mock_panels(end_date="2026-12-31")
    executor.submitted.clear()
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes_m2, vols_override=vols_m2, universe_override=tickers,
        now_utc_override=datetime(2027, 1, 2, 16, 0, 0, tzinfo=timezone.utc),
    )
    st_m2 = mod._load_state()
    assert st_m2["active_rebalance_id"].startswith("2027-01")
    assert st_m2["rebal_pending"] is False
    assert executor.submitted == []


def _write_legacy_state_and_trades(tmp_path, state_override=None, trade_rows=None):
    import csv, json
    legacy_state = {
        "strategy_id": "QC_US_LONG6_ALPACA_PAPER",
        "last_rebal_ym": "2026-12",
        "last_session_date": "2026-12-25",
        "risk_off": False,
        "rebal_pending": False,
        "mom_ranked": [],
        "lowvol_ranked": [],
        "fundamentals_ym": "2026-12",
        "fundamentals_cache": {},
        "hwm": 100000.0,
    }
    if state_override:
        legacy_state.update(state_override)
    (tmp_path / "state.json").write_text(json.dumps(legacy_state), encoding="utf-8")
    if trade_rows is not None:
        with open(tmp_path / "trades.csv", "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(
                f,
                fieldnames=["timestamp", "session_date", "mode", "symbol", "side", "quantity", "price_hint", "status", "order_id"],
            )
            writer.writeheader()
            for r in trade_rows:
                writer.writerow(r)


def test_legacy_state_no_order_intents_blocks_when_broker_history_incomplete(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    import pytest

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    _write_legacy_state_and_trades(
        tmp_path,
        trade_rows=[{
            "timestamp": "2026-12-08 01:57:00",
            "session_date": "2026-12-08",
            "mode": "MOM",
            "symbol": "SN",
            "side": "buy",
            "quantity": "35",
            "price_hint": "262.71",
            "status": "SUBMITTED",
            "order_id": "dba7835e-3879-4905-a057-0c0b63cea54f",
        }],
    )
    # Broker history is missing the historical SUBMITTED order -> MUST fail closed (never infer!)
    broker = _MockBroker(positions={}, recent_orders=[], open_orders=[])
    executor = _MockExecutor(broker)
    with pytest.raises(RuntimeError, match="LEGACY_ORDER_MISSING_FROM_BROKER_HISTORY"):
        mod.run_cycle(
            skip_fundamentals=True, broker=broker, executor=executor,
            closes_override=closes, vols_override=vols, universe_override=tickers,
            now_utc_override=datetime(2026, 12, 26, 16, 0, 0, tzinfo=timezone.utc),
        )
    assert executor.submitted == []
    st = mod._load_state()
    assert st["migration_status"] == "PENDING_MANUAL_REVIEW"
    assert st["rebalance_baseline_positions"] is None
    assert "original_state_snapshot" in st["migration_evidence"]


def test_legacy_state_historical_submitted_not_assumed_filled_and_succeeds_when_verified(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    oid_buy = "11111111-1111-1111-1111-111111111111"
    oid_canceled = "22222222-2222-2222-2222-222222222222"
    _write_legacy_state_and_trades(
        tmp_path,
        trade_rows=[
            {"timestamp": "2026-12-08 01:57:00", "session_date": "2026-12-08", "mode": "MOM",
             "symbol": "STK00", "side": "buy", "quantity": "10", "price_hint": "100.0", "status": "SUBMITTED", "order_id": oid_buy},
            {"timestamp": "2026-12-08 01:57:00", "session_date": "2026-12-08", "mode": "MOM",
             "symbol": "STK01", "side": "buy", "quantity": "10", "price_hint": "100.0", "status": "SUBMITTED", "order_id": oid_canceled},
        ],
    )
    # Broker proves oid_buy FILLED (10) and oid_canceled CANCELED (0). Positions show STK00: 10, STK01: 0.
    broker = _MockBroker(
        positions={"STK00": 10.0},
        recent_orders=[
            {"id": oid_buy, "client_order_id": "legacy-buy-1", "symbol": "STK00", "side": "BUY",
             "qty": 10, "filled_qty": 10, "filled_avg_price": 100.0, "status": "FILLED", "submitted_at": "2026-12-08T01:57:00Z"},
            {"id": oid_canceled, "client_order_id": "legacy-can-1", "symbol": "STK01", "side": "BUY",
             "qty": 10, "filled_qty": 0, "filled_avg_price": 0.0, "status": "CANCELED", "submitted_at": "2026-12-08T01:57:00Z"},
        ],
    )
    executor = _MockExecutor(broker)
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2026, 12, 26, 16, 0, 0, tzinfo=timezone.utc),
    )
    st = mod._load_state()
    assert st["schema_version"] == 2
    assert st["migration_status"] == "MIGRATED"
    assert st["rebalance_baseline_positions"]["STK00"] == 10.0
    assert st["order_intents"]["legacy-buy-1"]["filled_qty"] == 10.0
    assert st["order_intents"]["legacy-can-1"]["filled_qty"] == 0.0


def test_legacy_bootstrap_blocks_on_open_orders_and_stale_positions(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    import pytest

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    oid = "33333333-3333-3333-3333-333333333333"
    _write_legacy_state_and_trades(
        tmp_path,
        trade_rows=[
            {"timestamp": "2026-12-08 01:57:00", "session_date": "2026-12-08", "mode": "MOM",
             "symbol": "STK00", "side": "buy", "quantity": "10", "price_hint": "100.0", "status": "SUBMITTED", "order_id": oid},
        ],
    )
    t0 = datetime(2026, 12, 26, 16, 0, 0, tzinfo=timezone.utc)

    # 1. Existing open order blocks bootstrap
    open_broker = _MockBroker(open_orders=[{"id": "open-1", "symbol": "STK00", "side": "BUY", "status": "NEW"}])
    open_exec = _MockExecutor(open_broker)
    with pytest.raises(RuntimeError, match="OPEN_ORDERS_PRESENT_AT_BOOTSTRAP"):
        mod.run_cycle(
            skip_fundamentals=True, broker=open_broker, executor=open_exec,
            closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
        )
    assert open_exec.submitted == []

    # 2. Filled historical order with stale position snapshot (positions={}) blocks bootstrap
    stale_dir = tmp_path / "stale_pos"
    stale_dir.mkdir(exist_ok=True)
    mod = _patch_paths(monkeypatch, stale_dir)
    _write_legacy_state_and_trades(
        stale_dir,
        trade_rows=[
            {"timestamp": "2026-12-08 01:57:00", "session_date": "2026-12-08", "mode": "MOM",
             "symbol": "STK00", "side": "buy", "quantity": "10", "price_hint": "100.0", "status": "SUBMITTED", "order_id": oid},
        ],
    )
    stale_broker = _MockBroker(
        positions={},
        recent_orders=[
            {"id": oid, "client_order_id": "leg-1", "symbol": "STK00", "side": "BUY",
             "qty": 10, "filled_qty": 10, "filled_avg_price": 100.0, "status": "FILLED", "submitted_at": "2026-12-08T01:57:00Z"},
        ],
    )
    stale_exec = _MockExecutor(stale_broker)
    with pytest.raises(RuntimeError, match="LEGACY_POSITION_MISMATCH"):
        mod.run_cycle(
            skip_fundamentals=True, broker=stale_broker, executor=stale_exec,
            closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
        )
    assert stale_exec.submitted == []
    assert mod._load_state()["migration_status"] == "PENDING_MANUAL_REVIEW"


def test_legacy_bootstrap_restart_and_repeated_migration_are_idempotent(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    import pytest

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    oid = "44444444-4444-4444-4444-444444444444"
    _write_legacy_state_and_trades(
        tmp_path,
        trade_rows=[
            {"timestamp": "2026-12-08 01:57:00", "session_date": "2026-12-08", "mode": "MOM",
             "symbol": "STK00", "side": "buy", "quantity": "10", "price_hint": "100.0", "status": "SUBMITTED", "order_id": oid},
        ],
    )
    t0 = datetime(2026, 12, 26, 16, 0, 0, tzinfo=timezone.utc)

    # First attempt fails closed (simulating interrupted/stale broker)
    b1 = _MockBroker(positions={}, recent_orders=[])
    with pytest.raises(RuntimeError, match="LEGACY_ORDER_MISSING_FROM_BROKER_HISTORY"):
        mod.run_cycle(
            skip_fundamentals=True, broker=b1, executor=_MockExecutor(b1),
            closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
        )
    orig_snap = mod._load_state()["migration_evidence"]["original_state_snapshot"]

    # Restart with complete broker history: automatic run_cycle() MUST STAY BLOCKED in PENDING_MANUAL_REVIEW
    b2 = _MockBroker(
        positions={"STK00": 10.0},
        recent_orders=[
            {"id": oid, "client_order_id": "leg-r", "symbol": "STK00", "side": "BUY",
             "qty": 10, "filled_qty": 10, "filled_avg_price": 100.0, "status": "FILLED", "submitted_at": "2026-12-08T01:57:00Z"},
        ],
    )
    e2 = _MockExecutor(b2)
    with pytest.raises(RuntimeError, match="PENDING_MANUAL_REVIEW"):
        mod.run_cycle(
            skip_fundamentals=True, broker=b2, executor=e2,
            closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
        )
    assert e2.submitted == []
    # Dry-run also MUST NOT bypass PENDING_MANUAL_REVIEW
    with pytest.raises(RuntimeError, match="PENDING_MANUAL_REVIEW"):
        mod.run_cycle(
            dry_run=True, skip_fundamentals=True, broker=b2, executor=e2,
            closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
        )

    # Explicit human-authorized recovery completes migration and preserves audit history
    st_pending = mod._load_state()
    monkeypatch.setenv("QC_LONG6_RECOVERY_OPERATORS", "operator-1")
    # Unauthorized operator or missing confirm MUST be rejected
    with pytest.raises(RuntimeError, match="explicit confirmation"):
        mod.authorize_manual_recovery(
            st_pending,
            authorized_by="operator-1",
            approval_ref="INC-2026-1225",
            broker=b2,
            trades_csv_path=str(tmp_path / "trades.csv"),
            now_utc=t0,
            confirm=False,
        )
    with pytest.raises(RuntimeError, match="not authorized"):
        mod.authorize_manual_recovery(
            st_pending,
            authorized_by="intruder",
            approval_ref="INC-2026-1225",
            broker=b2,
            trades_csv_path=str(tmp_path / "trades.csv"),
            now_utc=t0,
            confirm=True,
        )
    mod.authorize_manual_recovery(
        st_pending,
        authorized_by="operator-1",
        approval_ref="INC-2026-1225",
        broker=b2,
        trades_csv_path=str(tmp_path / "trades.csv"),
        now_utc=t0,
        confirm=True,
    )
    st_after = mod._load_state()
    assert orig_snap["last_rebal_ym"] == "2026-12"
    assert st_after["schema_version"] == 2
    assert st_after["migration_status"] == "MIGRATED"
    assert st_after["recovery_authorization_history"][0]["approval_ref"] == "INC-2026-1225"
    assert st_after["recovery_authorization_history"][0]["outcome"] == "MIGRATED"
    baseline_after = dict(st_after["rebalance_baseline_positions"])

    # Repeated run after authorized recovery is idempotent and does NOT corrupt baseline/intents
    mod.run_cycle(
        skip_fundamentals=True, broker=b2, executor=_MockExecutor(b2),
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    st_repeat = mod._load_state()
    assert st_repeat["schema_version"] == 2
    assert st_repeat["migration_status"] == "MIGRATED"
    assert st_repeat["rebalance_baseline_positions"]["STK00"] == baseline_after["STK00"]


def test_legacy_state_corrupted_json_and_invalid_schema_fail_closed(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    import pytest

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    broker = _MockBroker()
    executor = _MockExecutor(broker)
    t0 = datetime(2026, 12, 26, 16, 0, 0, tzinfo=timezone.utc)

    # 1. Corrupt JSON
    (tmp_path / "state.json").write_text("{corrupt json", encoding="utf-8")
    with pytest.raises(RuntimeError, match="Corrupted state JSON"):
        mod.run_cycle(
            skip_fundamentals=True, broker=broker, executor=executor,
            closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
        )
    assert executor.submitted == []

    # 2. Unsupported schema version
    _write_legacy_state_and_trades(tmp_path, state_override={"schema_version": 99})
    with pytest.raises(RuntimeError, match="schema_version"):
        mod.run_cycle(
            skip_fundamentals=True, broker=broker, executor=executor,
            closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
        )
    assert executor.submitted == []


def test_sell_fills_exceeding_verified_baseline_fail_closed_without_clamping(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    import pytest

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()

    # 1. reconcile_positions_with_fills rejects baseline + net_confirmed_fills < 0
    state = {
        "schema_version": 2,
        "migration_status": "MIGRATED",
        "active_rebalance_id": "2026-12-MOM",
        "rebalance_baseline_positions": {"OLD_EXIT": 10.0},
        "order_intents": {
            "cid-oversell": {
                "rebalance_id": "2026-12-MOM",
                "symbol": "OLD_EXIT",
                "side": "SELL",
                "filled_qty": 25.0,
                "reconciled_filled_qty": 0.0,
                "status": "FILLED",
            }
        },
    }
    with pytest.raises(RuntimeError, match="Impossible negative expected position"):
        mod.reconcile_positions_with_fills(state, "2026-12-MOM", {"OLD_EXIT": 0.0})

    # 2. bootstrap_legacy_state rejects sell fills exceeding zero baseline
    oid_sell = "55555555-5555-5555-5555-555555555555"
    _write_legacy_state_and_trades(
        tmp_path,
        trade_rows=[
            {"timestamp": "2026-12-11 12:08:02", "session_date": "2026-12-11", "mode": "LOWVOL",
             "symbol": "OLD_EXIT", "side": "sell", "quantity": "15", "price_hint": "50.0", "status": "SUBMITTED", "order_id": oid_sell},
        ],
    )
    broker = _MockBroker(
        positions={},
        recent_orders=[
            {"id": oid_sell, "client_order_id": "leg-sell", "symbol": "OLD_EXIT", "side": "SELL",
             "qty": 15, "filled_qty": 15, "filled_avg_price": 50.0, "status": "FILLED", "submitted_at": "2026-12-11T12:08:02Z"},
        ],
    )
    executor = _MockExecutor(broker)
    with pytest.raises(RuntimeError, match="NEGATIVE_EXPECTED_POSITION_FROM_SELL_FILLS"):
        mod.run_cycle(
            skip_fundamentals=True, broker=broker, executor=executor,
            closes_override=closes, vols_override=vols, universe_override=tickers,
            now_utc_override=datetime(2026, 12, 26, 16, 0, 0, tzinfo=timezone.utc),
        )
    assert executor.submitted == []


def test_position_reflects_buy_fill_before_order_endpoint_no_premature_baseline_advance(tmp_path, monkeypatch):
    """
    Order is still NEW with filled_qty=0 while broker.positions already shows the buy fill.
    Baseline MUST remain frozen at 0.0, new orders MUST be deferred, and when the order
    endpoint catches up to FILLED on the next cycle there MUST be ZERO double-counting.
    """
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    broker = _MockBroker()
    executor = _MockExecutor(broker)
    t0 = datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc)

    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    first_ord = dict(broker.open_orders[0])
    sym = first_ord["symbol"]
    qty = float(first_ord["qty"])

    # Race: positions endpoint ALREADY reflects the fill, order endpoint STILL says NEW / filled_qty=0
    broker.positions = {sym: qty}
    executor.submitted.clear()
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2026, 12, 25, 16, 1, 0, tzinfo=timezone.utc),
    )
    st_mid = mod._load_state()
    assert executor.submitted == []
    assert st_mid["rebal_pending"] is True
    # Critical invariant: baseline MUST remain frozen at 0.0 (NOT prematurely advanced to qty)
    assert st_mid["rebalance_baseline_positions"].get(sym, 0.0) == 0.0

    # Next cycle: order endpoint catches up to FILLED for all orders & positions match
    filled_all = [
        {**o, "status": "FILLED", "filled_qty": o["qty"], "filled_avg_price": float(closes[o["symbol"]].dropna().iloc[-1])}
        for o in broker.open_orders
    ]
    broker.recent_orders = filled_all
    broker.open_orders = []
    broker.positions = {o["symbol"]: float(o["qty"]) for o in filled_all}
    invested = sum(o["qty"] * float(closes[o["symbol"]].dropna().iloc[-1]) for o in filled_all)
    broker.cash = max(0.0, 100_000.0 - invested)

    executor.submitted.clear()
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2026, 12, 25, 16, 2, 0, tzinfo=timezone.utc),
    )
    st_final = mod._load_state()
    assert executor.submitted == []
    assert st_final["rebal_pending"] is False
    assert st_final["rebalance_baseline_positions"][sym] == qty
    assert st_final["order_intents"][first_ord["client_order_id"]]["reconciled_filled_qty"] == qty


def test_position_reflects_partial_fill_before_order_endpoint_freezes_baseline(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    broker = _MockBroker()
    executor = _MockExecutor(broker)
    t0 = datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc)

    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    first_ord = dict(broker.open_orders[0])
    sym = first_ord["symbol"]
    qty = float(first_ord["qty"])
    partial_qty = max(1.0, float(int(qty) // 3))

    # Cycle 2: positions already shows partial_qty while order endpoint still says NEW / filled_qty=0
    broker.positions = {sym: partial_qty}
    executor.submitted.clear()
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2026, 12, 25, 16, 1, 0, tzinfo=timezone.utc),
    )
    st2 = mod._load_state()
    assert executor.submitted == []
    assert st2["rebalance_baseline_positions"].get(sym, 0.0) == 0.0

    # Cycle 3: order endpoint catches up to PARTIALLY_FILLED (partial_qty) -> baseline still frozen until terminal
    broker.open_orders[0] = {**first_ord, "status": "PARTIALLY_FILLED", "filled_qty": partial_qty, "filled_avg_price": 100.0}
    executor.submitted.clear()
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2026, 12, 25, 16, 2, 0, tzinfo=timezone.utc),
    )
    st3 = mod._load_state()
    assert st3["rebalance_baseline_positions"].get(sym, 0.0) == 0.0
    assert st3["order_intents"][first_ord["client_order_id"]]["reconciled_filled_qty"] == 0.0
    assert st3["rebal_pending"] is True

    # Cycle 4: order completes FILLED with matching broker position -> baseline advances cleanly once
    filled_all = [
        {**o, "status": "FILLED", "filled_qty": o["qty"], "filled_avg_price": float(closes[o["symbol"]].dropna().iloc[-1])}
        for o in broker.open_orders
    ]
    broker.recent_orders = filled_all
    broker.open_orders = []
    broker.positions = {o["symbol"]: float(o["qty"]) for o in filled_all}
    invested = sum(o["qty"] * float(closes[o["symbol"]].dropna().iloc[-1]) for o in filled_all)
    broker.cash = max(0.0, 100_000.0 - invested)

    executor.submitted.clear()
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2026, 12, 25, 16, 3, 0, tzinfo=timezone.utc),
    )
    st4 = mod._load_state()
    assert executor.submitted == []
    assert st4["rebal_pending"] is False
    assert st4["rebalance_baseline_positions"][sym] == qty


def test_position_reflects_sell_fill_before_order_endpoint_freezes_baseline(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    closes["OLD_EXIT"] = pd.Series(50.0, index=closes.index)
    vols["OLD_EXIT"] = pd.Series(1_000_000.0, index=vols.index)

    broker = _MockBroker(positions={"OLD_EXIT": 100.0}, cash=95_000.0, equity=100_000.0)
    executor = _MockExecutor(broker)
    t0 = datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc)

    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    sell_ord = dict(broker.open_orders[0])
    assert sell_ord["symbol"] == "OLD_EXIT"

    # Race: positions endpoint ALREADY removed OLD_EXIT, order endpoint STILL reports NEW / filled_qty=0
    broker.positions = {}
    broker.cash = 100_000.0
    executor.submitted.clear()
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2026, 12, 25, 16, 1, 0, tzinfo=timezone.utc),
    )
    st_mid = mod._load_state()
    assert executor.submitted == []
    assert st_mid["rebal_pending"] is True
    # Baseline MUST stay frozen at 100.0 (not prematurely advanced to 0.0)
    assert st_mid["rebalance_baseline_positions"]["OLD_EXIT"] == 100.0

    # Order endpoint catches up to FILLED -> baseline advances cleanly to 0.0, no duplicate sell
    broker.recent_orders = [{**sell_ord, "status": "FILLED", "filled_qty": 100, "filled_avg_price": 50.0}]
    broker.open_orders = []
    executor.submitted.clear()
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2026, 12, 25, 16, 2, 0, tzinfo=timezone.utc),
    )
    st_after = mod._load_state()
    assert st_after["rebalance_baseline_positions"]["OLD_EXIT"] == 0.0
    assert all(o["symbol"] != "OLD_EXIT" for o in executor.submitted)
    assert any(o["side"].upper() == "BUY" for o in executor.submitted)


def test_unknown_status_and_multiple_orders_freeze_baseline_until_all_terminal():
    import trading_system.scripts.run_us_qc_long6_alpaca as mod

    # 1. UNKNOWN status prevents premature baseline advancement
    st_unknown = {
        "schema_version": 2,
        "migration_status": "MIGRATED",
        "active_rebalance_id": "2026-12-MOM",
        "rebalance_baseline_positions": {"AAPL": 0.0},
        "order_intents": {
            "cid-unk": {
                "rebalance_id": "2026-12-MOM",
                "symbol": "AAPL",
                "side": "BUY",
                "filled_qty": 0.0,
                "reconciled_filled_qty": 0.0,
                "status": "UNKNOWN",
            }
        },
    }
    eff, disc = mod.reconcile_positions_with_fills(st_unknown, "2026-12-MOM", {"AAPL": 50.0})
    assert "AAPL" in disc
    assert st_unknown["rebalance_baseline_positions"]["AAPL"] == 0.0
    assert eff["AAPL"] == 0.0

    # 2. Multiple outstanding orders for the same symbol: baseline frozen until ALL are terminal
    st_multi = {
        "schema_version": 2,
        "migration_status": "MIGRATED",
        "active_rebalance_id": "2026-12-MOM",
        "rebalance_baseline_positions": {"AAPL": 0.0},
        "order_intents": {
            "cid-1": {
                "rebalance_id": "2026-12-MOM",
                "symbol": "AAPL",
                "side": "BUY",
                "filled_qty": 30.0,
                "reconciled_filled_qty": 0.0,
                "status": "FILLED",
            },
            "cid-2": {
                "rebalance_id": "2026-12-MOM",
                "symbol": "AAPL",
                "side": "BUY",
                "filled_qty": 0.0,
                "reconciled_filled_qty": 0.0,
                "status": "NEW",
            },
        },
    }
    # Even when broker shows 30.0 matching cid-1, cid-2 is still non-terminal -> freeze baseline!
    _, disc_m = mod.reconcile_positions_with_fills(st_multi, "2026-12-MOM", {"AAPL": 30.0})
    assert disc_m == {}
    assert st_multi["rebalance_baseline_positions"]["AAPL"] == 0.0
    assert st_multi["order_intents"]["cid-1"]["reconciled_filled_qty"] == 0.0

    # Once cid-2 becomes FILLED with 20.0 and broker shows 50.0 -> advance baseline to 50.0
    st_multi["order_intents"]["cid-2"]["status"] = "FILLED"
    st_multi["order_intents"]["cid-2"]["filled_qty"] = 20.0
    _, disc_done = mod.reconcile_positions_with_fills(st_multi, "2026-12-MOM", {"AAPL": 50.0})
    assert disc_done == {}
    assert st_multi["rebalance_baseline_positions"]["AAPL"] == 50.0
    assert st_multi["order_intents"]["cid-1"]["reconciled_filled_qty"] == 30.0
    assert st_multi["order_intents"]["cid-2"]["reconciled_filled_qty"] == 20.0


def test_restart_between_position_update_and_order_status_update(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    broker1 = _MockBroker()
    exec1 = _MockExecutor(broker1)
    t0 = datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc)

    mod.run_cycle(
        skip_fundamentals=True, broker=broker1, executor=exec1,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    open_snapshot = [dict(o) for o in broker1.open_orders]
    sym = open_snapshot[0]["symbol"]
    qty = float(open_snapshot[0]["qty"])

    # Restart 1: positions endpoint already updated, orders endpoint still reports NEW / filled_qty=0
    broker2 = _MockBroker(positions={sym: qty}, open_orders=open_snapshot, recent_orders=[])
    exec2 = _MockExecutor(broker2)
    mod.run_cycle(
        skip_fundamentals=True, broker=broker2, executor=exec2,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2026, 12, 25, 16, 1, 0, tzinfo=timezone.utc),
    )
    assert exec2.submitted == []
    assert mod._load_state()["rebalance_baseline_positions"].get(sym, 0.0) == 0.0

    # Restart 2: orders endpoint catches up to FILLED, positions match
    filled_all = [
        {**o, "status": "FILLED", "filled_qty": o["qty"], "filled_avg_price": float(closes[o["symbol"]].dropna().iloc[-1])}
        for o in open_snapshot
    ]
    invested = sum(o["qty"] * float(closes[o["symbol"]].dropna().iloc[-1]) for o in filled_all)
    broker3 = _MockBroker(
        positions={o["symbol"]: float(o["qty"]) for o in filled_all},
        cash=max(0.0, 100_000.0 - invested),
        open_orders=[],
        recent_orders=filled_all,
    )
    exec3 = _MockExecutor(broker3)
    mod.run_cycle(
        skip_fundamentals=True, broker=broker3, executor=exec3,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2026, 12, 25, 16, 2, 0, tzinfo=timezone.utc),
    )
    st3 = mod._load_state()
    assert exec3.submitted == []
    assert st3["rebal_pending"] is False
    assert st3["rebalance_baseline_positions"][sym] == qty


def test_submit_terminal_filled_missing_fill_qty_fails_closed(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    import pytest

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    broker = _MockBroker()

    class _BadFilledExec(_MockExecutor):
        def submit_order(self, order):
            return {"status": "FILLED", "order_id": "ord-no-qty"}  # missing filled_quantity!

    with pytest.raises(RuntimeError, match="missing filled_quantity"):
        mod.run_cycle(
            skip_fundamentals=True, broker=broker, executor=_BadFilledExec(broker),
            closes_override=closes, vols_override=vols, universe_override=tickers,
            now_utc_override=datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc),
        )


def test_completed_sell_proceeds_to_buy_phase_without_duplicate_sell(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    closes["OLD_EXIT"] = pd.Series(50.0, index=closes.index)
    vols["OLD_EXIT"] = pd.Series(1_000_000.0, index=vols.index)

    broker = _MockBroker(
        positions={"OLD_EXIT": 100.0},
        cash=5_000.0,
        equity=10_000.0,
        open_orders=[],
    )
    executor = _MockExecutor(broker)
    t0 = datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc)

    # Cycle 1: sell OLD_EXIT; buys are planned or blocked after sell submission
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    sell_submits_1 = [o for o in executor.submitted if o["symbol"] == "OLD_EXIT" and o["side"].upper() == "SELL"]
    assert len(sell_submits_1) == 1
    sell_cid = sell_submits_1[0]["client_order_id"]

    # Broker fills the sell and updates cash & positions
    broker.recent_orders = [
        {**o, "status": "FILLED", "filled_qty": o["qty"], "filled_avg_price": 50.0}
        for o in broker.open_orders
        if o["client_order_id"] == sell_cid
    ]
    broker.open_orders = [o for o in broker.open_orders if o["client_order_id"] != sell_cid]
    broker.positions = {}
    broker.cash = 10_000.0
    broker.equity = 10_000.0

    # Cycle 2: buy phase executes; ZERO duplicate sells submitted for OLD_EXIT
    executor.submitted.clear()
    t1 = datetime(2026, 12, 25, 17, 0, 0, tzinfo=timezone.utc)
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t1,
    )
    st = mod._load_state()
    assert st["order_intents"][sell_cid]["status"] == "FILLED"
    sell_submits_2 = [o for o in executor.submitted if o["symbol"] == "OLD_EXIT" and o["side"].upper() == "SELL"]
    buy_submits_2 = [o for o in executor.submitted if o["side"].upper() == "BUY"]
    assert sell_submits_2 == []
    assert buy_submits_2


def test_crash_recovery_intended_order_adopted_or_retried_safely(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    t0 = datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc)

    # First run with dry_run=False and broker holding a pre-crash accepted order
    # Determine ranked symbols deterministically via compute_qc_long6_rankings
    mom_ranked, _, _ = mod.compute_qc_long6_rankings(closes, vols, quality_meta=None)
    selected = mod.select_with_buffer(mom_ranked, [])
    adopted_sym = selected[0]
    retried_sym = selected[1]
    rebal_id = "2026-12-MOM"
    adopted_cid = f"qc6-{rebal_id}-{adopted_sym}-buy-a1"
    retried_cid = f"qc6-{rebal_id}-{retried_sym}-buy-a1"

    # Simulate pre-crash state with two write-ahead INTENDED records:
    # 1) adopted_cid reached Alpaca before crash (now ACCEPTED in broker.open_orders)
    # 2) retried_cid never reached Alpaca before crash (absent at broker)
    state = {
        "schema_version": 2,
        "migration_status": "MIGRATED",
        "rebalance_baseline_positions": {},
        "strategy_id": "QC_US_LONG6_ALPACA_PAPER",
        "last_rebal_ym": "2026-12",
        "last_session_date": "2026-12-25",
        "risk_off": False,
        "rebal_pending": True,
        "active_rebalance_id": rebal_id,
        "order_intents": {
            adopted_cid: {
                "rebalance_id": rebal_id,
                "client_order_id": adopted_cid,
                "order_id": "",
                "symbol": adopted_sym,
                "side": "BUY",
                "intended_qty": 50,
                "filled_qty": 0.0,
                "avg_fill_price": 0.0,
                "attempt": 1,
                "submitted_at": "2026-12-25T15:59:00+00:00",
                "status": "INTENDED",
                "last_error": None,
            },
            retried_cid: {
                "rebalance_id": rebal_id,
                "client_order_id": retried_cid,
                "order_id": "",
                "symbol": retried_sym,
                "side": "BUY",
                "intended_qty": 50,
                "filled_qty": 0.0,
                "avg_fill_price": 0.0,
                "attempt": 1,
                "submitted_at": "2026-12-25T15:59:00+00:00",
                "status": "INTENDED",
                "last_error": None,
            },
        },
        "mom_ranked": mom_ranked,
        "lowvol_ranked": [],
        "fundamentals_ym": "2026-12",
        "fundamentals_cache": {},
        "hwm": 100_000.0,
    }
    mod._save_state(state)

    broker = _MockBroker(
        open_orders=[{
            "id": "ord-crash-adopted",
            "client_order_id": adopted_cid,
            "symbol": adopted_sym,
            "side": "BUY",
            "qty": 50,
            "filled_qty": 0,
            "filled_avg_price": 0.0,
            "status": "ACCEPTED",
            "submitted_at": "2026-12-25T15:59:01Z",
        }]
    )
    executor = _MockExecutor(broker)
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    st = mod._load_state()
    submitted_cids = [o["client_order_id"] for o in executor.submitted]
    # Adopted order must NOT be resubmitted
    assert adopted_cid not in submitted_cids
    assert st["order_intents"][adopted_cid]["order_id"] == "ord-crash-adopted"
    assert st["order_intents"][adopted_cid]["status"] == "ACCEPTED"
    # Conservative account-wide fail-closed policy:
    # Missing broker history for INTENDED is NOT proof it never reached Alpaca,
    # and adopted order is still non-terminal, so ZERO new orders may be submitted.
    assert submitted_cids == []
    assert st["order_intents"][retried_cid]["last_error"] == "NOT_FOUND_AT_BROKER_AFTER_INTENT"
    assert st["rebal_pending"] is True


def test_unrelated_manual_open_order_enforces_account_wide_blocking_policy(tmp_path, monkeypatch):
    """
    Explicitly verifies and documents the account-wide open-order blocking policy:
    1. Any unrelated open SELL order blocks ALL planned buys and keeps rebal_pending=True.
    2. Any unrelated open BUY order adds its ID to unresolved_cids and keeps rebal_pending=True.
    """
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    t0 = datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc)

    # Case 1: Unrelated manual open SELL blocks ALL buys and keeps rebal_pending True
    sell_broker = _MockBroker(
        open_orders=[{
            "id": "manual-sell-1",
            "client_order_id": "manual-user-sell-xyz",
            "symbol": "MANUAL_XYZ",
            "side": "SELL",
            "qty": 10,
            "filled_qty": 0,
            "filled_avg_price": 0.0,
            "status": "NEW",
            "submitted_at": "2026-12-25T15:00:00Z",
        }]
    )
    sell_exec = _MockExecutor(sell_broker)
    mod.run_cycle(
        skip_fundamentals=True, broker=sell_broker, executor=sell_exec,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    assert sell_exec.submitted == []
    assert mod._load_state()["rebal_pending"] is True

    # Case 2: Unrelated manual open BUY keeps rebal_pending True even if strategy buys are submitted
    buy_broker = _MockBroker(
        open_orders=[{
            "id": "manual-buy-1",
            "client_order_id": "manual-user-buy-xyz",
            "symbol": "MANUAL_XYZ",
            "side": "BUY",
            "qty": 5,
            "filled_qty": 0,
            "filled_avg_price": 0.0,
            "status": "NEW",
            "submitted_at": "2026-12-25T15:00:00Z",
        }]
    )
    buy_exec = _MockExecutor(buy_broker)
    mod.run_cycle(
        skip_fundamentals=True, broker=buy_broker, executor=buy_exec,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    assert mod._load_state()["rebal_pending"] is True
    assert buy_exec.submitted == []


def test_unresolved_buy_blocks_new_sell_and_unrelated_orders(tmp_path, monkeypatch):
    """Account-wide policy: an unresolved BUY blocks opposite-side SELLs AND unrelated orders."""
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    closes["OLD_EXIT"] = pd.Series(50.0, index=closes.index)
    vols["OLD_EXIT"] = pd.Series(1_000_000.0, index=vols.index)

    # Holding OLD_EXIT (5% weight, below 15% ceiling) would normally trigger a SELL;
    # open BUY on unrelated symbol MUST block it under account-wide unresolved-order policy.
    broker = _MockBroker(
        positions={"OLD_EXIT": 100.0},
        cash=95_000.0,
        equity=100_000.0,
        open_orders=[{
            "id": "open-buy-1",
            "client_order_id": "qc6-2026-12-MOM-OTHER-buy-a1",
            "symbol": "OTHER",
            "side": "BUY",
            "qty": 5,
            "filled_qty": 0,
            "filled_avg_price": 0.0,
            "status": "NEW",
            "submitted_at": "2026-12-25T15:00:00Z",
        }],
    )
    executor = _MockExecutor(broker)
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc),
    )
    assert executor.submitted == []
    assert mod._load_state()["rebal_pending"] is True


def test_unknown_and_non_terminal_statuses_block_all_new_submissions(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    for non_term_status in ("INTENDED", "UNKNOWN", "PENDING_CANCEL", "PENDING_REPLACE", "CUSTOM_UNRECOGNIZED"):
        sub_dir = tmp_path / non_term_status.lower()
        sub_dir.mkdir(exist_ok=True)
        mod = _patch_paths(monkeypatch, sub_dir)
        tickers, closes, vols = _make_mock_panels()
        state = {
            "schema_version": 2,
            "migration_status": "MIGRATED",
            "strategy_id": "QC_US_LONG6_ALPACA_PAPER",
            "last_rebal_ym": "2026-12",
            "last_session_date": "2026-12-25",
            "risk_off": False,
            "rebal_pending": True,
            "active_rebalance_id": "2026-12-MOM",
            "rebalance_baseline_positions": {},
            "order_intents": {
                "cid-unresolved": {
                    "rebalance_id": "2026-12-MOM",
                    "client_order_id": "cid-unresolved",
                    "order_id": "ord-unresolved",
                    "symbol": "UNREL",
                    "side": "BUY",
                    "intended_qty": 10,
                    "filled_qty": 0.0,
                    "reconciled_filled_qty": 0.0,
                    "avg_fill_price": 0.0,
                    "attempt": 1,
                    "submitted_at": "2026-12-25T15:00:00+00:00",
                    "status": non_term_status,
                    "last_error": None,
                }
            },
            "mom_ranked": [],
            "lowvol_ranked": [],
            "fundamentals_ym": "2026-12",
            "fundamentals_cache": {},
            "hwm": 100_000.0,
        }
        mod._save_state(state)
        broker = _MockBroker()
        executor = _MockExecutor(broker)
        mod.run_cycle(
            skip_fundamentals=True, broker=broker, executor=executor,
            closes_override=closes, vols_override=vols, universe_override=tickers,
            now_utc_override=datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc),
        )
        assert executor.submitted == [], f"Expected zero orders for status={non_term_status}"
        assert mod._load_state()["rebal_pending"] is True


def test_restart_with_unresolved_order_submits_zero_new_orders(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    broker1 = _MockBroker()
    exec1 = _MockExecutor(broker1)
    t0 = datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc)

    mod.run_cycle(
        skip_fundamentals=True, broker=broker1, executor=exec1,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    open_orders = [dict(o) for o in broker1.open_orders]
    assert open_orders

    # Simulate fresh process restart while broker orders are still open
    broker2 = _MockBroker(open_orders=open_orders, positions={}, recent_orders=[])
    exec2 = _MockExecutor(broker2)
    mod.run_cycle(
        skip_fundamentals=True, broker=broker2, executor=exec2,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2026, 12, 25, 17, 0, 0, tzinfo=timezone.utc),
    )
    assert exec2.submitted == []
    assert mod._load_state()["rebal_pending"] is True


def test_alpaca_get_all_orders_complete_paginates_over_500_same_timestamp(monkeypatch):
    """
    More than 500 orders sharing the EXACT same submission timestamp MUST all be
    retrieved via exclusive `before_order_id` pagination (never `until`/`after`).
    """
    from trading_system.app.broker.alpaca import AlpacaBrokerAdapter

    adapter = AlpacaBrokerAdapter(api_key="PKTEST", api_secret="SECTEST")
    same_ts = "2026-12-25T16:00:00Z"
    # 505 orders all sharing the identical submission timestamp
    all_backing_orders = [
        {
            "id": f"ord-{i:04d}",
            "client_order_id": f"cid-{i:04d}",
            "symbol": "STK00" if i == 504 else "SPY",
            "side": "buy",
            "qty": "10" if i == 504 else "1",
            "filled_qty": "10" if i == 504 else "0",
            "filled_avg_price": "100.0" if i == 504 else None,
            "status": "filled" if i == 504 else "canceled",
            "submitted_at": same_ts,
        }
        for i in range(505)
    ]
    seen_params = []

    class _FakeResp:
        def __init__(self, payload, status_code=200):
            self._payload = payload
            self.status_code = status_code

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def json(self):
            return self._payload

    def _fake_get(url, params=None, headers=None, timeout=8):
        p = dict(params or {})
        seen_params.append(p)
        assert "until" not in p and "after" not in p
        limit = int(p["limit"])
        if "before_order_id" not in p:
            return _FakeResp(all_backing_orders[:limit])
        cursor = p["before_order_id"]
        idx = next(k for k, o in enumerate(all_backing_orders) if o["id"] == cursor)
        # Exclusive before_order_id semantics: start strictly after the cursor
        return _FakeResp(all_backing_orders[idx + 1 : idx + 1 + limit])

    monkeypatch.setattr("trading_system.app.broker.alpaca.requests.get", _fake_get)
    result = adapter.get_all_orders_complete(page_size=500, max_pages=5)

    assert result["complete"] is True
    assert result["authenticated"] is True
    assert len(seen_params) == 2
    assert seen_params[0]["direction"] == "desc"
    assert seen_params[1]["before_order_id"] == "ord-0499"
    all_orders = result["orders"]
    assert len(all_orders) == 505
    assert "ord-0504" in {o["id"] for o in all_orders}


def test_alpaca_get_all_orders_complete_boundary_ties_mixed_ts_and_dedup(monkeypatch):
    """Handles page-boundary timestamp ties, mixed timestamps, duplicate IDs, and empty history."""
    from trading_system.app.broker.alpaca import AlpacaBrokerAdapter

    adapter = AlpacaBrokerAdapter(api_key="PKTEST", api_secret="SECTEST")

    class _FakeResp:
        def __init__(self, payload):
            self._payload = payload
            self.status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return self._payload

    # 1. Empty history handled safely and explicitly
    monkeypatch.setattr("trading_system.app.broker.alpaca.requests.get", lambda *a, **kw: _FakeResp([]))
    empty_res = adapter.get_all_orders_complete(page_size=500, max_pages=5)
    assert empty_res == {"orders": [], "complete": True, "authenticated": True}

    # 2. Boundary timestamp ties + mixed timestamps + overlapping duplicate ID across pages
    page1 = [
        {"id": "o-1", "symbol": "SPY", "side": "buy", "qty": "1", "filled_qty": "0",
         "status": "canceled", "submitted_at": "2026-12-25T16:05:00Z"},
        {"id": "o-2", "symbol": "SPY", "side": "buy", "qty": "1", "filled_qty": "0",
         "status": "canceled", "submitted_at": "2026-12-25T16:00:00Z"},
    ]
    # Duplicate o-2 at boundary + o-3 sharing exact same boundary timestamp + o-4 older
    page2 = [
        dict(page1[-1]),
        {"id": "o-3", "symbol": "SPY", "side": "buy", "qty": "1", "filled_qty": "0",
         "status": "canceled", "submitted_at": "2026-12-25T16:00:00Z"},
        {"id": "o-4", "symbol": "STK00", "side": "buy", "qty": "5", "filled_qty": "5",
         "status": "filled", "submitted_at": "2026-12-20T12:00:00Z"},
    ]
    page3 = []
    calls = []

    def _paged(url, params=None, headers=None, timeout=8):
        p = dict(params or {})
        calls.append(p)
        if "before_order_id" not in p:
            return _FakeResp(page1)
        if p["before_order_id"] == "o-2":
            return _FakeResp(page2[:2])
        if p["before_order_id"] == "o-3":
            return _FakeResp(page2[2:])
        return _FakeResp(page3)

    monkeypatch.setattr("trading_system.app.broker.alpaca.requests.get", _paged)
    res = adapter.get_all_orders_complete(page_size=2, max_pages=5)
    assert res["complete"] is True
    assert res["authenticated"] is True
    assert {o["id"] for o in res["orders"]} == {"o-1", "o-2", "o-3", "o-4"}
    assert len(res["orders"]) == 4
    assert all("until" not in c and "after" not in c for c in calls)


def test_alpaca_get_all_orders_complete_fails_closed_on_incomplete_or_error(monkeypatch):
    import pytest
    from trading_system.app.broker.alpaca import AlpacaBrokerAdapter
    from trading_system.app.common.interfaces import BrokerConnectionError

    adapter = AlpacaBrokerAdapter(api_key="PKTEST", api_secret="SECTEST")
    monkeypatch.setattr("trading_system.app.broker.alpaca.time.sleep", lambda *_: None)

    class _FakeResp:
        def __init__(self, payload, status_code=200):
            self._payload = payload
            self.status_code = status_code

        def raise_for_status(self):
            if self.status_code >= 400:
                raise RuntimeError(f"HTTP {self.status_code}")

        def json(self):
            return self._payload

    # 1. max_pages exhausted while page is still full -> fail closed
    def _always_full(url, params=None, headers=None, timeout=8):
        prefix = "p1" if "before_order_id" not in (params or {}) else "p2"
        return _FakeResp([
            {"id": f"{prefix}-a", "symbol": "SPY", "side": "buy", "qty": "1", "filled_qty": "0", "status": "canceled"},
            {"id": f"{prefix}-b", "symbol": "SPY", "side": "buy", "qty": "1", "filled_qty": "0", "status": "canceled"},
        ])

    monkeypatch.setattr("trading_system.app.broker.alpaca.requests.get", _always_full)
    with pytest.raises(BrokerConnectionError, match="exhausted max_pages"):
        adapter.get_all_orders_complete(page_size=2, max_pages=1)

    # 2. Repeated page detection -> fail closed
    monkeypatch.setattr(
        "trading_system.app.broker.alpaca.requests.get",
        lambda *a, **kw: _FakeResp([
            {"id": "dup-1", "symbol": "SPY", "side": "buy", "qty": "1", "filled_qty": "0", "status": "canceled"},
            {"id": "dup-2", "symbol": "SPY", "side": "buy", "qty": "1", "filled_qty": "0", "status": "canceled"},
        ]),
    )
    with pytest.raises(BrokerConnectionError, match="Repeated orders page"):
        adapter.get_all_orders_complete(page_size=2, max_pages=3)

    # 3. Repeated/stalled before_order_id cursor -> fail closed
    def _stalled_cursor(url, params=None, headers=None, timeout=8):
        if "before_order_id" not in (params or {}):
            return _FakeResp([
                {"id": "c-1", "symbol": "SPY", "side": "buy", "qty": "1", "filled_qty": "0", "status": "canceled"},
                {"id": "c-2", "symbol": "SPY", "side": "buy", "qty": "1", "filled_qty": "0", "status": "canceled"},
            ])
        return _FakeResp([
            {"id": "c-3", "symbol": "SPY", "side": "buy", "qty": "1", "filled_qty": "0", "status": "canceled"},
            {"id": "c-2", "symbol": "SPY", "side": "buy", "qty": "1", "filled_qty": "0", "status": "canceled"},
        ])

    monkeypatch.setattr("trading_system.app.broker.alpaca.requests.get", _stalled_cursor)
    with pytest.raises(BrokerConnectionError, match="Repeated or stalled before_order_id"):
        adapter.get_all_orders_complete(page_size=2, max_pages=3)

    # 4. Malformed payloads (non-list, non-dict entry, missing/non-string ID) -> fail closed
    for bad_payload in (
        {"not": "a list"},
        ["not-a-dict"],
        [{"id": None, "symbol": "SPY", "side": "buy"}],
        [{"id": "   ", "symbol": "SPY", "side": "buy"}],
        [{"id": 12345, "symbol": "SPY", "side": "buy"}],
    ):
        monkeypatch.setattr("trading_system.app.broker.alpaca.requests.get", lambda *a, _p=bad_payload, **kw: _FakeResp(_p))
        with pytest.raises(BrokerConnectionError):
            adapter.get_all_orders_complete(page_size=2, max_pages=2)

    # 5. Error on page 2 -> fail closed (must NOT silently return partial page 1)
    def _fail_page_2(url, params=None, headers=None, timeout=8):
        if "before_order_id" not in (params or {}):
            return _FakeResp([
                {"id": "ok-1", "symbol": "SPY", "side": "buy", "qty": "1", "filled_qty": "0", "status": "canceled"},
                {"id": "ok-2", "symbol": "SPY", "side": "buy", "qty": "1", "filled_qty": "0", "status": "canceled"},
            ])
        return _FakeResp([], status_code=500)

    monkeypatch.setattr("trading_system.app.broker.alpaca.requests.get", _fail_page_2)
    with pytest.raises(BrokerConnectionError, match="HTTP 500"):
        adapter.get_all_orders_complete(page_size=2, max_pages=3)


def test_legacy_migration_finds_older_order_past_500_via_pagination(tmp_path, monkeypatch):
    """End-to-end legacy migration succeeds when required historical order is beyond the first 500 orders."""
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    older_oid = "99999999-9999-9999-9999-999999999999"
    _write_legacy_state_and_trades(
        tmp_path,
        trade_rows=[{
            "timestamp": "2026-11-01 16:00:00",
            "session_date": "2026-11-01",
            "mode": "MOM",
            "symbol": "STK00",
            "side": "buy",
            "quantity": "10",
            "price_hint": "100.0",
            "status": "SUBMITTED",
            "order_id": older_oid,
        }],
    )

    class _PaginatingBroker(_MockBroker):
        def get_all_orders_complete(self, page_size=500, max_pages=20):
            orders = [
                {"id": f"noise-{i}", "client_order_id": f"noise-{i}", "symbol": "SPY", "side": "BUY",
                 "qty": 1, "filled_qty": 0, "filled_avg_price": 0.0, "status": "CANCELED",
                 "submitted_at": "2026-12-20T00:00:00Z"}
                for i in range(505)
            ]
            orders.append({
                "id": older_oid,
                "client_order_id": "legacy-older-506",
                "symbol": "STK00",
                "side": "BUY",
                "qty": 10,
                "filled_qty": 10,
                "filled_avg_price": 100.0,
                "status": "FILLED",
                "submitted_at": "2026-11-01T16:00:00Z",
            })
            return {"orders": orders, "complete": True, "authenticated": True}

    broker = _PaginatingBroker(positions={"STK00": 10.0})
    executor = _MockExecutor(broker)
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2026, 12, 26, 16, 0, 0, tzinfo=timezone.utc),
    )
    st = mod._load_state()
    assert st["schema_version"] == 2
    assert st["migration_status"] == "MIGRATED"
    assert st["rebalance_baseline_positions"]["STK00"] == 10.0
    assert st["order_intents"]["legacy-older-506"]["order_id"] == older_oid


def test_legacy_migration_fails_closed_when_history_incomplete_or_unpaginated(tmp_path, monkeypatch):
    """Legacy migration MUST refuse to establish a baseline if complete=False or unpaginated full page."""
    from datetime import datetime, timezone
    import pytest

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    oid = "77777777-7777-7777-7777-777777777777"
    _write_legacy_state_and_trades(
        tmp_path,
        trade_rows=[{
            "timestamp": "2026-12-08 01:57:00",
            "session_date": "2026-12-08",
            "mode": "MOM",
            "symbol": "STK00",
            "side": "buy",
            "quantity": "10",
            "price_hint": "100.0",
            "status": "SUBMITTED",
            "order_id": oid,
        }],
    )
    t0 = datetime(2026, 12, 26, 16, 0, 0, tzinfo=timezone.utc)

    # 1. complete=False from get_all_orders_complete() -> fail closed
    class _IncompleteBroker(_MockBroker):
        def get_all_orders_complete(self, page_size=500, max_pages=20):
            return {"orders": [], "complete": False}

    b_inc = _IncompleteBroker(positions={"STK00": 10.0})
    e_inc = _MockExecutor(b_inc)
    with pytest.raises(RuntimeError, match="complete=True"):
        mod.run_cycle(
            skip_fundamentals=True, broker=b_inc, executor=e_inc,
            closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
        )
    assert e_inc.submitted == []
    assert mod._load_state()["rebalance_baseline_positions"] is None

    # 2. Legacy adapter lacking get_all_orders_complete() (even with empty/short/full get_recent_orders) -> fail closed
    class _LegacyOnlyBroker:
        def __init__(self, orders):
            self.base_url = "https://paper-api.alpaca.markets"
            self._orders = list(orders)

        def is_connected(self):
            return True

        def get_account_details(self):
            return {"equity": 100_000.0, "cash": 100_000.0}

        def get_positions(self):
            return {"STK00": 10.0}

        def get_open_orders(self):
            return []

        def get_recent_orders(self, limit=500):
            return list(self._orders)

    short_list = [{"id": "s-1", "client_order_id": "s-1", "symbol": "STK00", "side": "BUY",
                   "qty": 10, "filled_qty": 10, "filled_avg_price": 100.0, "status": "FILLED",
                   "submitted_at": "2026-12-08T01:57:00Z"}]
    full_page = [
        {"id": f"unpag-{i}", "client_order_id": f"unpag-{i}", "symbol": "SPY", "side": "BUY",
         "qty": 1, "filled_qty": 0, "filled_avg_price": 0.0, "status": "CANCELED",
         "submitted_at": "2026-12-20T00:00:00Z"}
        for i in range(500)
    ]
    for legacy_orders in ([], short_list, full_page):
        legacy_broker = _LegacyOnlyBroker(legacy_orders)
        with pytest.raises(RuntimeError, match="unverified get_recent_orders\\(\\) fallback is disabled"):
            mod._fetch_orders_complete(legacy_broker)
        executor = _MockExecutor(legacy_broker)
        with pytest.raises(RuntimeError, match="unverified get_recent_orders\\(\\) fallback is disabled"):
            mod.run_cycle(
                skip_fundamentals=True, broker=legacy_broker, executor=executor,
                closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
            )
        assert executor.submitted == []
        assert mod._load_state()["rebalance_baseline_positions"] is None


def test_mock_and_unauthenticated_broker_cannot_establish_complete_history(tmp_path, monkeypatch):
    """
    Missing API key or api_key='mock' MUST NEVER return complete=True or allow
    _fetch_orders_complete() / legacy migration to establish a baseline.
    """
    import pytest
    from datetime import datetime, timezone
    from trading_system.app.broker.alpaca import AlpacaBrokerAdapter
    from trading_system.app.common.interfaces import BrokerConnectionError

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()

    for bad_key in ("", "mock"):
        adapter = AlpacaBrokerAdapter(api_key=bad_key, api_secret="secret")
        with pytest.raises(BrokerConnectionError, match="mock or unauthenticated"):
            adapter.get_all_orders_complete()
        with pytest.raises(RuntimeError, match="mock or unauthenticated"):
            mod._fetch_orders_complete(adapter)

    # Response missing positive authenticated=True proof, or explicitly mock/false/malformed MUST be rejected
    class _MockFlagBroker(_MockBroker):
        def __init__(self, payload):
            super().__init__()
            self._payload = payload

        def get_all_orders_complete(self, page_size=500, max_pages=20):
            return self._payload

    for bad_resp in (
        {"orders": [], "complete": True},  # missing authenticated field
        {"orders": [], "complete": True, "authenticated": False},
        {"orders": [], "complete": True, "authenticated": None},
        {"orders": [], "complete": True, "authenticated": "yes"},
        {"orders": [], "complete": True, "authenticated": 1},
        {"orders": [], "complete": True, "authenticated": True, "mock": True},
        {"orders": [], "complete": True, "mock": True},
        {"orders": [], "complete": False, "authenticated": True},
        {"orders": "not-a-list", "complete": True, "authenticated": True},
        ["not-a-dict"],
    ):
        with pytest.raises(RuntimeError):
            mod._fetch_orders_complete(_MockFlagBroker(bad_resp))

    # Positive proof with both complete=True and authenticated=True (no mock marker) is accepted
    assert mod._fetch_orders_complete(
        _MockFlagBroker({"orders": [], "complete": True, "authenticated": True})
    ) == []

    # Legacy migration refuses unverified {"orders": [], "complete": True} (no authenticated=True)
    _write_legacy_state_and_trades(tmp_path, trade_rows=[])
    with pytest.raises(RuntimeError, match="authenticated=True"):
        mod.bootstrap_legacy_state(
            mod._load_state(),
            _MockFlagBroker({"orders": [], "complete": True}),
            {},
            str(tmp_path / "trades.csv"),
            datetime(2026, 12, 26, 16, 0, 0, tzinfo=timezone.utc),
        )
    assert mod._load_state()["rebalance_baseline_positions"] is None

    # Legacy migration using unauthenticated/mock AlpacaBrokerAdapter fails closed with no baseline
    unauth_adapter = AlpacaBrokerAdapter(api_key="mock", api_secret="mock")
    with pytest.raises(RuntimeError, match="mock or unauthenticated"):
        mod.bootstrap_legacy_state(
            mod._load_state(),
            unauth_adapter,
            {},
            str(tmp_path / "trades.csv"),
            datetime(2026, 12, 26, 16, 0, 0, tzinfo=timezone.utc),
        )
    assert mod._load_state()["rebalance_baseline_positions"] is None


def test_broker_status_query_failure_submits_zero_orders(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    import pytest

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    broker = _MockBroker()
    broker.fail_status_lookup = True
    executor = _MockExecutor(broker)
    t0 = datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc)

    with pytest.raises(RuntimeError, match="503"):
        mod.run_cycle(
            skip_fundamentals=True, broker=broker, executor=executor,
            closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
        )
    assert executor.submitted == []


def test_repeated_execution_after_completed_rebalance_submits_zero_orders(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels()
    t0 = datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc)

    mom_ranked, _, _ = mod.compute_qc_long6_rankings(closes, vols, quality_meta=None)
    selected = mod.select_with_buffer(mom_ranked, [])
    prices = {s: float(closes[s].dropna().iloc[-1]) for s in selected}

    # Build an already-settled portfolio matching target weights (10% equity per name, minimal cash)
    equity = 100_000.0
    target_val = equity * 0.095
    positions = {s: round(target_val / prices[s], 0) for s in selected}
    invested = sum(positions[s] * prices[s] for s in selected)
    cash = equity - invested

    broker = _MockBroker(positions=positions, cash=cash, equity=equity)
    executor = _MockExecutor(broker)

    # Cycle 1: ranks and sees portfolio already at target -> completes rebalance
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    st1 = mod._load_state()
    assert st1["rebal_pending"] is False
    assert executor.submitted == []

    # Cycle 2 (repeated run on same month/rebalance): ZERO orders submitted, stays completed
    t1 = datetime(2026, 12, 26, 16, 0, 0, tzinfo=timezone.utc)
    mod.run_cycle(
        skip_fundamentals=True, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t1,
    )
    st2 = mod._load_state()
    assert st2["rebal_pending"] is False
    assert executor.submitted == []


def _make_valid_fundamentals(tickers, count=None):
    selected = tickers if count is None else tickers[:count]
    return {
        sym: {"roe": 0.25, "gm": 0.50, "de": 0.40, "mcap": 50_000_000_000.0}
        for sym in selected
    }


def test_fundamentals_gate_fewer_than_20_blocks_orders_and_persists_reason(tmp_path, monkeypatch):
    from datetime import datetime, timezone
    import pytest

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels(n_tickers=25)
    broker = _MockBroker()
    executor = _MockExecutor(broker)
    t0 = datetime(2026, 12, 26, 16, 0, 0, tzinfo=timezone.utc)

    # Price panel succeeds with 25 tickers, but only 19 valid fundamentals records are returned
    monkeypatch.setattr(mod, "fetch_yfinance_quality", lambda cands, cached: _make_valid_fundamentals(tickers, 19))
    with pytest.raises(RuntimeError, match="INSUFFICIENT_VALID_FUNDAMENTALS"):
        mod.run_cycle(
            skip_fundamentals=False, broker=broker, executor=executor,
            closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
        )
    assert executor.submitted == []
    st = mod._load_state()
    assert st["rebal_pending"] is True
    assert st["last_rebal_ym"] is None
    assert st["last_fundamentals_gate_failure"]["valid_count"] == 19
    assert st["last_fundamentals_gate_failure"]["required_count"] == 20


def test_fundamentals_gate_exactly_20_passes_and_preserves_ranking(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels(n_tickers=25)
    broker = _MockBroker()
    executor = _MockExecutor(broker)
    t0 = datetime(2026, 12, 26, 16, 0, 0, tzinfo=timezone.utc)

    valid_20 = _make_valid_fundamentals(tickers, 20)
    monkeypatch.setattr(mod, "fetch_yfinance_quality", lambda cands, cached: valid_20)
    res = mod.run_cycle(
        skip_fundamentals=False, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    st = mod._load_state()
    assert st["last_fundamentals_gate_failure"] is None
    assert st["last_rebal_ym"] == "2026-12"
    assert len(st["fundamentals_cache"]) == 20
    assert res["status"] == "EXECUTED"
    assert executor.submitted


def test_fundamentals_validation_rejects_missing_nan_inf_negative_and_bool(tmp_path, monkeypatch):
    import pytest
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels(n_tickers=25)
    broker = _MockBroker()
    executor = _MockExecutor(broker)
    t0 = datetime(2026, 12, 26, 16, 0, 0, tzinfo=timezone.utc)

    bad_records = {
        "MISS_ROE": {"gm": 0.5, "de": 0.4, "mcap": 20e9},
        "MISS_GM": {"roe": 0.2, "de": 0.4, "mcap": 20e9},
        "MISS_DE": {"roe": 0.2, "gm": 0.5, "mcap": 20e9},
        "MISS_MCAP": {"roe": 0.2, "gm": 0.5, "de": 0.4},
        "NAN_ROE": {"roe": float("nan"), "gm": 0.5, "de": 0.4, "mcap": 20e9},
        "INF_GM": {"roe": 0.2, "gm": float("inf"), "de": 0.4, "mcap": 20e9},
        "NINF_DE": {"roe": 0.2, "gm": 0.5, "de": float("-inf"), "mcap": 20e9},
        "NEG_MCAP": {"roe": 0.2, "gm": 0.5, "de": 0.4, "mcap": -1.0},
        "NEG_DE": {"roe": 0.2, "gm": 0.5, "de": -0.1, "mcap": 20e9},
        "BOOL_ROE": {"roe": True, "gm": 0.5, "de": 0.4, "mcap": 20e9},
    }
    for sym, rec in bad_records.items():
        assert mod._validate_fundamental_record(sym, rec) is None

    # 19 valid + malformed records -> still < 20 valid -> MUST fail closed with zero orders
    mixed = {**_make_valid_fundamentals(tickers, 19), **bad_records}
    monkeypatch.setattr(mod, "fetch_yfinance_quality", lambda cands, cached: mixed)
    with pytest.raises(RuntimeError, match="INSUFFICIENT_VALID_FUNDAMENTALS"):
        mod.run_cycle(
            skip_fundamentals=False, broker=broker, executor=executor,
            closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
        )
    assert executor.submitted == []
    assert len(mod._load_state()["fundamentals_cache"]) == 19


def test_fundamentals_yahoo_failure_and_cached_recovery_retry(tmp_path, monkeypatch):
    import pytest
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels(n_tickers=25)
    t0 = datetime(2026, 12, 26, 16, 0, 0, tzinfo=timezone.utc)

    # 1. Yahoo request raises for every ticker -> 0 valid records -> fail closed, zero orders
    class _FailingTicker:
        def __init__(self, sym):
            self.sym = sym

        @property
        def info(self):
            raise RuntimeError("Yahoo 429 rate limit")

    monkeypatch.setattr(mod.yf, "Ticker", _FailingTicker)
    broker1 = _MockBroker()
    exec1 = _MockExecutor(broker1)
    with pytest.raises(RuntimeError, match="INSUFFICIENT_VALID_FUNDAMENTALS"):
        mod.run_cycle(
            skip_fundamentals=False, broker=broker1, executor=exec1,
            closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
        )
    assert exec1.submitted == []
    assert mod._load_state()["last_fundamentals_gate_failure"]["valid_count"] == 0

    # 2. Retry with valid cached fundamentals (>= 20) in same month -> clears failure and proceeds
    st = mod._load_state()
    st["fundamentals_ym"] = "2026-12"
    st["fundamentals_cache"] = _make_valid_fundamentals(tickers, 20)
    mod._save_state(st)

    broker2 = _MockBroker()
    exec2 = _MockExecutor(broker2)
    res = mod.run_cycle(
        skip_fundamentals=False, broker=broker2, executor=exec2,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2026, 12, 26, 17, 0, 0, tzinfo=timezone.utc),
    )
    st_after = mod._load_state()
    assert st_after["last_fundamentals_gate_failure"] is None
    assert st_after["last_rebal_ym"] == "2026-12"
    assert res["status"] == "EXECUTED"
    assert exec2.submitted


def test_fundamentals_unrelated_cached_tickers_rejected(tmp_path, monkeypatch):
    import pytest
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels(n_tickers=25)
    t0 = datetime(2026, 12, 26, 16, 0, 0, tzinfo=timezone.utc)

    unrelated = {
        f"UNREL_{i:02d}": {"roe": 0.25, "gm": 0.50, "de": 0.40, "mcap": 50e9}
        for i in range(25)
    }
    # 1. fetch_yfinance_quality excludes unrelated cached tickers
    class _EmptyTicker:
        def __init__(self, sym):
            self.sym = sym
        @property
        def info(self):
            return {}

    monkeypatch.setattr(mod.yf, "Ticker", _EmptyTicker)
    assert mod.fetch_yfinance_quality(tickers, unrelated) == {}

    # 2. Even if fetch_yfinance_quality is monkeypatched to return 20 unrelated tickers, run_cycle rejects
    monkeypatch.setattr(mod, "fetch_yfinance_quality", lambda cands, cached: unrelated)
    broker = _MockBroker()
    executor = _MockExecutor(broker)
    with pytest.raises(RuntimeError, match="INSUFFICIENT_VALID_FUNDAMENTALS"):
        mod.run_cycle(
            skip_fundamentals=False, broker=broker, executor=executor,
            closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
        )
    assert executor.submitted == []
    assert mod._load_state()["fundamentals_cache"] == {}
    assert mod._load_state()["rebal_pending"] is True


def test_fundamentals_mixed_cached_and_newly_fetched_records(tmp_path, monkeypatch):
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels(n_tickers=25)
    t0 = datetime(2026, 12, 26, 16, 0, 0, tzinfo=timezone.utc)

    cached_10 = _make_valid_fundamentals(tickers, 10)
    fetched_syms = []

    class _GoodTicker:
        def __init__(self, sym):
            self.sym = sym
        @property
        def info(self):
            fetched_syms.append(self.sym)
            return {
                "returnOnEquity": 0.25,
                "grossMargins": 0.50,
                "debtToEquity": 40.0,
                "marketCap": 50_000_000_000.0,
            }

    monkeypatch.setattr(mod.yf, "Ticker", _GoodTicker)
    st = {
        "schema_version": 2,
        "migration_status": "NOT_REQUIRED",
        "strategy_id": "QC_US_LONG6_ALPACA_PAPER",
        "last_rebal_ym": "2026-11",
        "last_session_date": "2026-11-30",
        "risk_off": False,
        "rebal_pending": False,
        "active_rebalance_id": None,
        "order_intents": {},
        "rebalance_baseline_id": None,
        "rebalance_baseline_positions": {},
        "mom_ranked": [],
        "lowvol_ranked": [],
        "fundamentals_ym": "2026-12",
        "fundamentals_cache": cached_10,
        "hwm": 100_000.0,
    }
    mod._save_state(st)

    broker = _MockBroker()
    executor = _MockExecutor(broker)
    res = mod.run_cycle(
        skip_fundamentals=False, broker=broker, executor=executor,
        closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
    )
    assert res["status"] == "EXECUTED"
    assert executor.submitted
    # Cached 10 tickers must NOT have been re-fetched
    for sym in cached_10:
        assert sym not in fetched_syms
    assert len(mod._load_state()["fundamentals_cache"]) >= 20


def test_fundamentals_failed_fresh_gate_clears_stale_rankings_and_blocks_restart(tmp_path, monkeypatch):
    import pytest
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels(n_tickers=25)

    # Seed state with stale prior-month rankings
    stale_state = {
        "schema_version": 2,
        "migration_status": "NOT_REQUIRED",
        "strategy_id": "QC_US_LONG6_ALPACA_PAPER",
        "last_rebal_ym": "2026-11",
        "last_session_date": "2026-11-30",
        "risk_off": False,
        "rebal_pending": False,
        "active_rebalance_id": "2026-11-MOM",
        "order_intents": {},
        "rebalance_baseline_id": "2026-11-MOM",
        "rebalance_baseline_positions": {},
        "mom_ranked": tickers[:15],
        "lowvol_ranked": tickers[:15],
        "fundamentals_ym": "2026-11",
        "fundamentals_cache": {},
        "hwm": 100_000.0,
    }
    mod._save_state(stale_state)

    monkeypatch.setattr(mod, "fetch_yfinance_quality", lambda cands, cached: _make_valid_fundamentals(tickers, 5))
    b1 = _MockBroker()
    e1 = _MockExecutor(b1)
    with pytest.raises(RuntimeError, match="INSUFFICIENT_VALID_FUNDAMENTALS"):
        mod.run_cycle(
            skip_fundamentals=False, broker=b1, executor=e1,
            closes_override=closes, vols_override=vols, universe_override=tickers,
            now_utc_override=datetime(2026, 12, 26, 16, 0, 0, tzinfo=timezone.utc),
        )
    assert e1.submitted == []
    st_failed = mod._load_state()
    assert st_failed["mom_ranked"] == []
    assert st_failed["lowvol_ranked"] == []
    assert st_failed["rebal_pending"] is True

    # Simulate restart with fresh broker/executor while fundamentals are still insufficient
    b2 = _MockBroker()
    e2 = _MockExecutor(b2)
    with pytest.raises(RuntimeError, match="INSUFFICIENT_VALID_FUNDAMENTALS"):
        mod.run_cycle(
            skip_fundamentals=False, broker=b2, executor=e2,
            closes_override=closes, vols_override=vols, universe_override=tickers,
            now_utc_override=datetime(2026, 12, 26, 17, 0, 0, tzinfo=timezone.utc),
        )
    assert e2.submitted == []
    assert mod._load_state()["mom_ranked"] == []


def test_cli_cannot_bypass_fundamentals_gate(monkeypatch):
    import sys
    import pytest
    import trading_system.scripts.run_us_qc_long6_alpaca as mod

    monkeypatch.setattr(sys, "argv", ["run_us_qc_long6_alpaca.py", "--skip-fundamentals"])
    with pytest.raises(SystemExit) as exc:
        mod.main()
    assert exc.value.code == 2


def test_empty_fresh_rankings_after_passing_fundamentals_clear_stale_and_block(tmp_path, monkeypatch):
    """
    Seed old rankings, pass the >=20 valid fundamentals gate, but make ALL records
    fail strategy eligibility (e.g. mcap <= 10B, high debt/equity). Old rankings
    MUST be cleared, zero orders submitted, rebal_pending kept True, and last_rebal_ym
    NOT updated to the current month.
    """
    import pytest
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels(n_tickers=25)
    t0 = datetime(2026, 12, 26, 16, 0, 0, tzinfo=timezone.utc)

    stale_state = {
        "schema_version": 2,
        "migration_status": "NOT_REQUIRED",
        "strategy_id": "QC_US_LONG6_ALPACA_PAPER",
        "last_rebal_ym": "2026-11",
        "last_session_date": "2026-11-30",
        "risk_off": False,
        "rebal_pending": False,
        "active_rebalance_id": "2026-11-MOM",
        "order_intents": {},
        "rebalance_baseline_id": "2026-11-MOM",
        "rebalance_baseline_positions": {},
        "mom_ranked": tickers[:10],
        "lowvol_ranked": tickers[:10],
        "fundamentals_ym": "2026-11",
        "fundamentals_cache": {},
        "hwm": 100_000.0,
    }
    mod._save_state(stale_state)

    # 25 valid finite records that all FAIL strategy eligibility (mcap=1B < 10B, de=5.0)
    ineligible_25 = {
        sym: {"roe": -0.10, "gm": 0.05, "de": 5.0, "mcap": 1_000_000_000.0}
        for sym in tickers
    }
    monkeypatch.setattr(mod, "fetch_yfinance_quality", lambda cands, cached: ineligible_25)
    broker = _MockBroker()
    executor = _MockExecutor(broker)
    with pytest.raises(RuntimeError, match="EMPTY_FRESH_RANKING"):
        mod.run_cycle(
            skip_fundamentals=False, broker=broker, executor=executor,
            closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
        )
    assert executor.submitted == []
    st = mod._load_state()
    assert st["mom_ranked"] == []
    assert st["lowvol_ranked"] == []
    assert st["rebal_pending"] is True
    assert st["last_rebal_ym"] == "2026-11"
    assert st["last_ranking_gate_failure"]["mode"] == "MOM"


def test_empty_fresh_risk_on_mom_ranking_restart_and_recovery(tmp_path, monkeypatch):
    import pytest
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels(n_tickers=25)
    t0 = datetime(2026, 12, 26, 16, 0, 0, tzinfo=timezone.utc)

    mod._save_state({
        "schema_version": 2,
        "migration_status": "NOT_REQUIRED",
        "strategy_id": "QC_US_LONG6_ALPACA_PAPER",
        "last_rebal_ym": "2026-11",
        "last_session_date": "2026-11-30",
        "risk_off": False,
        "rebal_pending": False,
        "active_rebalance_id": "2026-11-MOM",
        "order_intents": {},
        "rebalance_baseline_id": "2026-11-MOM",
        "rebalance_baseline_positions": {},
        "mom_ranked": tickers[:10],
        "lowvol_ranked": tickers[:10],
        "fundamentals_ym": "2026-12",
        "fundamentals_cache": _make_valid_fundamentals(tickers, 25),
        "hwm": 100_000.0,
    })

    real_rank = mod.compute_qc_long6_rankings

    def _empty_mom(c, v, quality_meta=None):
        if quality_meta is None:
            return real_rank(c, v, quality_meta=None)
        return [], tickers[:5], tickers

    monkeypatch.setattr(mod, "fetch_yfinance_quality", lambda cands, cached: _make_valid_fundamentals(tickers, 25))
    monkeypatch.setattr(mod, "compute_qc_long6_rankings", _empty_mom)

    b1 = _MockBroker()
    e1 = _MockExecutor(b1)
    with pytest.raises(RuntimeError, match="EMPTY_FRESH_RANKING.*MOM"):
        mod.run_cycle(
            skip_fundamentals=False, broker=b1, executor=e1,
            closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
        )
    assert e1.submitted == []
    st1 = mod._load_state()
    assert st1["mom_ranked"] == []
    assert st1["rebal_pending"] is True
    assert st1["last_rebal_ym"] == "2026-11"
    assert st1["last_ranking_gate_failure"]["mode"] == "MOM"

    # Restart while still returning empty MOM -> stays blocked with zero orders
    b2 = _MockBroker()
    e2 = _MockExecutor(b2)
    with pytest.raises(RuntimeError, match="EMPTY_FRESH_RANKING.*MOM"):
        mod.run_cycle(
            skip_fundamentals=False, broker=b2, executor=e2,
            closes_override=closes, vols_override=vols, universe_override=tickers,
            now_utc_override=datetime(2026, 12, 26, 17, 0, 0, tzinfo=timezone.utc),
        )
    assert e2.submitted == []

    # Subsequent valid fresh ranking recovers normally
    monkeypatch.setattr(mod, "compute_qc_long6_rankings", real_rank)
    b3 = _MockBroker()
    e3 = _MockExecutor(b3)
    res = mod.run_cycle(
        skip_fundamentals=False, broker=b3, executor=e3,
        closes_override=closes, vols_override=vols, universe_override=tickers,
        now_utc_override=datetime(2026, 12, 26, 18, 0, 0, tzinfo=timezone.utc),
    )
    st3 = mod._load_state()
    assert st3["last_ranking_gate_failure"] is None
    assert st3["last_rebal_ym"] == "2026-12"
    assert res["status"] == "EXECUTED"
    assert e3.submitted


def test_empty_fresh_risk_off_lowvol_ranking_never_falls_back_to_mom(tmp_path, monkeypatch):
    import pytest
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels(n_tickers=25)
    # Force SPY regime into RISK_OFF
    closes = closes.copy()
    closes["SPY"] = closes["SPY"].copy()
    closes.iloc[-15:, closes.columns.get_loc("SPY")] = 200.0
    t0 = datetime(2026, 12, 26, 16, 0, 0, tzinfo=timezone.utc)

    mod._save_state({
        "schema_version": 2,
        "migration_status": "NOT_REQUIRED",
        "strategy_id": "QC_US_LONG6_ALPACA_PAPER",
        "last_rebal_ym": "2026-11",
        "last_session_date": "2026-11-30",
        "risk_off": True,
        "rebal_pending": False,
        "active_rebalance_id": "2026-11-LV",
        "order_intents": {},
        "rebalance_baseline_id": "2026-11-LV",
        "rebalance_baseline_positions": {},
        "mom_ranked": tickers[:10],
        "lowvol_ranked": tickers[:10],
        "fundamentals_ym": "2026-12",
        "fundamentals_cache": _make_valid_fundamentals(tickers, 25),
        "hwm": 100_000.0,
    })

    real_rank = mod.compute_qc_long6_rankings

    def _empty_lv(c, v, quality_meta=None):
        if quality_meta is None:
            return real_rank(c, v, quality_meta=None)
        return tickers[:10], [], tickers  # MOM non-empty, LOWVOL empty!

    monkeypatch.setattr(mod, "fetch_yfinance_quality", lambda cands, cached: _make_valid_fundamentals(tickers, 25))
    monkeypatch.setattr(mod, "compute_qc_long6_rankings", _empty_lv)

    broker = _MockBroker()
    executor = _MockExecutor(broker)
    with pytest.raises(RuntimeError, match="EMPTY_FRESH_RANKING.*LOWVOL"):
        mod.run_cycle(
            skip_fundamentals=False, broker=broker, executor=executor,
            closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
        )
    assert executor.submitted == []
    st = mod._load_state()
    assert st["lowvol_ranked"] == []
    assert st["rebal_pending"] is True
    assert st["last_rebal_ym"] == "2026-11"
    assert st["last_ranking_gate_failure"]["mode"] == "LOWVOL"


def test_price_freshness_gate_fresh_stale_weekend_and_invalid_values():
    from datetime import datetime, timezone
    import trading_system.scripts.run_us_qc_long6_alpaca as mod

    # Normal Friday 2026-12-18 bar is fresh on Friday, Saturday, Sunday, and Monday (1 trading session),
    # and STALE on Tuesday (2 trading sessions).
    dates = pd.bdate_range(end="2026-12-18", periods=5, tz="UTC")
    closes = pd.DataFrame({"AAPL": [100.0, 101.0, 102.0, 103.0, 104.0]}, index=dates)

    for dt in (
        datetime(2026, 12, 18, 22, 0, tzinfo=timezone.utc),  # Fri (age 0)
        datetime(2026, 12, 19, 16, 0, tzinfo=timezone.utc),  # Sat (age 0)
        datetime(2026, 12, 20, 16, 0, tzinfo=timezone.utc),  # Sun (age 0)
        datetime(2026, 12, 21, 14, 0, tzinfo=timezone.utc),  # Mon (age 1)
    ):
        px, fails = mod.validate_fresh_prices(["AAPL"], closes, dt, max_staleness_sessions=1)
        assert fails == {}
        assert px["AAPL"] == 104.0

    # Tuesday (age 2 > 1) -> STALE
    px_stale, fails_stale = mod.validate_fresh_prices(
        ["AAPL"], closes, datetime(2026, 12, 22, 14, 0, tzinfo=timezone.utc), max_staleness_sessions=1
    )
    assert "AAPL" in fails_stale and "STALE_PRICE_DATE" in fails_stale["AAPL"]
    assert "AAPL" not in px_stale

    # Missing, NaN, inf, zero, negative, and future-dated prices rejected
    bad_df = pd.DataFrame({
        "NAN_SYM": [100.0, 101.0, 102.0, 103.0, float("nan")],
        "INF_SYM": [100.0, 101.0, 102.0, 103.0, float("inf")],
        "ZERO_SYM": [100.0, 101.0, 102.0, 103.0, 0.0],
        "NEG_SYM": [100.0, 101.0, 102.0, 103.0, -5.0],
    }, index=dates)
    now_ok = datetime(2026, 12, 18, 22, 0, tzinfo=timezone.utc)
    _, bad_fails = mod.validate_fresh_prices(
        ["MISSING_SYM", "NAN_SYM", "INF_SYM", "ZERO_SYM", "NEG_SYM"], bad_df, now_ok
    )
    assert set(bad_fails.keys()) == {"MISSING_SYM", "NAN_SYM", "INF_SYM", "ZERO_SYM", "NEG_SYM"}

    # Future bar date rejected
    fut_dates = pd.bdate_range(end="2026-12-30", periods=5, tz="UTC")
    fut_df = pd.DataFrame({"FUT": [100.0] * 5}, index=fut_dates)
    _, fut_fails = mod.validate_fresh_prices(["FUT"], fut_df, now_ok)
    assert "FUT" in fut_fails and "FUTURE_PRICE_DATE" in fut_fails["FUT"]


def test_missing_selected_and_held_prices_block_orders_and_persist_failure(tmp_path, monkeypatch):
    import pytest
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels(end_date="2026-12-24")
    t0 = datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc)

    # 1. Missing HELD ticker price MUST block all orders (never silently skip a holding!)
    broker_held = _MockBroker(positions={"OLD_MISSING": 50.0}, cash=50_000.0, equity=100_000.0)
    exec_held = _MockExecutor(broker_held)
    with pytest.raises(RuntimeError, match="PRICE_FRESHNESS_GATE_FAILED"):
        mod.run_cycle(
            skip_fundamentals=True, broker=broker_held, executor=exec_held,
            closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
        )
    assert exec_held.submitted == []
    st_held = mod._load_state()
    assert st_held["rebal_pending"] is True
    assert "OLD_MISSING" in st_held["last_price_gate_failure"]["failures"]

    # 2. Restart after price-gate failure stays blocked with zero orders when price is still missing
    broker_restart = _MockBroker(positions={"OLD_MISSING": 50.0}, cash=50_000.0, equity=100_000.0)
    exec_restart = _MockExecutor(broker_restart)
    with pytest.raises(RuntimeError, match="PRICE_FRESHNESS_GATE_FAILED"):
        mod.run_cycle(
            skip_fundamentals=True, broker=broker_restart, executor=exec_restart,
            closes_override=closes, vols_override=vols, universe_override=tickers,
            now_utc_override=datetime(2026, 12, 25, 17, 0, 0, tzinfo=timezone.utc),
        )
    assert exec_restart.submitted == []

    # 3. Missing SELECTED ticker price (stale > 1 session) blocks all orders
    sub_dir = tmp_path / "sel_stale"
    sub_dir.mkdir(exist_ok=True)
    mod = _patch_paths(monkeypatch, sub_dir)
    stale_closes = closes.copy()
    mom_ranked, _, _ = mod.compute_qc_long6_rankings(closes, vols, quality_meta=None)
    sel_sym = mom_ranked[0]
    stale_closes.iloc[-5:, stale_closes.columns.get_loc(sel_sym)] = float("nan")
    broker_sel = _MockBroker()
    exec_sel = _MockExecutor(broker_sel)
    with pytest.raises(RuntimeError, match="PRICE_FRESHNESS_GATE_FAILED"):
        mod.run_cycle(
            skip_fundamentals=True, broker=broker_sel, executor=exec_sel,
            closes_override=stale_closes, vols_override=vols, universe_override=tickers,
            now_utc_override=t0,
        )
    assert exec_sel.submitted == []
    assert sel_sym in mod._load_state()["last_price_gate_failure"]["failures"]


def test_concentration_gate_existing_breach_projected_buy_breach_and_reducing_sell(tmp_path, monkeypatch):
    import pytest
    from datetime import datetime, timezone
    import trading_system.scripts.run_us_qc_long6_alpaca as mod

    # 1. Existing position above 15% ceiling + BUY that would push higher -> BLOCKED
    res_buy_breach = mod.check_concentration_limits(
        positions={"AAPL": 100.0},
        prices={"AAPL": 100.0},
        equity=100_000.0,
        planned_orders=[{"symbol": "AAPL", "side": "buy", "quantity": 60}],  # 160*100/100k = 16% > 15%
        max_weight_pct=0.15,
    )
    assert res_buy_breach["ok"] is False
    assert "AAPL" in res_buy_breach["projected_breaches"]

    # 2. Existing position at 25% (breach) + SELL reducing exposure -> PERMITTED
    res_sell_reduce = mod.check_concentration_limits(
        positions={"AAPL": 250.0},
        prices={"AAPL": 100.0},
        equity=100_000.0,
        planned_orders=[{"symbol": "AAPL", "side": "sell", "quantity": 100}],
        max_weight_pct=0.15,
    )
    assert res_sell_reduce["ok"] is True
    assert "AAPL" in res_sell_reduce["existing_breaches"]

    # 3. Missing valuation data for held position or invalid equity -> BLOCKED (fail closed)
    res_missing_px = mod.check_concentration_limits(
        positions={"AAPL": 10.0},
        prices={},
        equity=100_000.0,
        planned_orders=[],
        max_weight_pct=0.15,
    )
    assert res_missing_px["ok"] is False
    assert "MISSING_VALUATION_PRICE_FOR_HELD" in res_missing_px["reason"]

    res_bad_eq = mod.check_concentration_limits(
        positions={"AAPL": 10.0},
        prices={"AAPL": 100.0},
        equity=0.0,
        planned_orders=[],
        max_weight_pct=0.15,
    )
    assert res_bad_eq["ok"] is False

    # 4. Price spike pushing existing position over ceiling: new BUY blocked if projected > 15%
    res_spike = mod.check_concentration_limits(
        positions={"AAPL": 100.0},
        prices={"AAPL": 140.0},  # 14% already from price rise
        equity=100_000.0,
        planned_orders=[{"symbol": "AAPL", "side": "buy", "quantity": 10}],  # 110*140/100k = 15.4% > 15%
        max_weight_pct=0.15,
    )
    assert res_spike["ok"] is False

    # 5. End-to-end run_cycle blocks orders when concentration gate fails and persists reason
    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels(end_date="2026-12-24")
    monkeypatch.setattr(mod, "MAX_POSITION_WEIGHT_PCT", 0.05)  # force ceiling below equal-weight 9.5% buy
    broker = _MockBroker()
    executor = _MockExecutor(broker)
    with pytest.raises(RuntimeError, match="CONCENTRATION_GATE_FAILED"):
        mod.run_cycle(
            skip_fundamentals=True, broker=broker, executor=executor,
            closes_override=closes, vols_override=vols, universe_override=tickers,
            now_utc_override=datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc),
        )
    assert executor.submitted == []
    st = mod._load_state()
    assert st["rebal_pending"] is True
    assert st["last_concentration_gate_failure"] is not None


def test_xnys_holidays_non_session_dates_and_session_boundaries():
    from datetime import date, datetime, timezone
    import trading_system.scripts.run_us_qc_long6_alpaca as mod

    # Major 2026 XNYS holidays
    assert mod.is_xnys_session(date(2026, 12, 25)) is False  # Christmas (Fri)
    assert mod.is_xnys_session(date(2026, 11, 26)) is False  # Thanksgiving (Thu)
    assert mod.is_xnys_session(date(2026, 7, 3)) is False    # July 4 observed (Fri; July 4 is Sat)
    assert mod.is_xnys_session(date(2026, 7, 4)) is False    # Saturday
    assert mod.is_xnys_session(date(2026, 12, 26)) is False  # Saturday
    assert mod.is_xnys_session(date(2026, 12, 24)) is True   # Normal session (Thu)
    assert mod.is_xnys_session(date(2026, 12, 28)) is True   # Normal session (Mon)

    # Christmas: Thu Dec 24 bar is fresh on Fri Dec 25, Sat Dec 26, Sun Dec 27, Mon Dec 28 (age=1); stale Tue Dec 29 (age=2)
    xmas_df = pd.DataFrame({"AAPL": [100.0]}, index=pd.DatetimeIndex(["2026-12-24"], tz="UTC"))
    for dt in (
        datetime(2026, 12, 24, 22, 0, tzinfo=timezone.utc),
        datetime(2026, 12, 25, 16, 0, tzinfo=timezone.utc),
        datetime(2026, 12, 26, 16, 0, tzinfo=timezone.utc),
        datetime(2026, 12, 28, 14, 0, tzinfo=timezone.utc),
    ):
        _, fails = mod.validate_fresh_prices(["AAPL"], xmas_df, dt, max_staleness_sessions=1)
        assert fails == {}
    _, xmas_stale = mod.validate_fresh_prices(
        ["AAPL"], xmas_df, datetime(2026, 12, 29, 14, 0, tzinfo=timezone.utc), max_staleness_sessions=1
    )
    assert "STALE_PRICE_DATE" in xmas_stale["AAPL"]

    # Thanksgiving: Wed Nov 25 bar is fresh on Fri Nov 27 (age=1; Thu Nov 26 skipped); stale Mon Nov 30 (age=2)
    tg_df = pd.DataFrame({"AAPL": [100.0]}, index=pd.DatetimeIndex(["2026-11-25"], tz="UTC"))
    assert mod.validate_fresh_prices(["AAPL"], tg_df, datetime(2026, 11, 27, 16, 0, tzinfo=timezone.utc))[1] == {}
    assert "STALE_PRICE_DATE" in mod.validate_fresh_prices(
        ["AAPL"], tg_df, datetime(2026, 11, 30, 16, 0, tzinfo=timezone.utc)
    )[1]["AAPL"]

    # July 4th (observed Fri Jul 3, 2026): Thu Jul 2 bar is fresh on Mon Jul 6 (age=1); stale Tue Jul 7 (age=2)
    j4_df = pd.DataFrame({"AAPL": [100.0]}, index=pd.DatetimeIndex(["2026-07-02"], tz="UTC"))
    assert mod.validate_fresh_prices(["AAPL"], j4_df, datetime(2026, 7, 6, 16, 0, tzinfo=timezone.utc))[1] == {}
    assert "STALE_PRICE_DATE" in mod.validate_fresh_prices(
        ["AAPL"], j4_df, datetime(2026, 7, 7, 16, 0, tzinfo=timezone.utc)
    )[1]["AAPL"]

    # Non-session bar dates (holiday / weekend) MUST be rejected
    for non_session_str in ("2026-12-25", "2026-11-26", "2026-07-03", "2026-12-26"):
        ns_df = pd.DataFrame({"AAPL": [100.0]}, index=pd.DatetimeIndex([non_session_str], tz="UTC"))
        _, ns_fails = mod.validate_fresh_prices(["AAPL"], ns_df, datetime(2026, 12, 28, 16, 0, tzinfo=timezone.utc))
        assert "NON_SESSION_PRICE_DATE" in ns_fails["AAPL"]


def test_concentration_strict_breach_blocking_invalid_quantities_and_spy(tmp_path, monkeypatch):
    import pytest
    from datetime import datetime, timezone
    import trading_system.scripts.run_us_qc_long6_alpaca as mod

    # 1. Existing breach with NO planned orders -> fail closed
    r_idle = mod.check_concentration_limits(
        positions={"AAPL": 200.0},
        prices={"AAPL": 100.0},
        equity=100_000.0,
        planned_orders=[],
        max_weight_pct=0.15,
    )
    assert r_idle["ok"] is False
    assert "ACTIVE_CONCENTRATION_BREACH" in r_idle["reason"]

    # 2. Existing breach + BUY in a DIFFERENT symbol -> fail closed
    r_diff_buy = mod.check_concentration_limits(
        positions={"AAPL": 200.0},
        prices={"AAPL": 100.0, "MSFT": 100.0},
        equity=100_000.0,
        planned_orders=[{"symbol": "MSFT", "side": "buy", "quantity": 10}],
        max_weight_pct=0.15,
    )
    assert r_diff_buy["ok"] is False
    assert "BUY_BLOCKED_BY_ACTIVE_CONCENTRATION_BREACH" in r_diff_buy["reason"]

    # 3. Existing breach + SELL reducing a NON-breached symbol -> fail closed
    r_wrong_sell = mod.check_concentration_limits(
        positions={"AAPL": 200.0, "MSFT": 50.0},
        prices={"AAPL": 100.0, "MSFT": 100.0},
        equity=100_000.0,
        planned_orders=[{"symbol": "MSFT", "side": "sell", "quantity": 10}],
        max_weight_pct=0.15,
    )
    assert r_wrong_sell["ok"] is False
    assert "SELL_DOES_NOT_REDUCE_ACTIVE_BREACH" in r_wrong_sell["reason"]

    # 4. Existing breach + SELL strictly reducing breached position -> PERMITTED
    r_ok_sell = mod.check_concentration_limits(
        positions={"AAPL": 200.0},
        prices={"AAPL": 100.0},
        equity=100_000.0,
        planned_orders=[{"symbol": "AAPL", "side": "sell", "quantity": 50}],
        max_weight_pct=0.15,
    )
    assert r_ok_sell["ok"] is True

    # 5. NaN, ±inf, negative/short, bool, and malformed broker quantities -> fail closed
    for bad_q in (float("nan"), float("inf"), float("-inf"), -10.0, True, "bad"):
        r_bad = mod.check_concentration_limits(
            positions={"AAPL": bad_q},
            prices={"AAPL": 100.0},
            equity=100_000.0,
            planned_orders=[],
            max_weight_pct=0.15,
        )
        assert r_bad["ok"] is False

    # 6. Nonzero SPY position -> explicitly rejected (both in helper and end-to-end run_cycle + restart)
    r_spy = mod.check_concentration_limits(
        positions={"SPY": 5.0},
        prices={"SPY": 500.0},
        equity=100_000.0,
        planned_orders=[],
        max_weight_pct=0.15,
    )
    assert r_spy["ok"] is False
    assert "UNEXPECTED_SPY_POSITION" in r_spy["reason"]

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels(end_date="2026-12-24")
    t0 = datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc)
    for dt in (t0, datetime(2026, 12, 25, 17, 0, 0, tzinfo=timezone.utc)):
        spy_broker = _MockBroker(positions={"SPY": 5.0}, cash=97_500.0, equity=100_000.0)
        spy_exec = _MockExecutor(spy_broker)
        with pytest.raises(RuntimeError, match="UNEXPECTED_SPY_POSITION"):
            mod.run_cycle(
                skip_fundamentals=True, broker=spy_broker, executor=spy_exec,
                closes_override=closes, vols_override=vols, universe_override=tickers, now_utc_override=dt,
            )
        assert spy_exec.submitted == []
        assert mod._load_state()["rebal_pending"] is True


def test_concentration_aggregates_orders_by_normalized_symbol():
    import trading_system.scripts.run_us_qc_long6_alpaca as mod

    # 1. Two individually acceptable BUY orders (8% + 8% = 16% > 15%) -> REJECTED
    r_two_buys = mod.check_concentration_limits(
        positions={},
        prices={"AAPL": 100.0},
        equity=100_000.0,
        planned_orders=[
            {"symbol": "AAPL", "side": "buy", "quantity": 80},
            {"symbol": "AAPL", "side": "buy", "quantity": 80},
        ],
        max_weight_pct=0.15,
    )
    assert r_two_buys["ok"] is False
    assert "AAPL" in r_two_buys["projected_breaches"]
    assert r_two_buys["projected_breaches"]["AAPL"]["projected_weight"] == 0.16

    # 2. Duplicate symbols with different formatting (BRK.B + brk-b = 16% > 15%) -> REJECTED
    r_fmt_dup = mod.check_concentration_limits(
        positions={},
        prices={"BRK-B": 100.0},
        equity=100_000.0,
        planned_orders=[
            {"symbol": "BRK.B", "side": "buy", "quantity": 80},
            {"symbol": "brk-b", "side": "buy", "quantity": 80},
        ],
        max_weight_pct=0.15,
    )
    assert r_fmt_dup["ok"] is False
    assert "BRK-B" in r_fmt_dup["projected_breaches"]

    # 3. Multiple SELL orders whose aggregate exceeds holding (60 + 60 = 120 > 100) -> REJECTED
    r_over_sell = mod.check_concentration_limits(
        positions={"AAPL": 100.0},
        prices={"AAPL": 100.0},
        equity=100_000.0,
        planned_orders=[
            {"symbol": "AAPL", "side": "sell", "quantity": 60},
            {"symbol": "AAPL", "side": "sell", "quantity": 60},
        ],
        max_weight_pct=0.15,
    )
    assert r_over_sell["ok"] is False
    assert "SELL_EXCEEDS_POSITION_FOR_CONCENTRATION" in r_over_sell["reason"]

    # 4. Multiple reducing SELL orders on a breached symbol (250 - 50 - 50 = 150 >= 0) -> PERMITTED
    r_valid_sells = mod.check_concentration_limits(
        positions={"AAPL": 250.0},
        prices={"AAPL": 100.0},
        equity=100_000.0,
        planned_orders=[
            {"symbol": "AAPL", "side": "sell", "quantity": 50},
            {"symbol": "AAPL", "side": "sell", "quantity": 50},
        ],
        max_weight_pct=0.15,
    )
    assert r_valid_sells["ok"] is True

    # 5. Mixed BUY/SELL orders for the same normalized symbol -> REJECTED as contradictory
    r_mixed = mod.check_concentration_limits(
        positions={"BRK-B": 50.0},
        prices={"BRK-B": 100.0},
        equity=100_000.0,
        planned_orders=[
            {"symbol": "BRK.B", "side": "buy", "quantity": 10},
            {"symbol": "brk-b", "side": "sell", "quantity": 10},
        ],
        max_weight_pct=0.15,
    )
    assert r_mixed["ok"] is False
    assert "CONTRADICTORY_BUY_AND_SELL_ORDERS" in r_mixed["reason"]

    # 6. Malformed order entry -> REJECTED
    r_malformed = mod.check_concentration_limits(
        positions={},
        prices={"AAPL": 100.0},
        equity=100_000.0,
        planned_orders=["not-a-dict"],
        max_weight_pct=0.15,
    )
    assert r_malformed["ok"] is False


def test_exchange_calendars_xnys_good_friday_and_exceptional_closure():
    from datetime import date
    import trading_system.scripts.run_us_qc_long6_alpaca as mod

    # Official exchange-calendars XNYS closures including Good Friday & exceptional closure
    assert mod.is_xnys_session(date(2026, 4, 3)) is False   # Good Friday 2026
    assert mod.is_xnys_session(date(2025, 1, 9)) is False   # Jimmy Carter National Day of Mourning (exceptional closure)
    assert mod.is_xnys_session(date(2026, 12, 25)) is False # Christmas 2026
    assert mod.is_xnys_session(date(2026, 11, 26)) is False # Thanksgiving 2026
    assert mod.is_xnys_session(date(2026, 7, 3)) is False   # July 4th observed 2026
    assert mod.is_xnys_session(date(2026, 12, 24)) is True  # Normal session


def test_spy_freshness_failure_blocks_orders_and_persists_reason(tmp_path, monkeypatch):
    import pytest
    from datetime import datetime, timezone

    mod = _patch_paths(monkeypatch, tmp_path)
    tickers, closes, vols = _make_mock_panels(end_date="2026-12-24")
    t0 = datetime(2026, 12, 25, 16, 0, 0, tzinfo=timezone.utc)

    # Trailing NaN on SPY -> blocked with zero orders, failure persisted, rebal_pending=True
    bad_spy_closes = closes.copy()
    bad_spy_closes.iloc[-1, bad_spy_closes.columns.get_loc("SPY")] = float("nan")
    broker = _MockBroker()
    executor = _MockExecutor(broker)
    with pytest.raises(RuntimeError, match="PRICE_FRESHNESS_GATE_FAILED.*SPY"):
        mod.run_cycle(
            skip_fundamentals=True, broker=broker, executor=executor,
            closes_override=bad_spy_closes, vols_override=vols, universe_override=tickers, now_utc_override=t0,
        )
    assert executor.submitted == []
    st = mod._load_state()
    assert st["rebal_pending"] is True
    assert "SPY" in st["last_price_gate_failure"]["failures"]

    # Stale SPY (reference date 2026-12-29 > 1 session after 2026-12-24) -> blocked with zero orders
    b2 = _MockBroker()
    e2 = _MockExecutor(b2)
    with pytest.raises(RuntimeError, match="PRICE_FRESHNESS_GATE_FAILED.*SPY"):
        mod.run_cycle(
            skip_fundamentals=True, broker=b2, executor=e2,
            closes_override=closes, vols_override=vols, universe_override=tickers,
            now_utc_override=datetime(2026, 12, 29, 16, 0, 0, tzinfo=timezone.utc),
        )
    assert e2.submitted == []


def test_alpaca_workflow_dependency_and_fail_closed_state_restore():
    from pathlib import Path

    wf_path = Path(__file__).resolve().parents[3] / ".github" / "workflows" / "paper_us_qc_long6_alpaca.yml"
    content = wf_path.read_text(encoding="utf-8")

    # Split into step sections without external YAML dependency
    install_idx = content.index('- name: "Install Dependencies"')
    restore_idx = content.index('- name: "Restore US QC_US_LONG6 State from state-shadow-us Branch"')
    run_idx = content.index('- name: "Run QC_US_LONG6 Alpaca Paper Cycle"')
    persist_idx = content.index('- name: "Persist State to state-shadow-us Branch"')
    notify_idx = content.index('- name: "Notify Discord on US Workflow Failure"')

    install_sec = content[install_idx:restore_idx]
    restore_sec = content[restore_idx:run_idx]
    persist_sec = content[persist_idx:notify_idx]

    # 1. Dependency pinned strictly to tested version 4.13.4
    assert "exchange-calendars==4.13.4" in install_sec

    # 2. Restore step: fail-closed branch absence check, required core JSON & trades CSV, schema validation
    assert "id: restore_state" in restore_sec
    assert "|| true" not in restore_sec
    assert "set -euo pipefail" in restore_sec
    assert "git ls-remote --exit-code --heads origin state-shadow-us" in restore_sec
    assert 'if [ "$RC" -eq 2 ]' in restore_sec
    assert "Required state file missing on state-shadow-us" in restore_sec
    assert "trading_system/data/us_qc_long6_state.json" in restore_sec
    assert "trading_system/data/us_qc_long6_trades.csv" in restore_sec
    assert "trading_system/data/us_qc_long6_equity_log.csv" in restore_sec
    assert "Optional $f absent" in restore_sec
    assert "Core state JSON missing required keys" in restore_sec
    assert "Unexpected strategy_id" in restore_sec
    assert "Incompatible schema_version" in restore_sec
    assert "Invalid migration_status" in restore_sec

    # 3. Persist step: guarded by restore_state success, never treats clone failure as branch absence, no force push
    assert "if: always() && steps.restore_state.outcome == 'success'" in persist_sec
    assert "set -euo pipefail" in persist_sec
    assert "git ls-remote --exit-code --heads" in persist_sec
    assert 'if [ "$RC" -eq 2 ]' in persist_sec
    assert "Refusing to initialize replacement state repo" in persist_sec
    assert "if git clone" not in persist_sec
    assert "--force" not in persist_sec
    assert "git push origin state-shadow-us" in persist_sec


def test_alpaca_workflow_state_validation_script_and_git_restore_semantics(tmp_path):
    """
    Directly executes the exact core-state validator embedded in the workflow YAML
    against valid v2, valid legacy, empty, malformed, missing-key, wrong-strategy,
    incompatible schema_version, and invalid migration_status payloads.
    """
    import json, re, subprocess, sys
    from pathlib import Path

    wf_path = Path(__file__).resolve().parents[3] / ".github" / "workflows" / "paper_us_qc_long6_alpaca.yml"
    content = wf_path.read_text(encoding="utf-8")
    restore_idx = content.index('- name: "Restore US QC_US_LONG6 State from state-shadow-us Branch"')
    run_idx = content.index('- name: "Run QC_US_LONG6 Alpaca Paper Cycle"')
    restore_sec = content[restore_idx:run_idx]

    match = re.search(r"python - <<'PY'\n(.*?)\n[ \t]*PY", restore_sec, re.DOTALL)
    assert match, "Expected embedded Python core-state validator in workflow restore step"
    raw_lines = match.group(1).splitlines()
    non_empty = [ln for ln in raw_lines if ln.strip()]
    min_indent = min(len(ln) - len(ln.lstrip(" ")) for ln in non_empty)
    validator_code = "\n".join(ln[min_indent:] if len(ln) >= min_indent else ln for ln in raw_lines)

    def _run_validator(payload_text):
        data_dir = tmp_path / "trading_system" / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        state_file = data_dir / "us_qc_long6_state.json"
        if payload_text is None:
            if state_file.exists():
                state_file.unlink()
        else:
            state_file.write_text(payload_text, encoding="utf-8")
        return subprocess.run(
            [sys.executable, "-c", validator_code],
            cwd=str(tmp_path),
            capture_output=True,
            text=True,
        )

    valid_v2 = {
        "schema_version": 2,
        "migration_status": "MIGRATED",
        "strategy_id": "QC_US_LONG6_ALPACA_PAPER",
        "last_rebal_ym": "2026-12",
        "risk_off": False,
        "rebal_pending": False,
        "hwm": 100000.0,
    }
    valid_legacy = {
        "strategy_id": "QC_US_LONG6_ALPACA_PAPER",
        "last_rebal_ym": "2026-12",
        "risk_off": True,
        "rebal_pending": False,
        "hwm": 100000.0,
    }

    assert _run_validator(json.dumps(valid_v2)).returncode == 0
    assert _run_validator(json.dumps(valid_legacy)).returncode == 0

    for bad_payload in (
        None,                                                        # missing core JSON
        "",                                                          # empty file
        "{not json",                                                 # malformed JSON
        "[]",                                                        # non-object JSON
        json.dumps({"strategy_id": "QC_US_LONG6_ALPACA_PAPER"}),     # missing required keys
        json.dumps({**valid_v2, "strategy_id": "OTHER"}),            # wrong strategy_id
        json.dumps({**valid_v2, "risk_off": "false"}),               # non-bool risk_off
        json.dumps({**valid_v2, "rebal_pending": 0}),                # non-bool rebal_pending
        json.dumps({**valid_v2, "hwm": -1.0}),                       # negative hwm
        json.dumps({**valid_v2, "hwm": True}),                       # bool hwm
        json.dumps({**valid_v2, "hwm": "100000"}),                   # string hwm
        json.dumps({**valid_v2, "last_rebal_ym": "2026-13"}),        # invalid month
        json.dumps({**valid_v2, "last_rebal_ym": 202612}),           # non-string last_rebal_ym
        json.dumps({**valid_v2, "schema_version": 99}),              # incompatible schema_version
        json.dumps({**valid_v2, "schema_version": True}),            # bool schema_version
        json.dumps({**valid_v2, "migration_status": "PENDING_MANUAL_REVIEW"}),  # blocked operational status
        json.dumps({**valid_v2, "migration_status": "BAD_STATUS"}),  # invalid migration_status
    ):
        res = _run_validator(bad_payload)
        assert res.returncode != 0, f"Expected validator failure for payload={bad_payload!r}"


def test_authorize_manual_recovery_auth_checks_and_failure_audit_preservation(tmp_path, monkeypatch):
    import pytest
    from datetime import datetime, timezone
    from trading_system.app.broker.alpaca import AlpacaBrokerAdapter

    mod = _patch_paths(monkeypatch, tmp_path)
    t0 = datetime(2026, 12, 26, 16, 0, 0, tzinfo=timezone.utc)
    oid = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
    _write_legacy_state_and_trades(
        tmp_path,
        state_override={"migration_status": "PENDING_MANUAL_REVIEW", "migration_evidence": {"reason": "TEST"}},
        trade_rows=[{
            "timestamp": "2026-12-08 01:57:00",
            "session_date": "2026-12-08",
            "mode": "MOM",
            "symbol": "STK00",
            "side": "buy",
            "quantity": "10",
            "price_hint": "100.0",
            "status": "SUBMITTED",
            "order_id": oid,
        }],
    )
    trades_path = str(tmp_path / "trades.csv")
    broker_ok = _MockBroker(
        positions={"STK00": 10.0},
        recent_orders=[{
            "id": oid, "client_order_id": "cid-1", "symbol": "STK00", "side": "BUY",
            "qty": 10, "filled_qty": 10, "filled_avg_price": 100.0, "status": "FILLED",
            "submitted_at": "2026-12-08T01:57:00Z",
        }],
    )

    # 0. Caller-supplied positions and allowed_operators overrides are NOT accepted by signature
    with pytest.raises(TypeError):
        mod.authorize_manual_recovery(
            mod._load_state(), authorized_by="op1", approval_ref="INC-100",
            broker=broker_ok, positions={"STK00": 10.0}, trades_csv_path=trades_path,
            now_utc=t0, confirm=True,
        )
    with pytest.raises(TypeError):
        mod.authorize_manual_recovery(
            mod._load_state(), authorized_by="op1", approval_ref="INC-100",
            broker=broker_ok, allowed_operators=["op1"], trades_csv_path=trades_path,
            now_utc=t0, confirm=True,
        )

    # 1. Empty allowlist (no env var) fails closed
    monkeypatch.delenv("QC_LONG6_RECOVERY_OPERATORS", raising=False)
    with pytest.raises(RuntimeError, match="not authorized"):
        mod.authorize_manual_recovery(
            mod._load_state(), authorized_by="op1", approval_ref="INC-100",
            broker=broker_ok, trades_csv_path=trades_path, now_utc=t0, confirm=True,
        )

    monkeypatch.setenv("QC_LONG6_RECOVERY_OPERATORS", "op1")

    # 2. Invalid/missing approval_ref fails closed
    for bad_ref in ("", "x", "bad ref with spaces"):
        with pytest.raises(RuntimeError, match="approval_ref"):
            mod.authorize_manual_recovery(
                mod._load_state(), authorized_by="op1", approval_ref=bad_ref,
                broker=broker_ok, trades_csv_path=trades_path, now_utc=t0, confirm=True,
            )

    # 3. Unauthenticated / mock AlpacaBrokerAdapter fails closed AND is audited
    unauth = AlpacaBrokerAdapter(api_key="mock", api_secret="mock")
    with pytest.raises(RuntimeError, match="unauthenticated or mock"):
        mod.authorize_manual_recovery(
            mod._load_state(), authorized_by="op1", approval_ref="INC-100",
            broker=unauth, trades_csv_path=trades_path, now_utc=t0, confirm=True,
        )
    assert mod._load_state()["recovery_authorization_history"][-1]["outcome"] == "FAILED_PENDING_MANUAL_REVIEW"

    # 4. Broker position retrieval failure is audited and preserves PENDING_MANUAL_REVIEW
    class _FailPositionsBroker(_MockBroker):
        def get_positions(self):
            raise RuntimeError("Alpaca positions 503")

    with pytest.raises(RuntimeError, match="positions 503"):
        mod.authorize_manual_recovery(
            mod._load_state(), authorized_by="op1", approval_ref="INC-102",
            broker=_FailPositionsBroker(), trades_csv_path=trades_path, now_utc=t0, confirm=True,
        )
    st_pos_fail = mod._load_state()
    assert st_pos_fail["migration_status"] == "PENDING_MANUAL_REVIEW"
    assert st_pos_fail["recovery_authorization_history"][-1]["outcome"] == "FAILED_PENDING_MANUAL_REVIEW"
    assert st_pos_fail["recovery_authorization_history"][-1]["approval_ref"] == "INC-102"

    # 5. Reconciliation failure preserves PENDING_MANUAL_REVIEW and records audit outcome
    broker_incomplete = _MockBroker(positions={}, recent_orders=[])
    with pytest.raises(RuntimeError, match="LEGACY_ORDER_MISSING_FROM_BROKER_HISTORY"):
        mod.authorize_manual_recovery(
            mod._load_state(), authorized_by="op1", approval_ref="INC-101",
            broker=broker_incomplete, trades_csv_path=trades_path, now_utc=t0, confirm=True,
        )
    st_failed = mod._load_state()
    assert st_failed["migration_status"] == "PENDING_MANUAL_REVIEW"
    assert st_failed["recovery_authorization_history"][-1]["outcome"] == "FAILED_PENDING_MANUAL_REVIEW"
    assert st_failed["recovery_authorization_history"][-1]["approval_ref"] == "INC-101"
    assert len(st_failed["recovery_authorization_history"]) == 3


def test_read_legacy_trades_csv_strict_validation(tmp_path):
    import pytest
    import trading_system.scripts.run_us_qc_long6_alpaca as mod

    # Missing file
    with pytest.raises(RuntimeError, match="missing"):
        mod._read_legacy_trades_csv(str(tmp_path / "does_not_exist.csv"))

    # Zero-byte file
    zb = tmp_path / "zero.csv"
    zb.write_text("", encoding="utf-8")
    with pytest.raises(RuntimeError, match="zero-byte"):
        mod._read_legacy_trades_csv(str(zb))

    # Headerless / missing columns
    hdr = tmp_path / "bad_hdr.csv"
    hdr.write_text("symbol,side\nAAPL,buy\n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="missing required columns"):
        mod._read_legacy_trades_csv(str(hdr))

    # Malformed rows (bad side, non-positive qty, missing order_id, duplicate order_id)
    for name, body in (
        ("side", "symbol,side,quantity,order_id\nAAPL,HOLD,10,oid-1\n"),
        ("qty0", "symbol,side,quantity,order_id\nAAPL,buy,0,oid-1\n"),
        ("qtynan", "symbol,side,quantity,order_id\nAAPL,buy,nan,oid-1\n"),
        ("nooid", "symbol,side,quantity,order_id\nAAPL,buy,10,\n"),
        ("dupoid", "symbol,side,quantity,order_id\nAAPL,buy,10,oid-1\nMSFT,buy,5,oid-1\n"),
    ):
        p = tmp_path / f"{name}.csv"
        p.write_text(body, encoding="utf-8")
        with pytest.raises(RuntimeError):
            mod._read_legacy_trades_csv(str(p))

    # Explicitly verified empty trade history (valid header, 0 rows) succeeds returning []
    empty_valid = tmp_path / "empty_valid.csv"
    empty_valid.write_text("timestamp,session_date,mode,symbol,side,quantity,price_hint,status,order_id\n", encoding="utf-8")
    assert mod._read_legacy_trades_csv(str(empty_valid)) == []

    # Valid row succeeds
    ok = tmp_path / "ok.csv"
    ok.write_text("symbol,side,quantity,order_id\nAAPL,buy,10,oid-1\n", encoding="utf-8")
    rows = mod._read_legacy_trades_csv(str(ok))
    assert len(rows) == 1 and rows[0]["order_id"] == "oid-1"


def test_recover_cli_audits_missing_mock_invalid_creds_and_connectivity_failure(tmp_path, monkeypatch):
    import sys
    import pytest
    import trading_system.scripts.run_us_qc_long6_alpaca as mod
    import trading_system.scripts.recover_us_qc_long6_state as cli

    _patch_paths(monkeypatch, tmp_path)
    monkeypatch.setattr(cli, "TRADES_CSV", str(tmp_path / "trades.csv"))
    monkeypatch.setattr(cli, "_load_state", mod._load_state)
    monkeypatch.setattr(cli, "load_dotenv", lambda *a, **kw: False)
    monkeypatch.setenv("QC_LONG6_RECOVERY_OPERATORS", "op1")

    oid = "bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb"
    _write_legacy_state_and_trades(
        tmp_path,
        state_override={"migration_status": "PENDING_MANUAL_REVIEW", "migration_evidence": {"reason": "PRIOR"}},
        trade_rows=[{
            "timestamp": "2026-12-08 01:57:00",
            "session_date": "2026-12-08",
            "mode": "MOM",
            "symbol": "STK00",
            "side": "buy",
            "quantity": "10",
            "price_hint": "100.0",
            "status": "SUBMITTED",
            "order_id": oid,
        }],
    )

    class _FakeAdapter:
        def __init__(self, api_key="", api_secret="", base_url=""):
            self.api_key = api_key
            self.api_secret = api_secret
            self.base_url = base_url

        def is_connected(self):
            return self.api_key == "VALID_KEY" and self.api_secret == "VALID_SECRET"

        def get_positions(self):
            return {"STK00": 10.0}

        def get_open_orders(self):
            return []

        def get_all_orders_complete(self, page_size=500, max_pages=20):
            return {
                "orders": [{
                    "id": oid, "client_order_id": "cid-1", "symbol": "STK00", "side": "BUY",
                    "qty": 10, "filled_qty": 10, "filled_avg_price": 100.0, "status": "FILLED",
                    "submitted_at": "2026-12-08T01:57:00Z",
                }],
                "complete": True,
                "authenticated": True,
            }

    monkeypatch.setattr(cli, "AlpacaBrokerAdapter", _FakeAdapter)
    monkeypatch.setattr(
        sys, "argv",
        ["recover_us_qc_long6_state.py", "--authorized-by", "op1", "--approval-ref", "INC-2026-999", "--confirm"],
    )

    for key, secret, expected_msg in (
        ("", "", "unauthenticated or mock"),
        ("mock", "mock", "unauthenticated or mock"),
        ("REAL_KEY", "", "missing or mock broker secret"),
        ("BAD_KEY", "BAD_SECRET", "connected Alpaca Paper broker"),
    ):
        monkeypatch.setenv("PAPER_API_KEY", key)
        monkeypatch.setenv("PAPER_API_SECRET", secret)
        monkeypatch.delenv("ALPACA_API_KEY", raising=False)
        monkeypatch.delenv("ALPACA_KEY", raising=False)
        monkeypatch.delenv("ALPACA_SECRET_KEY", raising=False)
        monkeypatch.delenv("ALPACA_SECRET", raising=False)
        with pytest.raises(RuntimeError, match=expected_msg):
            cli.main()
        st = mod._load_state()
        assert st["migration_status"] == "PENDING_MANUAL_REVIEW"
        assert st["migration_evidence"] == {"reason": "PRIOR"}
        assert st["recovery_authorization_history"][-1]["outcome"] == "FAILED_PENDING_MANUAL_REVIEW"

    assert len(mod._load_state()["recovery_authorization_history"]) == 4

    # Valid authenticated PAPER recovery succeeds and preserves prior history
    monkeypatch.setenv("PAPER_API_KEY", "VALID_KEY")
    monkeypatch.setenv("PAPER_API_SECRET", "VALID_SECRET")
    cli.main()
    st_ok = mod._load_state()
    assert st_ok["migration_status"] == "MIGRATED"
    assert st_ok["recovery_authorization_history"][-1]["outcome"] == "MIGRATED"
    assert len(st_ok["recovery_authorization_history"]) == 5

