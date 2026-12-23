import os
import pytest
from datetime import datetime, date, timedelta, timezone
from pathlib import Path

from trading_system.app.risk.cro import ChiefRiskOfficer, CRORiskStatus


@pytest.fixture
def cro(tmp_path: Path):
    state_file = str(tmp_path / "cro_test_state.json")
    c = ChiefRiskOfficer(state_file=state_file)
    # Explicit authorized human check-in (fresh init starts with last_boss_ping=None)
    c.register_boss_ping(timestamp=datetime(2026, 11, 4, 9, 0, tzinfo=timezone.utc), actor="boss", authorized_actors=["boss"])
    return c


def test_cro_daily_loss_circuit_breaker(cro):
    """
    Asserts CRO trips 2.0% daily circuit breaker when NAV drops >= 2.0% in a single day.
    """
    t0 = datetime(2026, 11, 4, 9, 30, tzinfo=timezone.utc)
    # Start of day NAV = 100,000
    cro.evaluate_daily_cycle(current_nav=100000.0, as_of_time=t0)

    # Intraday drop to 98,500 (1.5% drop < 2.0%) -> GREEN
    res_1 = cro.evaluate_daily_cycle(current_nav=98500.0, as_of_time=t0 + timedelta(hours=2))
    assert res_1.daily_circuit_breaker_active is False
    assert res_1.can_enter_new_trades is True

    # Intraday drop to 97,500 (2.5% drop >= 2.0%) -> TRIPPED
    res_2 = cro.evaluate_daily_cycle(current_nav=97500.0, as_of_time=t0 + timedelta(hours=4))
    assert res_2.daily_circuit_breaker_active is True
    assert res_2.can_enter_new_trades is False
    assert res_2.exposure_scale_factor == 0.0
    assert any("DAILY_LOSS_CIRCUIT_BREAKER" in b for b in res_2.active_breaches)


def test_cro_buffett_and_lynch_drawdown_ladder(cro):
    """
    Asserts 4-tier drawdown ladder:
    - -10% DD (Peter Lynch): Cut risk by 30% (scale 0.70)
    - -18% DD (Buffett Rule #1): Rotate to Cash/Defensive (scale 0.10)
    - -24% DD: Buying freeze (scale 0.0, can_enter=False)
    - -30% DD: Emergency circuit halt
    """
    t = datetime(2026, 11, 4, 15, 0, tzinfo=timezone.utc)
    # Establish HWM of 100,000
    cro.evaluate_daily_cycle(current_nav=100000.0, as_of_time=t)

    # Normal market (-5% DD) -> scale 1.0
    s_normal = cro.evaluate_daily_cycle(current_nav=95000.0, as_of_time=t + timedelta(days=1))
    assert s_normal.ladder_level == "NORMAL"
    assert s_normal.exposure_scale_factor == 1.0
    assert s_normal.can_enter_new_trades is True

    # Level 1 (-12% DD) -> Lynch step: cut risk by 30%
    s_lynch = cro.evaluate_daily_cycle(current_nav=88000.0, as_of_time=t + timedelta(days=2))
    assert s_lynch.ladder_level == "LADDER_STEP_1_LYNCH"
    assert s_lynch.exposure_scale_factor == 0.70
    assert s_lynch.can_enter_new_trades is True

    # Level 2 (-20% DD) -> Buffett step: rotate predominantly into cash (scale 0.10)
    s_buffett = cro.evaluate_daily_cycle(current_nav=80000.0, as_of_time=t + timedelta(days=3))
    assert s_buffett.ladder_level == "LADDER_STEP_2_BUFFETT"
    assert s_buffett.exposure_scale_factor == 0.10
    assert s_buffett.can_enter_new_trades is True

    # Level 3 (-25% DD) -> Complete buying freeze
    s_freeze = cro.evaluate_daily_cycle(current_nav=75000.0, as_of_time=t + timedelta(days=4))
    assert s_freeze.ladder_level == "LADDER_STEP_3_FREEZE"
    assert s_freeze.exposure_scale_factor == 0.0
    assert s_freeze.can_enter_new_trades is False

    # Level 4 (-32% DD) -> Emergency halt
    s_emerg = cro.evaluate_daily_cycle(current_nav=68000.0, as_of_time=t + timedelta(days=5))
    assert s_emerg.ladder_level == "EMERGENCY_HALT"
    assert s_emerg.can_enter_new_trades is False

    # Emergency halt persists across runs until manual Boss reset
    s_persisted = cro.evaluate_daily_cycle(current_nav=75000.0, as_of_time=t + timedelta(days=6))
    assert s_persisted.ladder_level == "EMERGENCY_HALT"

    # Reset by Boss
    cro.reset_emergency_halt()
    s_cleared = cro.evaluate_daily_cycle(current_nav=75000.0, as_of_time=t + timedelta(days=7))
    assert s_cleared.ladder_level == "LADDER_STEP_3_FREEZE"


def test_cro_earnings_blackout_gate(cro):
    """
    Asserts zero new swing entries allowed within 2 trading days before quarterly earnings release.
    """
    as_of = date(2026, 11, 4)  # Wednesday

    earnings_cal = {
        "RELIANCE.NS": date(2026, 11, 5),  # 1 day away -> BLACKOUT
        "TCS.NS": date(2026, 11, 6),       # 2 days away -> BLACKOUT
        "INFY.NS": date(2026, 11, 12),     # 8 days away -> CLEAN
        "AAPL": date(2026, 11, 4)          # Today -> BLACKOUT
    }

    assert cro.check_earnings_blackout("RELIANCE.NS", as_of, earnings_cal) is False
    assert cro.check_earnings_blackout("TCS.NS", as_of, earnings_cal) is False
    assert cro.check_earnings_blackout("AAPL", as_of, earnings_cal) is False
    assert cro.check_earnings_blackout("INFY.NS", as_of, earnings_cal) is True
    assert cro.check_earnings_blackout("MSFT", as_of, earnings_cal) is True


def test_cro_regime_flip_whipsaw_damping(cro):
    """
    Asserts regime flip requires 2-close persistence, while CRASH_WARNING bypasses instantly.
    """
    t0 = datetime(2026, 11, 2, tzinfo=timezone.utc)
    # Day 1: Start at TRENDING_BULL
    cro.evaluate_daily_cycle(current_nav=100000.0, as_of_time=t0, macro_regime="TRENDING_BULL")
    assert cro.state["confirmed_regime"] == "TRENDING_BULL"

    # Day 2: Single close in BEAR_CORRECTION -> damped (remains TRENDING_BULL)
    s1 = cro.evaluate_daily_cycle(current_nav=100000.0, as_of_time=t0 + timedelta(days=1), macro_regime="BEAR_CORRECTION")
    assert cro.state["confirmed_regime"] == "TRENDING_BULL"

    # Day 3: Second consecutive close in BEAR_CORRECTION -> confirmed transition
    s2 = cro.evaluate_daily_cycle(current_nav=100000.0, as_of_time=t0 + timedelta(days=2), macro_regime="BEAR_CORRECTION")
    assert cro.state["confirmed_regime"] == "BEAR_CORRECTION"

    # Immediate CRASH_WARNING bypasses 2-close damping for instant capital preservation
    s_crash = cro.evaluate_daily_cycle(current_nav=100000.0, as_of_time=t0 + timedelta(days=3), macro_regime="CRASH_WARNING")
    assert cro.state["confirmed_regime"] == "CRASH_WARNING"
    assert s_crash.crash_warning_active is True
    assert s_crash.can_enter_new_trades is False


def test_cro_boss_away_watchdog_mode(cro):
    """
    Asserts 14-day inactivity watchdog freezes new entries if no Boss handshake ping is received.
    """
    now = datetime(2026, 11, 4, tzinfo=timezone.utc)
    
    # Ping 5 days ago -> GREEN
    cro.register_boss_ping(timestamp=now - timedelta(days=5), actor="boss", authorized_actors=["boss"])
    s1 = cro.evaluate_daily_cycle(current_nav=100000.0, as_of_time=now)
    assert s1.boss_away_active is False
    assert s1.can_enter_new_trades is True

    # Inactivity for 16 days (> 14 days) -> TRIPPED
    cro.register_boss_ping(timestamp=now - timedelta(days=16), actor="boss", authorized_actors=["boss"])
    s2 = cro.evaluate_daily_cycle(current_nav=100000.0, as_of_time=now)
    assert s2.boss_away_active is True
    assert s2.can_enter_new_trades is False
    assert s2.exposure_scale_factor == 0.0

    # Boss checks in -> instant restoration
    cro.register_boss_ping(timestamp=now, actor="boss", authorized_actors=["boss"])
    s3 = cro.evaluate_daily_cycle(current_nav=100000.0, as_of_time=now)
    assert s3.boss_away_active is False
    assert s3.can_enter_new_trades is True


def test_cro_exchange_surveillance_and_circuit_band_filter(cro):
    """
    Asserts rejection of stocks on SEBI ASM/GSM watchlist or locked in daily circuit limits.
    """
    # ASM/GSM watchlist stock -> blocked
    assert cro.check_exchange_surveillance_and_circuits("JUNK.NS", 0.02, is_asm_gsm_list=True) is False

    # Circuit limit hit (+19.8% on 20% band) -> blocked
    assert cro.check_exchange_surveillance_and_circuits("CIRCUIT.NS", 0.198, is_asm_gsm_list=False, daily_circuit_limit_pct=0.20) is False

    # Normal liquid stock (+2.5%) -> permitted
    assert cro.check_exchange_surveillance_and_circuits("RELIANCE.NS", 0.025, is_asm_gsm_list=False, daily_circuit_limit_pct=0.20) is True


def test_cro_persisted_state_integrity_fail_closed(tmp_path: Path):
    """
    Covers all 12 CRO persisted-state integrity scenarios:
    1. First-time init (allowed vs disallowed)
    2. Existing valid state restoration (origin/state schema)
    3. Corrupted JSON (fails closed, file untouched)
    4. Empty existing file (fails closed, file untouched)
    5. Non-dict JSON (fails closed, file untouched)
    6. Missing required fields (fails closed; omitted last_boss_ping never refreshed)
    7. Invalid/future timestamps (fails closed)
    8. Persisted emergency halt survives restart
    9. Expired watchdog stays tripped across restart
    10. Restart after failed state recovery still fails closed
    11. Manager execution with corrupt CRO state aborts without overwriting manager_state.json
    12. Attempted trade authorization cannot proceed after corruption
    """
    import json
    from trading_system.app.risk.cro import read_pretrade_cro_authorization
    from trading_system.scripts.run_manager import execute_manager_cycle

    # 1. First-time initialization: never fabricates last_boss_ping; blocks new entries until check-in
    missing = tmp_path / "missing_cro.json"
    with pytest.raises(RuntimeError, match="FAIL_CLOSED: CRO state file missing"):
        ChiefRiskOfficer(state_file=str(missing), allow_init_if_missing=False)
    fresh = ChiefRiskOfficer(state_file=str(missing), allow_init_if_missing=True)
    assert fresh.state["emergency_halt_active"] is False
    assert fresh.state["last_boss_ping"] is None
    st_fresh = fresh.evaluate_daily_cycle(current_nav=100000.0, as_of_time=datetime.now(timezone.utc))
    assert st_fresh.boss_away_active is True
    assert st_fresh.can_enter_new_trades is False
    assert st_fresh.exposure_scale_factor == 0.0
    # Unauthorized check-in rejected and watchdog stays blocked
    with pytest.raises(PermissionError):
        fresh.register_boss_ping(actor="intruder", authorized_actors=["rain2002"])
    assert fresh.state["last_boss_ping"] is None
    # Authorized human check-in restores eligibility
    fresh.register_boss_ping(timestamp=datetime.now(timezone.utc), actor="rain2002", authorized_actors=["rain2002"])
    st_after_ping = fresh.evaluate_daily_cycle(current_nav=100000.0, as_of_time=datetime.now(timezone.utc))
    assert st_after_ping.boss_away_active is False
    assert st_after_ping.can_enter_new_trades is True

    # 2. Existing valid state restoration
    now = datetime.now(timezone.utc)
    valid_path = tmp_path / "valid_cro.json"
    valid_payload = {
        "high_water_mark": 102618.17,
        "start_of_day_nav": 97371.86,
        "last_calendar_day": now.strftime("%Y-%m-%d"),
        "last_boss_ping": (now - timedelta(days=2)).isoformat(),
        "confirmed_regime": "TRENDING_BULL",
        "last_regime_flip_date": None,
        "emergency_halt_active": False,
        "regime_candidate": None,
        "regime_candidate_count": 0,
    }
    valid_path.write_text(json.dumps(valid_payload), encoding="utf-8")
    loaded = ChiefRiskOfficer(state_file=str(valid_path))
    assert loaded.state["high_water_mark"] == pytest.approx(102618.17)

    # 3. Corrupted JSON (and 10. restart after failed recovery)
    corrupt_path = tmp_path / "corrupt_cro.json"
    corrupt_bytes = b'{"emergency_halt_active": true, "high_water_ma'
    corrupt_path.write_bytes(corrupt_bytes)
    with pytest.raises(RuntimeError, match="FAIL_CLOSED: Corrupt CRO state JSON"):
        ChiefRiskOfficer(state_file=str(corrupt_path))
    with pytest.raises(RuntimeError, match="FAIL_CLOSED: Corrupt CRO state JSON"):
        ChiefRiskOfficer(state_file=str(corrupt_path))
    assert corrupt_path.read_bytes() == corrupt_bytes

    # 4. Empty existing file
    empty_path = tmp_path / "empty_cro.json"
    empty_path.write_bytes(b"")
    with pytest.raises(RuntimeError, match="FAIL_CLOSED: CRO state file is empty"):
        ChiefRiskOfficer(state_file=str(empty_path))
    assert empty_path.read_bytes() == b""

    # 5. Non-dict JSON
    arr_path = tmp_path / "array_cro.json"
    arr_path.write_text("[1, 2, 3]", encoding="utf-8")
    with pytest.raises(RuntimeError, match="FAIL_CLOSED: CRO state root must be a JSON object"):
        ChiefRiskOfficer(state_file=str(arr_path))

    # 6. Missing required fields & omitted last_boss_ping never refreshed
    no_halt_path = tmp_path / "no_halt.json"
    no_halt_path.write_text(json.dumps({"high_water_mark": 100000.0, "start_of_day_nav": 100000.0}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="emergency_halt_active"):
        ChiefRiskOfficer(state_file=str(no_halt_path))

    bad_hwm_path = tmp_path / "bad_hwm.json"
    bad_hwm_path.write_text(json.dumps({"emergency_halt_active": False, "high_water_mark": -1.0, "start_of_day_nav": 100000.0}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="high_water_mark"):
        ChiefRiskOfficer(state_file=str(bad_hwm_path))

    no_ping_path = tmp_path / "no_ping.json"
    no_ping_path.write_text(json.dumps({"emergency_halt_active": False, "high_water_mark": 100000.0, "start_of_day_nav": 100000.0}), encoding="utf-8")
    no_ping_cro = ChiefRiskOfficer(state_file=str(no_ping_path))
    assert no_ping_cro.state["last_boss_ping"] is None
    st_no_ping = no_ping_cro.evaluate_daily_cycle(current_nav=100000.0, as_of_time=now)
    assert st_no_ping.boss_away_active is True
    assert st_no_ping.can_enter_new_trades is False

    # 7. Invalid & future timestamps
    bad_ts_path = tmp_path / "bad_ts.json"
    bad_ts_path.write_text(json.dumps({**valid_payload, "last_boss_ping": "not-a-date"}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="unparseable 'last_boss_ping'"):
        ChiefRiskOfficer(state_file=str(bad_ts_path))

    future_ts_path = tmp_path / "future_ts.json"
    future_ts_path.write_text(json.dumps({**valid_payload, "last_boss_ping": (now + timedelta(days=2)).isoformat()}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="future-dated 'last_boss_ping'"):
        ChiefRiskOfficer(state_file=str(future_ts_path))

    # 7b. Remaining 9-field schema & consistency checks
    bad_cal_path = tmp_path / "bad_cal.json"
    bad_cal_path.write_text(json.dumps({**valid_payload, "last_calendar_day": "2026/12/22"}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="last_calendar_day"):
        ChiefRiskOfficer(state_file=str(bad_cal_path))

    bad_flip_path = tmp_path / "bad_flip.json"
    bad_flip_path.write_text(json.dumps({**valid_payload, "last_regime_flip_date": "not-a-date"}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="last_regime_flip_date"):
        ChiefRiskOfficer(state_file=str(bad_flip_path))

    bad_reg_path = tmp_path / "bad_reg.json"
    bad_reg_path.write_text(json.dumps({**valid_payload, "confirmed_regime": ""}), encoding="utf-8")
    with pytest.raises(RuntimeError, match="confirmed_regime"):
        ChiefRiskOfficer(state_file=str(bad_reg_path))

    inconsistent_cand_path = tmp_path / "inconsistent_cand.json"
    inconsistent_cand_path.write_text(
        json.dumps({**valid_payload, "regime_candidate": None, "regime_candidate_count": 2}),
        encoding="utf-8",
    )
    with pytest.raises(RuntimeError, match="inconsistent regime_candidate=None"):
        ChiefRiskOfficer(state_file=str(inconsistent_cand_path))

    # 8. Persisted emergency halt survives restart
    halt_path = tmp_path / "halt_cro.json"
    halt_path.write_text(json.dumps({**valid_payload, "emergency_halt_active": True}), encoding="utf-8")
    halt_cro = ChiefRiskOfficer(state_file=str(halt_path))
    st_halt = halt_cro.evaluate_daily_cycle(current_nav=100000.0, as_of_time=now)
    assert st_halt.can_enter_new_trades is False
    assert st_halt.exposure_scale_factor == 0.0
    assert st_halt.ladder_level == "EMERGENCY_HALT"

    # 9. Expired watchdog stays tripped across restart
    exp_path = tmp_path / "expired_cro.json"
    exp_path.write_text(json.dumps({**valid_payload, "last_boss_ping": (now - timedelta(days=20)).isoformat()}), encoding="utf-8")
    exp_cro = ChiefRiskOfficer(state_file=str(exp_path))
    st_exp = exp_cro.evaluate_daily_cycle(current_nav=100000.0, as_of_time=now)
    assert st_exp.boss_away_active is True
    assert st_exp.can_enter_new_trades is False

    # 11 & 12. Manager execution with corrupt cro_state.json fails loudly & never authorizes trades
    m_dir = tmp_path / "mgr"
    m_dir.mkdir()
    etf_s = m_dir / "etf_gold_state.json"
    etf_s.write_text(json.dumps({"nav": 78000.0, "cash": 78000.0, "positions": {}, "days_incubated": 30, "last_run_timestamp": now.isoformat(), "last_bar_date": now.strftime("%Y-%m-%d")}), encoding="utf-8")
    bond_s = m_dir / "bond_cash_state.json"
    bond_s.write_text(json.dumps({"nav": 20000.0, "cash": 20000.0, "positions": {}, "days_incubated": 30, "last_run_timestamp": now.isoformat(), "last_bar_date": now.strftime("%Y-%m-%d")}), encoding="utf-8")
    mgr_s = m_dir / "manager_state.json"
    (m_dir / "cro_state.json").write_bytes(corrupt_bytes)
    with pytest.raises(RuntimeError, match="FAIL_CLOSED: Corrupt CRO state JSON"):
        execute_manager_cycle(
            etf_state_path=str(etf_s),
            bond_cash_state_path=str(bond_s),
            manager_state_path=str(mgr_s),
            equity_log_path=str(m_dir / "manager_equity_log.csv"),
            as_of=now,
        )
    assert (m_dir / "cro_state.json").read_bytes() == corrupt_bytes
    assert read_pretrade_cro_authorization(manager_path=str(mgr_s), as_of=now)["authorized"] is False


def test_preflight_cro_authorization_blocks_both_bots_on_invalid_state(tmp_path: Path):
    import json
    from trading_system.app.risk.cro import read_pretrade_cro_authorization, verify_preflight_cro_authorization
    from trading_system.scripts.run_etf_gold_bot import get_pretrade_cro_limits
    from trading_system.scripts.run_bond_cash_bot import get_manager_duration_scale

    now = datetime.now(timezone.utc)
    mgr = tmp_path / "manager_state.json"
    cro_f = tmp_path / "cro_state.json"
    green_mgr = {
        "is_halted": False,
        "is_stale": False,
        "throttle_level": 0,
        "combined_fund_nav": 100000.0,
        "last_update": now.isoformat(),
        "max_duration_scale": 1.0,
        "cro_status": {"can_enter_new_trades": True, "exposure_scale_factor": 1.0, "ladder_level": "NORMAL", "boss_away_active": False},
    }
    valid_cro = {
        "high_water_mark": 100000.0,
        "start_of_day_nav": 100000.0,
        "last_boss_ping": (now - timedelta(days=1)).isoformat(),
        "emergency_halt_active": False,
        "confirmed_regime": "TRENDING_BULL",
        "regime_candidate": None,
        "regime_candidate_count": 0,
    }
    mgr.write_text(json.dumps(green_mgr), encoding="utf-8")

    # 1. Missing cro_state.json blocks both bots despite green manager_state.json
    assert read_pretrade_cro_authorization(str(mgr), as_of=now, cro_state_path=str(cro_f))["reason"] == "MISSING_CRO_STATE"
    assert get_pretrade_cro_limits(str(mgr), as_of=now) == (False, 0.0)
    assert get_manager_duration_scale(str(mgr), as_of=now) == 0.0
    with pytest.raises(RuntimeError, match="MISSING_CRO_STATE"):
        verify_preflight_cro_authorization(str(mgr), str(cro_f), as_of=now)

    # 2. Corrupt cro_state.json blocks both bots & preserves corrupt bytes across restarts
    corrupt = b"{broken"
    cro_f.write_bytes(corrupt)
    with pytest.raises(RuntimeError, match="CORRUPT_OR_INVALID_CRO_STATE"):
        verify_preflight_cro_authorization(str(mgr), str(cro_f), as_of=now)
    with pytest.raises(RuntimeError, match="CORRUPT_OR_INVALID_CRO_STATE"):
        verify_preflight_cro_authorization(str(mgr), str(cro_f), as_of=now)
    assert cro_f.read_bytes() == corrupt
    assert get_pretrade_cro_limits(str(mgr), as_of=now) == (False, 0.0)
    assert get_manager_duration_scale(str(mgr), as_of=now) == 0.0

    # 3. Active emergency halt in cro_state.json blocks both bots despite green manager_state.json
    cro_f.write_text(json.dumps({**valid_cro, "emergency_halt_active": True}), encoding="utf-8")
    assert read_pretrade_cro_authorization(str(mgr), as_of=now, cro_state_path=str(cro_f))["reason"] == "CRO_EMERGENCY_HALT_ACTIVE"
    assert get_pretrade_cro_limits(str(mgr), as_of=now) == (False, 0.0)
    assert get_manager_duration_scale(str(mgr), as_of=now) == 0.0

    # 4. Expired watchdog ping blocks both bots despite green manager_state.json
    cro_f.write_text(json.dumps({**valid_cro, "last_boss_ping": (now - timedelta(days=20)).isoformat()}), encoding="utf-8")
    assert read_pretrade_cro_authorization(str(mgr), as_of=now, cro_state_path=str(cro_f))["reason"] == "CRO_WATCHDOG_EXPIRED"

    # 5. Stale manager_state.json blocks both bots even with valid cro_state.json
    cro_f.write_text(json.dumps(valid_cro), encoding="utf-8")
    mgr.write_text(json.dumps({**green_mgr, "last_update": (now - timedelta(days=5)).isoformat()}), encoding="utf-8")
    assert read_pretrade_cro_authorization(str(mgr), as_of=now, cro_state_path=str(cro_f))["reason"] == "STALE_AUTHORIZATION"

    # 6. Inconsistent manager state (can_enter=True with scale=0.0, or boss_away_active=True) blocked
    mgr.write_text(json.dumps({**green_mgr, "cro_status": {**green_mgr["cro_status"], "exposure_scale_factor": 0.0}}), encoding="utf-8")
    assert read_pretrade_cro_authorization(str(mgr), as_of=now, cro_state_path=str(cro_f))["reason"] == "MANAGER_CRO_INCONSISTENT_SCALE"
    mgr.write_text(json.dumps({**green_mgr, "cro_status": {**green_mgr["cro_status"], "boss_away_active": True}}), encoding="utf-8")
    assert read_pretrade_cro_authorization(str(mgr), as_of=now, cro_state_path=str(cro_f))["reason"] == "MANAGER_CRO_INCONSISTENT_HALT_OR_WATCHDOG"

    # 6b. Manager NORMAL/1.0 disagrees with CRO drawdown freeze (-25% DD) or throttle (-12% DD)
    mgr.write_text(json.dumps({**green_mgr, "combined_fund_nav": 75000.0}), encoding="utf-8")
    cro_f.write_text(json.dumps({**valid_cro, "high_water_mark": 100000.0, "start_of_day_nav": 75000.0}), encoding="utf-8")
    assert read_pretrade_cro_authorization(str(mgr), as_of=now, cro_state_path=str(cro_f))["reason"] == "MANAGER_CRO_FREEZE_DISAGREEMENT"
    mgr.write_text(json.dumps({**green_mgr, "combined_fund_nav": 88000.0}), encoding="utf-8")
    cro_f.write_text(json.dumps({**valid_cro, "high_water_mark": 100000.0, "start_of_day_nav": 88000.0}), encoding="utf-8")
    assert read_pretrade_cro_authorization(str(mgr), as_of=now, cro_state_path=str(cro_f))["reason"] == "MANAGER_CRO_SCALE_DISAGREEMENT"

    # 6b2. Missing or materially inconsistent NAV between manager_state.json and cro_state.json fails closed
    cro_f.write_text(json.dumps(valid_cro), encoding="utf-8")
    no_nav_mgr = {k: v for k, v in green_mgr.items() if k != "combined_fund_nav"}
    mgr.write_text(json.dumps(no_nav_mgr), encoding="utf-8")
    assert read_pretrade_cro_authorization(str(mgr), as_of=now, cro_state_path=str(cro_f))["reason"] == "MISSING_OR_INVALID_MANAGER_NAV"
    mgr.write_text(json.dumps({**green_mgr, "combined_fund_nav": 95000.0}), encoding="utf-8")
    assert read_pretrade_cro_authorization(str(mgr), as_of=now, cro_state_path=str(cro_f))["reason"] == "MANAGER_CRO_NAV_INCONSISTENT"

    # 6c. Inconsistent CRO schema (regime_candidate=None with count>0) blocked
    cro_f.write_text(json.dumps({**valid_cro, "regime_candidate": None, "regime_candidate_count": 2}), encoding="utf-8")
    assert read_pretrade_cro_authorization(str(mgr), as_of=now, cro_state_path=str(cro_f))["reason"] == "CORRUPT_OR_INVALID_CRO_STATE"

    # 7. Fully valid & consistent pair passes preflight
    cro_f.write_text(json.dumps(valid_cro), encoding="utf-8")
    mgr.write_text(json.dumps(green_mgr), encoding="utf-8")
    auth_ok = verify_preflight_cro_authorization(str(mgr), str(cro_f), as_of=now)
    assert auth_ok["authorized"] is True
    assert auth_ok["can_enter_new_trades"] is True
    assert auth_ok["exposure_scale_factor"] == 1.0


def test_cro_drawdown_threshold_boundaries(tmp_path: Path):
    """Tests values immediately above, exactly at, and immediately below every CRO DD threshold."""
    import json
    from trading_system.app.risk.cro import read_pretrade_cro_authorization

    now = datetime.now(timezone.utc)
    cases = [
        # (nav on 100k HWM, expected_ladder, expected_scale, expected_can_enter)
        (90010.0, "NORMAL", 1.0, True),                # -9.99% (above -10%)
        (90000.0, "LADDER_STEP_1_LYNCH", 0.70, True),  # -10.00% (at -10%)
        (89990.0, "LADDER_STEP_1_LYNCH", 0.70, True),  # -10.01% (below -10%)
        (82010.0, "LADDER_STEP_1_LYNCH", 0.70, True),  # -17.99% (above -18%)
        (82000.0, "LADDER_STEP_2_BUFFETT", 0.10, True),# -18.00% (at -18%)
        (81990.0, "LADDER_STEP_2_BUFFETT", 0.10, True),# -18.01% (below -18%)
        (76010.0, "LADDER_STEP_2_BUFFETT", 0.10, True),# -23.99% (above -24%)
        (76000.0, "LADDER_STEP_3_FREEZE", 0.0, False), # -24.00% (at -24%)
        (75990.0, "LADDER_STEP_3_FREEZE", 0.0, False), # -24.01% (below -24%)
        (70010.0, "LADDER_STEP_3_FREEZE", 0.0, False), # -29.99% (above -30%)
        (70000.0, "EMERGENCY_HALT", 0.0, False),       # -30.00% (at -30%)
        (69990.0, "EMERGENCY_HALT", 0.0, False),       # -30.01% (below -30%)
    ]
    for idx, (nav, exp_ladder, exp_scale, exp_enter) in enumerate(cases):
        c_path = tmp_path / f"cro_b_{idx}.json"
        m_path = tmp_path / f"mgr_b_{idx}.json"
        cro = ChiefRiskOfficer(state_file=str(c_path))
        cro.register_boss_ping(timestamp=now, actor="boss", authorized_actors=["boss"])
        cro.state["high_water_mark"] = 100000.0
        cro.state["start_of_day_nav"] = nav
        cro.state["last_calendar_day"] = now.strftime("%Y-%m-%d")
        cro._save_state()

        st = cro.evaluate_daily_cycle(current_nav=nav, as_of_time=now)
        assert st.ladder_level == exp_ladder, f"NAV={nav}: got {st.ladder_level}"
        assert st.exposure_scale_factor == pytest.approx(exp_scale), f"NAV={nav}: got {st.exposure_scale_factor}"
        assert st.can_enter_new_trades is exp_enter, f"NAV={nav}: got {st.can_enter_new_trades}"

        # Verify pre-trade auth rejects manager claiming scale=1.0 whenever DD <= -10%
        m_path.write_text(
            json.dumps(
                {
                    "is_halted": False,
                    "is_stale": False,
                    "throttle_level": 0,
                    "combined_fund_nav": nav,
                    "max_duration_scale": 1.0,
                    "last_update": now.isoformat(),
                    "cro_status": {"can_enter_new_trades": True, "exposure_scale_factor": 1.0},
                }
            ),
            encoding="utf-8",
        )
        res = read_pretrade_cro_authorization(str(m_path), as_of=now, cro_state_path=str(c_path))
        if exp_scale == 1.0:
            assert res["authorized"] is True
        else:
            assert res["authorized"] is False, f"NAV={nav} should have rejected manager scale=1.0"
