import json
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from trading_system.app.bots.bond_cash_bot import BondCashPaperRunner
from trading_system.app.bots.etf_gold_bot import ETFGoldsPaperRunner
from trading_system.scripts import run_us_qc_long6_alpaca as us_runner


def test_etf_and_bond_load_state_raise_on_corrupt_json(tmp_path):
    etf_state = tmp_path / "etf_state.json"
    etf_state.write_text("{corrupt json", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        ETFGoldsPaperRunner(
            state_file=str(etf_state),
            trades_file=str(tmp_path / "etf_trades.csv"),
            equity_log_file=str(tmp_path / "etf_eq.csv"),
        )

    bond_state = tmp_path / "bond_state.json"
    bond_state.write_text("{corrupt json", encoding="utf-8")
    with pytest.raises(json.JSONDecodeError):
        BondCashPaperRunner(
            state_file=str(bond_state),
            trades_file=str(tmp_path / "bond_trades.csv"),
            equity_log_file=str(tmp_path / "bond_eq.csv"),
        )


def test_etf_and_bond_intraday_guard_before_1545_ist(tmp_path):
    # 09:00 UTC == 14:30 IST (< 15:45 IST) with today's bar -> rejected
    fake_now_utc = datetime(2026, 12, 10, 9, 0, 0, tzinfo=timezone.utc)
    hist_df = pd.DataFrame(
        {"Close": [100.0]},
        index=pd.DatetimeIndex([pd.Timestamp("2026-12-10 09:00:00", tz="UTC")]),
    )

    class FakeTicker:
        def __init__(self, sym):
            self.fast_info = MagicMock(last_price=100.0)

        def history(self, period="10d"):
            return hist_df

    etf_bot = ETFGoldsPaperRunner(
        state_file=str(tmp_path / "etf_state.json"),
        trades_file=str(tmp_path / "etf_trades.csv"),
        equity_log_file=str(tmp_path / "etf_eq.csv"),
    )
    bond_bot = BondCashPaperRunner(
        state_file=str(tmp_path / "bond_state.json"),
        trades_file=str(tmp_path / "bond_trades.csv"),
        equity_log_file=str(tmp_path / "bond_eq.csv"),
    )

    with patch("trading_system.app.bots.etf_gold_bot.yf.Ticker", FakeTicker), \
         patch("trading_system.app.bots.etf_gold_bot.datetime") as mock_dt:
        mock_dt.now.return_value = fake_now_utc
        quotes, stale = etf_bot.fetch_current_quotes(["GOLDBEES.NS"])
        assert quotes == {}
        assert any("INTRADAY_BEFORE_1545_IST" in s for s in stale)

    with patch("trading_system.app.bots.bond_cash_bot.yf.Ticker", FakeTicker), \
         patch("trading_system.app.bots.bond_cash_bot.datetime") as mock_dt:
        mock_dt.now.return_value = fake_now_utc
        _, quotes, stale = bond_bot.fetch_market_data(lookback_days=10)
        assert quotes == {}
        assert any("INTRADAY_BEFORE_1545_IST" in s for s in stale)


def test_us_runner_coverage_dry_run_and_partial_failure(tmp_path, monkeypatch):
    monkeypatch.delenv("DISCORD_WEBHOOK_URL", raising=False)
    monkeypatch.setattr(us_runner, "load_dotenv", lambda *a, **kw: False)
    monkeypatch.setattr(us_runner, "STATE_FILE", str(tmp_path / "us_state.json"))
    monkeypatch.setattr(us_runner, "TRADES_CSV", str(tmp_path / "us_trades.csv"))
    monkeypatch.setattr(us_runner, "EQUITY_LOG_CSV", str(tmp_path / "us_eq.csv"))

    # 1. Coverage < 85% raises Fail-Closed (end on latest real XNYS session)
    last_sess = datetime.now(timezone.utc).date()
    while not us_runner.is_xnys_session(last_sess):
        last_sess -= timedelta(days=1)
    dates = pd.bdate_range(end=last_sess, periods=260)
    small_close = pd.DataFrame({"SPY": np.linspace(400, 500, 260), "AAPL": np.linspace(150, 200, 260)}, index=dates)
    small_vol = pd.DataFrame({"SPY": np.full(260, 1e6), "AAPL": np.full(260, 1e6)}, index=dates)
    with patch.object(us_runner, "load_active_us_universe", return_value=["AAPL", "MSFT", "NVDA", "GOOG"]), \
         patch.object(us_runner, "_download_panels", return_value=(small_close, small_vol)):
        with pytest.raises(RuntimeError, match="Universe coverage"):
            us_runner.run_cycle(dry_run=True, skip_fundamentals=True)

    # Build 20 valid tickers for dry_run & partial failure tests
    tickers = [f"STK{i:02d}" for i in range(20)]
    rng = np.random.default_rng(7)
    close_data = {"SPY": np.linspace(400, 500, 260)}
    vol_data = {"SPY": np.full(260, 1e6)}
    for i, sym in enumerate(tickers):
        close_data[sym] = 50.0 * np.cumprod(1.0 + rng.normal(0.0005 + i * 0.0001, 0.01, size=260))
        vol_data[sym] = np.full(260, 1_000_000.0)
    full_close = pd.DataFrame(close_data, index=dates)
    full_vol = pd.DataFrame(vol_data, index=dates)

    # 2. Dry run does NOT write state or equity log
    with patch.object(us_runner, "load_active_us_universe", return_value=tickers), \
         patch.object(us_runner, "_download_panels", return_value=(full_close, full_vol)), \
         patch.dict("os.environ", {"PAPER_API_KEY": "", "PAPER_API_SECRET": "", "ALPACA_API_KEY": "", "ALPACA_KEY": ""}):
        res = us_runner.run_cycle(dry_run=True, skip_fundamentals=True)
        assert res["status"] == "DRY_RUN"
        assert not (tmp_path / "us_state.json").exists()
        assert not (tmp_path / "us_eq.csv").exists()

    # 3. Partial order failure keeps rebal_pending=True, passes timestamped client_order_id, and raises
    submitted_ids = []

    class FakeBroker:
        def __init__(self, **kwargs):
            self.base_url = "https://paper-api.alpaca.markets"
        def is_connected(self): return True
        def get_account_details(self): return {"equity": 100000.0, "cash": 100000.0}
        def get_positions(self): return {}
        def get_open_orders(self): return []
        def get_recent_orders(self, limit=500): return []
        def get_all_orders_complete(self, page_size=500, max_pages=20):
            return {"orders": [], "complete": True, "authenticated": True}
        def cancel_pending_buy_orders(self): return 0

    class FakeExec:
        def __init__(self, **kwargs):
            self.base_url = "https://paper-api.alpaca.markets"
            self.calls = 0
        def submit_order(self, order):
            self.calls += 1
            submitted_ids.append(order.get("client_order_id", ""))
            if self.calls == 1:
                return {"status": "REJECTED", "error": "simulated reject"}
            return {"status": "SUBMITTED", "order_id": f"ord-{self.calls}"}

    with patch.object(us_runner, "AlpacaBrokerAdapter", FakeBroker), \
         patch.object(us_runner, "AlpacaExecutionAdapter", FakeExec), \
         patch.object(us_runner, "load_active_us_universe", return_value=tickers), \
         patch.object(us_runner, "_download_panels", return_value=(full_close, full_vol)), \
         patch.dict("os.environ", {"PAPER_API_KEY": "PKTEST", "PAPER_API_SECRET": "SECTEST"}):
        with pytest.raises(RuntimeError, match="failed to submit"):
            us_runner.run_cycle(dry_run=False, skip_fundamentals=True)

    saved = json.loads((tmp_path / "us_state.json").read_text(encoding="utf-8"))
    assert saved["rebal_pending"] is True
    assert len(submitted_ids) == 10
    assert all(cid.startswith("qc6-") and len(cid) <= 48 for cid in submitted_ids)


def test_mon100_inav_premium_guard_blocks_high_premium_missing_and_stale(tmp_path):
    runner = ETFGoldsPaperRunner(
        state_file=str(tmp_path / "etf_state.json"),
        trades_file=str(tmp_path / "etf_trades.csv"),
        equity_log_file=str(tmp_path / "etf_eq.csv"),
    )
    now_utc = datetime.now(timezone.utc)
    quotes = {
        "GOLDBEES.NS": 100.0,
        "MON100.NS": 250.0,
        "NIFTYBEES.NS": 250.0,
        "MID150BEES.NS": 250.0,
        "LTGILTBEES.NS": 30.0,
    }

    # 1. 26.6% premium (iNAV ~197.5 vs market 250) -> MON100.NS buy blocked, other 4 bought
    res_high = runner.run_daily_cycle(
        quotes=quotes,
        inav_quotes={"MON100.NS": (197.5, now_utc)},
    )
    assert res_high["status"] == "SUCCESS"
    assert "MON100.NS" not in res_high["positions"]
    assert len(res_high["positions"]) == 4

    # 2. Missing or stale iNAV (> 3d) -> check_mon100_inav_premium returns False
    ok_missing, reason_missing = runner.check_mon100_inav_premium(250.0, inav_override=(None, None))
    assert not ok_missing and "MISSING" in reason_missing

    ok_stale, reason_stale = runner.check_mon100_inav_premium(250.0, inav_override=(249.0, now_utc - timedelta(days=5)))
    assert not ok_stale and "STALE" in reason_stale

    # 3. Fresh iNAV within 2% premium -> allowed
    ok_fresh, _ = runner.check_mon100_inav_premium(250.0, inav_override=(247.0, now_utc))
    assert ok_fresh


def test_manager_stale_fail_closed_and_missed_session_gap():
    from trading_system.scripts.run_manager import check_missed_session_gap, is_bot_state_stale

    now_utc = datetime(2026, 12, 15, 11, 0, tzinfo=timezone.utc)
    # Missing or blank timestamp must fail closed (stale=True)
    assert is_bot_state_stale(None, now_utc) is True
    assert is_bot_state_stale("", now_utc) is True

    # Friday -> Monday is 1 business day (normal, no missed session)
    assert check_missed_session_gap("2026-12-11", "2026-12-14") is None
    # Friday -> Tuesday (Monday missed) -> returns 2 elapsed business days
    assert check_missed_session_gap("2026-12-11", "2026-12-15") == 2


def test_manager_wires_cro_emergency_halt_and_atomic_save(tmp_path):
    from trading_system.scripts.run_manager import execute_manager_cycle

    now_utc = datetime(2026, 12, 15, 11, 0, tzinfo=timezone.utc)
    etf_state_path = str(tmp_path / "etf_gold_state.json")
    bond_state_path = str(tmp_path / "bond_cash_state.json")
    mgr_state_path = str(tmp_path / "manager_state.json")
    eq_log_path = str(tmp_path / "manager_equity_log.csv")
    ledger_path = str(tmp_path / "unitized_nav_ledger.json")

    # Seed prior manager state (unitized_nav=65 -> prior_nav=52k) so 50k is -3.8% 1-day move (< 25% sanity, > -40% Manager kill switch)
    # while combined_fund_nav=68k is -32% vs CRO's 100k HWM -> triggers CRO_EMERGENCY_HALT (-30%)
    with open(mgr_state_path, "w") as f:
        json.dump({
            "unitized_nav": 65.0,
            "hwm_unit_nav": 100.0,
            "is_halted": False,
        }, f)

    with open(etf_state_path, "w") as f:
        json.dump({
            "bot_name": "ETF_AND_GOLD_BOT",
            "nav": 50000.0,
            "cash": 50000.0,
            "positions": {},
            "status": "HEALTHY_ACTIVE",
            "last_run_timestamp": now_utc.isoformat(),
            "last_bar_date": "2026-12-15",
            "days_incubated": 5,
        }, f)
    with open(bond_state_path, "w") as f:
        json.dump({
            "bot_name": "BOND_AND_CASH_BOT",
            "nav": 18000.0,
            "cash": 18000.0,
            "positions": {},
            "status": "HEALTHY_ACTIVE",
            "last_run_timestamp": now_utc.isoformat(),
            "last_bar_date": "2026-12-15",
            "days_incubated": 5,
        }, f)

    res = execute_manager_cycle(
        etf_state_path=etf_state_path,
        bond_cash_state_path=bond_state_path,
        manager_state_path=mgr_state_path,
        equity_log_path=eq_log_path,
        ledger_path=ledger_path,
        as_of=now_utc,
        quotes_override={},
    )
    assert res["status"]["is_halted"] is True
    assert "CRO_EMERGENCY_HALT" in str(res["status"]["halt_reason"])
    assert (tmp_path / "cro_state.json").exists()
    assert not (tmp_path / "manager_state.json.tmp").exists()


def test_etf_bot_enforces_cro_entry_gate_and_exposure_scale(tmp_path):
    runner = ETFGoldsPaperRunner(
        state_file=str(tmp_path / "etf_state.json"),
        trades_file=str(tmp_path / "etf_trades.csv"),
        equity_log_file=str(tmp_path / "etf_eq.csv"),
    )
    quotes = {
        "GOLDBEES.NS": 100.0,
        "MON100.NS": 200.0,
        "NIFTYBEES.NS": 250.0,
        "MID150BEES.NS": 250.0,
        "LTGILTBEES.NS": 30.0,
    }
    res = runner.run_daily_cycle(
        quotes=quotes,
        inav_quotes={"MON100.NS": (200.0, datetime.now(timezone.utc))},
        cro_can_enter=False,
        cro_exposure_scale=0.0,
    )
    assert res["status"] == "SUCCESS"
    # Risky assets must be blocked; only defensive LTGILTBEES.NS can be bought
    for risky in ("GOLDBEES.NS", "MON100.NS", "NIFTYBEES.NS", "MID150BEES.NS"):
        assert risky not in res["positions"]
    assert "LTGILTBEES.NS" in res["positions"]


def test_manager_does_not_auto_reset_boss_away_watchdog(tmp_path):
    from trading_system.scripts.run_manager import execute_manager_cycle

    now_utc = datetime(2026, 12, 15, 11, 0, tzinfo=timezone.utc)
    etf_state_path = str(tmp_path / "etf_gold_state.json")
    bond_state_path = str(tmp_path / "bond_cash_state.json")
    mgr_state_path = str(tmp_path / "manager_state.json")
    cro_state_path = str(tmp_path / "cro_state.json")

    with open(cro_state_path, "w") as f:
        json.dump({
            "high_water_mark": 100000.0,
            "start_of_day_nav": 100000.0,
            "last_calendar_day": "2026-12-14",
            "last_boss_ping": (now_utc - timedelta(days=15)).isoformat(),
            "emergency_halt_active": False,
        }, f)
    with open(etf_state_path, "w") as f:
        json.dump({
            "bot_name": "ETF_AND_GOLD_BOT",
            "nav": 80000.0,
            "cash": 80000.0,
            "positions": {},
            "status": "HEALTHY_ACTIVE",
            "last_run_timestamp": now_utc.isoformat(),
            "last_bar_date": "2026-12-15",
            "days_incubated": 5,
        }, f)
    with open(bond_state_path, "w") as f:
        json.dump({
            "bot_name": "BOND_AND_CASH_BOT",
            "nav": 20000.0,
            "cash": 20000.0,
            "positions": {},
            "status": "HEALTHY_ACTIVE",
            "last_run_timestamp": now_utc.isoformat(),
            "last_bar_date": "2026-12-15",
            "days_incubated": 5,
        }, f)

    res = execute_manager_cycle(
        etf_state_path=etf_state_path,
        bond_cash_state_path=bond_state_path,
        manager_state_path=mgr_state_path,
        equity_log_path=str(tmp_path / "mgr_eq.csv"),
        ledger_path=str(tmp_path / "ledger.json"),
        as_of=now_utc,
        quotes_override={},
        boss_ping=False,
    )
    assert res["cro_status"]["boss_away_active"] is True
    assert res["cro_status"]["can_enter_new_trades"] is False


def test_pretrade_cro_limits_and_duration_scale_fail_closed(tmp_path):
    from datetime import datetime, timedelta, timezone
    import json
    from trading_system.scripts.run_etf_gold_bot import get_pretrade_cro_limits
    from trading_system.scripts.run_bond_cash_bot import get_manager_duration_scale

    missing_path = str(tmp_path / "missing_manager.json")
    assert get_pretrade_cro_limits(manager_path=missing_path) == (False, 0.0)
    assert get_manager_duration_scale(manager_path=missing_path) == 0.0

    corrupt_path = tmp_path / "corrupt_manager.json"
    corrupt_path.write_text("{not valid json", encoding="utf-8")
    assert get_pretrade_cro_limits(manager_path=str(corrupt_path)) == (False, 0.0)
    assert get_manager_duration_scale(manager_path=str(corrupt_path)) == 0.0

    now = datetime.now(timezone.utc)
    stale_path = tmp_path / "stale_manager.json"
    stale_payload = {
        "is_halted": False,
        "is_stale": False,
        "throttle_level": 0,
        "max_duration_scale": 1.0,
        "last_update": (now - timedelta(hours=80)).isoformat(),
        "cro_status": {"can_enter_new_trades": True, "exposure_scale_factor": 1.0},
    }
    stale_path.write_text(json.dumps(stale_payload), encoding="utf-8")
    assert get_pretrade_cro_limits(manager_path=str(stale_path), as_of=now) == (False, 0.0)

    stale_flag_path = tmp_path / "stale_flag_manager.json"
    stale_flag_payload = {
        "is_halted": False,
        "is_stale": True,
        "throttle_level": 0,
        "max_duration_scale": 1.0,
        "last_update": (now - timedelta(hours=1)).isoformat(),
        "cro_status": {"can_enter_new_trades": True, "exposure_scale_factor": 1.0},
    }
    stale_flag_path.write_text(json.dumps(stale_flag_payload), encoding="utf-8")
    assert get_manager_duration_scale(manager_path=str(stale_flag_path)) == 0.0

    valid_path = tmp_path / "valid_manager.json"
    valid_payload = {
        "is_halted": False,
        "is_stale": False,
        "throttle_level": 0,
        "max_duration_scale": 1.0,
        "combined_fund_nav": 100000.0,
        "last_update": (now - timedelta(hours=1)).isoformat(),
        "cro_status": {"can_enter_new_trades": True, "exposure_scale_factor": 1.0},
    }
    valid_path.write_text(json.dumps(valid_payload), encoding="utf-8")
    # Valid sibling cro_state.json with fresh authorized human check-in (no legacy bypass)
    (tmp_path / "cro_state.json").write_text(
        json.dumps(
            {
                "high_water_mark": 100000.0,
                "start_of_day_nav": 100000.0,
                "last_boss_ping": (now - timedelta(hours=2)).isoformat(),
                "emergency_halt_active": False,
                "confirmed_regime": "TRENDING_BULL",
                "regime_candidate": None,
                "regime_candidate_count": 0,
            }
        ),
        encoding="utf-8",
    )
    assert get_pretrade_cro_limits(manager_path=str(valid_path), as_of=now) == (True, 1.0)
    assert get_manager_duration_scale(manager_path=str(valid_path)) == 1.0


def test_cro_monotonic_circuit_breaker_under_drawdown_and_missing_boss_ping(tmp_path):
    from datetime import datetime, timedelta, timezone
    from trading_system.app.risk.cro import ChiefRiskOfficer

    now = datetime(2026, 12, 15, 16, 0, 0, tzinfo=timezone.utc)
    cro = ChiefRiskOfficer(state_file=str(tmp_path / "cro_state.json"))
    # Missing boss ping must fail closed
    cro.state["last_boss_ping"] = None
    status_no_ping = cro.evaluate_daily_cycle(current_nav=100000.0, as_of_time=now)
    assert status_no_ping.boss_away_active is True
    assert status_no_ping.can_enter_new_trades is False
    assert status_no_ping.exposure_scale_factor == 0.0

    # With valid boss ping, simultaneous -3% daily loss (>=2% circuit breaker) and -22.4% DD (-18% tier)
    # must stay monotonic (can_enter_new_trades=False, exposure_scale_factor=0.0)
    cro.register_boss_ping(now, actor="boss", authorized_actors=["boss"])
    cro.evaluate_daily_cycle(current_nav=125000.0, as_of_time=now - timedelta(days=1))
    cro.evaluate_daily_cycle(current_nav=100000.0, as_of_time=now)
    status_cb = cro.evaluate_daily_cycle(current_nav=97000.0, as_of_time=now + timedelta(hours=2))
    assert status_cb.daily_circuit_breaker_active is True
    assert status_cb.can_enter_new_trades is False
    assert status_cb.exposure_scale_factor == 0.0
