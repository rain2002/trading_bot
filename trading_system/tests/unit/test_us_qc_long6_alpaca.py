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

def _make_mock_panels(n_tickers: int = 15, n_days: int = 260):
    rng = np.random.default_rng(7)
    dates = pd.bdate_range("2025-01-01", periods=n_days, tz="UTC")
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

