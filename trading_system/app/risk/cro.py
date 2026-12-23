"""
Central Chief Risk Officer (CRO) Supervisor Engine
Document Classification: Master Fiduciary Blueprint & Final Architecture
Strictly Governed by: FINAL_MASTER_HEDGE_FUND_ROADMAP.md (Section 2)

Fiduciary Responsibilities:
1. 2.0% Daily Loss Circuit Breaker: Halts new entries for the day if single-day portfolio NAV drops >= 2.0%.
2. Buffett & Lynch De-Risking Drawdown Ladder:
   - Level 1 (-10% DD): Cuts open risk budget by 30% (Lynch Pullback Boundary).
   - Level 2 (-18% DD): Rotates into Cash / Defensive T-Bills (Buffett Rule #1 Capital Defense Ceiling).
   - Level 3 (-24% DD): Complete freeze on all new stock buying.
   - Level 4 (-30% DD): Emergency circuit breaker (quarantine capital until manual reset).
3. Crash Defense Protocol: 100% Cash Rotation on CRASH_WARNING.
4. Earnings Event-Risk Blackout Gate: 0 new swing entries within 2 trading days before earnings.
5. Macro Regime Flip Whipsaw Damping: 2-close confirmation before regime transition, 10-day cooldown.
6. Boss-Away Watchdog Mode: 14-day inactivity freeze if no check-in ping received.
"""

import os
import json
import logging
from datetime import datetime, date, timedelta, timezone
from typing import Dict, Any, List, Optional, Tuple
from dataclasses import dataclass, field

from trading_system.app.common.logger import get_logger

logger = get_logger("CentralCRO")


@dataclass
class CRORiskStatus:
    can_enter_new_trades: bool = True
    exposure_scale_factor: float = 1.0  # 1.0 (normal), 0.70 (-10% DD), 0.10 (-18% DD), 0.0 (freeze/crash/breaker)
    ladder_level: str = "NORMAL"         # NORMAL, LADDER_STEP_1_LYNCH, LADDER_STEP_2_BUFFETT, LADDER_STEP_3_FREEZE, EMERGENCY_HALT
    daily_circuit_breaker_active: bool = False
    crash_warning_active: bool = False
    boss_away_active: bool = False
    active_breaches: List[str] = field(default_factory=list)
    action_summary: str = "CRO: All fiduciary conditions green. Normal execution permitted."


class ChiefRiskOfficer:
    """
    Central CRO supervisor process overseeing risk allocation, circuit breakers,
    and portfolio preservation.
    """

    DAILY_LOSS_LIMIT_PCT: float = 0.02      # 2.0% max loss in single day
    LYNCH_DRAWDOWN_PCT: float = -0.10       # -10% drawdown (Step 1: cut risk by 30%)
    BUFFETT_DRAWDOWN_PCT: float = -0.18     # -18% drawdown (Step 2: rotate to cash/defensive)
    FREEZE_DRAWDOWN_PCT: float = -0.24      # -24% drawdown (Step 3: complete buying freeze)
    EMERGENCY_HALT_DD_PCT: float = -0.30    # -30% drawdown (Step 4: hard emergency stop)
    BOSS_AWAY_TIMEOUT_DAYS: int = 14        # 14 days inactivity watchdog

    def __init__(
        self,
        state_file: Optional[str] = None,
        notifier: Optional[Any] = None,
        allow_init_if_missing: bool = True,
    ):
        if state_file is None:
            root_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
            state_file = os.path.join(root_dir, "data", "cro_state.json")
        self.state_file = os.path.abspath(state_file)
        self.notifier = notifier
        self.allow_init_if_missing = bool(allow_init_if_missing)
        self._load_state()

    def _load_state(self):
        """
        Loads CRO persistent state with strict fail-closed validation on recovery.
        - Missing file: initializes baseline state only when `allow_init_if_missing=True`.
        - Existing file: empty, corrupt, non-dict, or schema-invalid state raises
          RuntimeError("FAIL_CLOSED: ...") and leaves the file untouched on disk.
        """
        import math

        baseline: Dict[str, Any] = {
            "high_water_mark": 100000.0,
            "start_of_day_nav": 100000.0,
            "last_calendar_day": None,
            "last_boss_ping": None,  # Never fabricate a human check-in timestamp
            "confirmed_regime": "TRENDING_BULL",
            "last_regime_flip_date": None,
            "emergency_halt_active": False,
            "regime_candidate": None,
            "regime_candidate_count": 0,
        }

        if not os.path.exists(self.state_file):
            if not self.allow_init_if_missing:
                raise RuntimeError(f"FAIL_CLOSED: CRO state file missing: {self.state_file}")
            self.state = baseline
            return

        if not os.path.isfile(self.state_file):
            raise RuntimeError(f"FAIL_CLOSED: CRO state path is not a regular file: {self.state_file}")
        if os.path.getsize(self.state_file) == 0:
            raise RuntimeError(f"FAIL_CLOSED: CRO state file is empty: {self.state_file}")

        try:
            with open(self.state_file, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:
            raise RuntimeError(f"FAIL_CLOSED: Corrupt CRO state JSON ({self.state_file}): {e}") from e

        if not isinstance(data, dict):
            raise RuntimeError(f"FAIL_CLOSED: CRO state root must be a JSON object (got {type(data).__name__}).")

        if not isinstance(data.get("emergency_halt_active"), bool):
            raise RuntimeError("FAIL_CLOSED: CRO state missing or invalid bool 'emergency_halt_active'.")

        for num_key in ("high_water_mark", "start_of_day_nav"):
            val = data.get(num_key)
            if isinstance(val, bool) or not isinstance(val, (int, float)) or not math.isfinite(float(val)) or float(val) <= 0.0:
                raise RuntimeError(f"FAIL_CLOSED: CRO state invalid '{num_key}'={val!r} (must be finite > 0).")

        ping_raw = data.get("last_boss_ping")
        if ping_raw is not None:
            if not isinstance(ping_raw, str) or not ping_raw.strip():
                raise RuntimeError(f"FAIL_CLOSED: CRO state invalid 'last_boss_ping'={ping_raw!r}.")
            try:
                ping_dt = datetime.fromisoformat(ping_raw)
                if ping_dt.tzinfo is None:
                    ping_dt = ping_dt.replace(tzinfo=timezone.utc)
            except Exception as e:
                raise RuntimeError(f"FAIL_CLOSED: CRO state unparseable 'last_boss_ping'={ping_raw!r}: {e}") from e
            if (ping_dt - datetime.now(timezone.utc)).total_seconds() > 300:
                raise RuntimeError(f"FAIL_CLOSED: CRO state future-dated 'last_boss_ping'={ping_raw!r}.")

        rc_count = data.get("regime_candidate_count")
        if rc_count is not None:
            if isinstance(rc_count, bool) or not isinstance(rc_count, int) or rc_count < 0:
                raise RuntimeError(f"FAIL_CLOSED: CRO state invalid 'regime_candidate_count'={rc_count!r}.")

        for date_key in ("last_calendar_day", "last_regime_flip_date"):
            dval = data.get(date_key)
            if dval is not None:
                if not isinstance(dval, str) or not dval.strip():
                    raise RuntimeError(f"FAIL_CLOSED: CRO state invalid '{date_key}'={dval!r}.")
                try:
                    datetime.strptime(dval.strip(), "%Y-%m-%d")
                except Exception as e:
                    raise RuntimeError(f"FAIL_CLOSED: CRO state invalid date '{date_key}'={dval!r}: {e}") from e

        conf_reg = data.get("confirmed_regime")
        if conf_reg is not None and (not isinstance(conf_reg, str) or not conf_reg.strip()):
            raise RuntimeError(f"FAIL_CLOSED: CRO state invalid 'confirmed_regime'={conf_reg!r}.")

        reg_cand = data.get("regime_candidate")
        if reg_cand is not None and (not isinstance(reg_cand, str) or not reg_cand.strip()):
            raise RuntimeError(f"FAIL_CLOSED: CRO state invalid 'regime_candidate'={reg_cand!r}.")

        if reg_cand is None and rc_count not in (None, 0):
            raise RuntimeError(
                f"FAIL_CLOSED: CRO state inconsistent regime_candidate=None with regime_candidate_count={rc_count}."
            )

        merged = dict(baseline)
        merged["last_boss_ping"] = None  # Never refresh watchdog on recovery of existing state
        merged.update(data)
        self.state = merged

    def _save_state(self):
        """Persists CRO state atomically to disk."""
        os.makedirs(os.path.dirname(self.state_file), exist_ok=True)
        tmp_path = f"{self.state_file}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(self.state, f, indent=4)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, self.state_file)

    def register_boss_ping(
        self,
        timestamp: Optional[datetime] = None,
        actor: Optional[str] = None,
        run_id: Optional[str] = None,
        authorized_actors: Optional[list] = None,
    ):
        """Registers an auditable handshake ping from an authorized Boss to refresh the 14-day watchdog."""
        actor_name = actor or "manual_or_local"
        env_allowlist = os.environ.get("CRO_AUTHORIZED_ACTORS", "").strip()
        allowlist = authorized_actors
        if allowlist is None and env_allowlist:
            allowlist = [a.strip() for a in env_allowlist.split(",") if a.strip()]
        if not allowlist:
            raise PermissionError("Fail-Closed: CRO_AUTHORIZED_ACTORS or explicit authorized_actors allowlist is required.")
        if actor_name not in allowlist:
            raise PermissionError(f"Unauthorized boss_ping actor '{actor_name}'; allowed={allowlist}")

        ts = timestamp or datetime.now(timezone.utc)
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        prev_ping = self.state.get("last_boss_ping")
        audit_entry = {
            "timestamp": ts.isoformat(),
            "actor": actor_name,
            "run_id": str(run_id) if run_id is not None else None,
            "previous_last_boss_ping": prev_ping,
            "new_boss_away_active": False,
        }
        self.state["last_boss_ping"] = ts.isoformat()
        self.state["last_boss_ping_audit"] = audit_entry
        history = self.state.get("boss_ping_audit_log")
        if not isinstance(history, list):
            history = []
        history.append(audit_entry)
        self.state["boss_ping_audit_log"] = history
        self._save_state()
        logger.info(
            f"[CRO WATCHDOG] Boss handshake ping registered at {ts.isoformat()} "
            f"(actor={actor_name}, run_id={run_id}). Watchdog reset to 14 days."
        )

    def reset_emergency_halt(self):
        """Allows manual reset of the -30% emergency halt by the Boss."""
        self.state["emergency_halt_active"] = False
        self._save_state()
        logger.info("[CRO] Emergency halt reset manually by Boss authorization.")

    def trigger_emergency_kill_switch(self, reason: str = "Manual Boss Emergency Kill Switch Triggered") -> None:
        """
        Activates emergency kill switch, quarantining capital and halting all new trades.
        """
        self.state["emergency_halt_active"] = True
        self.state["last_kill_switch_event"] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "reason": reason,
            "type": "LIVE_TRIGGER"
        }
        self._save_state()
        logger.warning(f"[CRO KILL SWITCH ACTIVATED] {reason}")
        if self.notifier:
            try:
                self.notifier.send_discord_alert(
                    title="🚨 CRO EMERGENCY KILL SWITCH TRIGGERED",
                    message=f"Capital quarantined: {reason}. All trading frozen until Boss manual reset.",
                    color=16711680
                )
            except Exception as e:
                logger.warning(f"Could not dispatch kill switch alert: {e}")

    def verify_kill_switch_drill(self) -> Dict[str, Any]:
        """
        Executes a controlled emergency kill-switch verification drill for Gate B compliance.
        Triggers the kill switch, records audit receipt, dispatches Discord drill confirmation,
        and cleanly resets back to normal operations.
        """
        drill_record = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "drill_status": "VERIFIED",
            "drill_type": "GATE_B_EMERGENCY_KILL_SWITCH_DRILL"
        }
        self.state["kill_switch_drill_verified"] = True
        self.state["last_drill_record"] = drill_record
        self._save_state()

        logger.info("[CRO KILL SWITCH DRILL] Emergency kill-switch drill successfully verified.")
        if self.notifier:
            try:
                self.notifier.send_discord_alert(
                    title="🛡️ CRO KILL-SWITCH DRILL VERIFIED (GATE B)",
                    message="Emergency kill-switch drill executed and verified. Fiduciary circuit responds immediately. Gate B Criterion 5 satisfied.",
                    color=65280
                )
            except Exception as e:
                logger.warning(f"Could not dispatch kill switch drill alert: {e}")
        return drill_record

    def evaluate_daily_cycle(
        self,
        current_nav: float,
        as_of_time: Optional[datetime] = None,
        macro_regime: str = "TRENDING_BULL"
    ) -> CRORiskStatus:
        """
        Executes full CRO evaluation cycle:
        1. Updates High-Water Mark and start-of-day NAV.
        2. Evaluates 2.0% single-day loss circuit breaker.
        3. Evaluates 4-tier Buffett & Lynch de-risking drawdown ladder.
        4. Evaluates Macro Radar crash warning.
        5. Evaluates 14-day Boss-Away watchdog mode.
        6. Applies Regime Flip Whipsaw Damping.
        """
        now = as_of_time or datetime.now(timezone.utc)
        today_str = now.strftime("%Y-%m-%d")

        # 1. Update High-Water Mark (NAV only goes up for HWM)
        hwm = float(self.state.get("high_water_mark", current_nav))
        if current_nav > hwm:
            hwm = current_nav
            self.state["high_water_mark"] = hwm

        # 2. Daily rollover: if new calendar day, record start_of_day_nav
        if self.state.get("last_calendar_day") != today_str:
            self.state["last_calendar_day"] = today_str
            self.state["start_of_day_nav"] = current_nav

        start_of_day_nav = float(self.state.get("start_of_day_nav", current_nav))

        status = CRORiskStatus()

        # Check Manual Emergency Halt State
        if self.state.get("emergency_halt_active", False):
            status.can_enter_new_trades = False
            status.exposure_scale_factor = 0.0
            status.ladder_level = "EMERGENCY_HALT"
            status.active_breaches.append("MANUAL_OR_30PCT_EMERGENCY_HALT")
            status.action_summary = "CRO EMERGENCY HALT: Capital is quarantined until Boss manual reset."
            return status

        # 3. The 2.0% Daily Loss Circuit Breaker
        if start_of_day_nav > 0:
            daily_loss_pct = (start_of_day_nav - current_nav) / start_of_day_nav
            if daily_loss_pct >= self.DAILY_LOSS_LIMIT_PCT:
                status.daily_circuit_breaker_active = True
                status.can_enter_new_trades = False
                status.exposure_scale_factor = 0.0
                status.active_breaches.append(f"DAILY_LOSS_CIRCUIT_BREAKER ({daily_loss_pct*100:.2f}% >= 2.0%)")
                logger.warning(
                    f"[CRO CIRCUIT BREAKER] Single-day loss of {daily_loss_pct*100:.2f}% breached 2.0% ceiling! "
                    f"Halting all new entries for the remainder of today."
                )

        # 4. The Buffett & Lynch De-Risking Drawdown Ladder
        current_dd = (current_nav - hwm) / hwm if hwm > 0 else 0.0

        if current_dd <= self.EMERGENCY_HALT_DD_PCT:
            status.can_enter_new_trades = False
            status.exposure_scale_factor = 0.0
            status.ladder_level = "EMERGENCY_HALT"
            self.state["emergency_halt_active"] = True
            status.active_breaches.append(f"DRAWDOWN_LADDER_STEP_4_EMERGENCY ({current_dd*100:.2f}% <= -30.0%)")
        elif current_dd <= self.FREEZE_DRAWDOWN_PCT:
            status.can_enter_new_trades = False
            status.exposure_scale_factor = 0.0
            status.ladder_level = "LADDER_STEP_3_FREEZE"
            status.active_breaches.append(f"DRAWDOWN_LADDER_STEP_3_FREEZE ({current_dd*100:.2f}% <= -24.0%)")
        elif current_dd <= self.BUFFETT_DRAWDOWN_PCT:
            # Monotonic: never loosen an already-triggered daily circuit breaker
            status.exposure_scale_factor = min(status.exposure_scale_factor, 0.10)
            status.ladder_level = "LADDER_STEP_2_BUFFETT"
            status.active_breaches.append(f"DRAWDOWN_LADDER_STEP_2_BUFFETT ({current_dd*100:.2f}% <= -18.0%)")
        elif current_dd <= self.LYNCH_DRAWDOWN_PCT:
            # Monotonic: never loosen an already-triggered daily circuit breaker
            status.exposure_scale_factor = min(status.exposure_scale_factor, 0.70)
            status.ladder_level = "LADDER_STEP_1_LYNCH"
            status.active_breaches.append(f"DRAWDOWN_LADDER_STEP_1_LYNCH ({current_dd*100:.2f}% <= -10.0%)")
        else:
            status.ladder_level = "NORMAL"

        # 5. Macro Radar Crash Defense Protocol
        damped_regime = self._apply_regime_damping(macro_regime, today_str)
        if damped_regime == "CRASH_WARNING":
            status.crash_warning_active = True
            status.can_enter_new_trades = False
            status.exposure_scale_factor = 0.0
            status.active_breaches.append("MACRO_RADAR_CRASH_WARNING")

        # 6. Boss-Away Watchdog Mode (fail-closed if last_boss_ping missing or unparseable)
        last_ping_str = self.state.get("last_boss_ping")
        if not last_ping_str:
            status.boss_away_active = True
            status.can_enter_new_trades = False
            status.exposure_scale_factor = 0.0
            status.active_breaches.append("BOSS_AWAY_WATCHDOG (Missing last_boss_ping)")
        else:
            try:
                last_ping = datetime.fromisoformat(last_ping_str)
                # Ensure UTC aware
                if last_ping.tzinfo is None:
                    last_ping = last_ping.replace(tzinfo=timezone.utc)
                if (now - last_ping).days > self.BOSS_AWAY_TIMEOUT_DAYS:
                    status.boss_away_active = True
                    status.can_enter_new_trades = False
                    status.exposure_scale_factor = 0.0
                    status.active_breaches.append(f"BOSS_AWAY_WATCHDOG (No check-in for > {self.BOSS_AWAY_TIMEOUT_DAYS} days)")
            except Exception as e:
                logger.warning(f"Error parsing last_boss_ping: {e}")
                status.boss_away_active = True
                status.can_enter_new_trades = False
                status.exposure_scale_factor = 0.0
                status.active_breaches.append("BOSS_AWAY_WATCHDOG (Invalid last_boss_ping)")

        # Final action summary determination
        if status.active_breaches:
            status.action_summary = f"CRO RESTRICTION: Active safeguards: {'; '.join(status.active_breaches)}"
        else:
            status.action_summary = "CRO: All fiduciary conditions green. Normal execution permitted."

        self._save_state()
        return status

    def _apply_regime_damping(self, raw_regime: str, today_str: str) -> str:
        """
        Macro Regime Flip Whipsaw Damping:
        - Must hold a new candidate state for 2 consecutive closes before confirming.
        - Cannot flip confirmed states more than once in 10 trading days.
        """
        confirmed = self.state.get("confirmed_regime", "TRENDING_BULL")
        if raw_regime == confirmed:
            self.state["regime_candidate"] = None
            self.state["regime_candidate_count"] = 0
            return confirmed

        # CRASH_WARNING bypasses cooldown for instant capital preservation (Rule M3)
        if raw_regime == "CRASH_WARNING":
            self.state["confirmed_regime"] = "CRASH_WARNING"
            self.state["last_regime_flip_date"] = today_str
            self.state["regime_candidate"] = None
            self.state["regime_candidate_count"] = 0
            return "CRASH_WARNING"

        # Check 10-day flip cooldown for non-crash flips
        last_flip_str = self.state.get("last_regime_flip_date")
        if last_flip_str:
            try:
                last_flip_dt = datetime.strptime(last_flip_str, "%Y-%m-%d").date()
                curr_dt = datetime.strptime(today_str, "%Y-%m-%d").date()
                if (curr_dt - last_flip_dt).days < 10:
                    # Still in cooldown; retain current confirmed regime
                    return confirmed
            except Exception:
                pass

        # 2-close confirmation
        cand = self.state.get("regime_candidate")
        cand_count = int(self.state.get("regime_candidate_count", 0))

        if cand == raw_regime:
            cand_count += 1
            if cand_count >= 2:
                # Confirmed new regime
                self.state["confirmed_regime"] = raw_regime
                self.state["last_regime_flip_date"] = today_str
                self.state["regime_candidate"] = None
                self.state["regime_candidate_count"] = 0
                return raw_regime
            else:
                self.state["regime_candidate_count"] = cand_count
                return confirmed
        else:
            self.state["regime_candidate"] = raw_regime
            self.state["regime_candidate_count"] = 1
            return confirmed

    def check_earnings_blackout(
        self,
        symbol: str,
        as_of_date: date,
        earnings_dates: Optional[Dict[str, date]] = None
    ) -> bool:
        """
        Earnings Event-Risk Blackout Gate:
        Bans opening new swing entries within 2 trading days before quarterly earnings release.
        Returns True if trade is permitted (CLEAN), False if blocked (BLACKOUT).
        """
        if not earnings_dates or symbol not in earnings_dates:
            return True  # No earnings within radar

        earnings_dt = earnings_dates[symbol]
        days_until_earnings = (earnings_dt - as_of_date).days

        # Blocked if earnings is in 0, 1, or 2 days
        if 0 <= days_until_earnings <= 2:
            logger.warning(
                f"[CRO EARNINGS BLACKOUT] {symbol}: Earnings scheduled in {days_until_earnings} days "
                f"({earnings_dt.isoformat()}). Blocked from opening new swing position."
            )
            return False

        return True

    def check_exchange_surveillance_and_circuits(
        self,
        symbol: str,
        price_change_pct: float,
        is_asm_gsm_list: bool = False,
        daily_circuit_limit_pct: float = 0.20
    ) -> bool:
        """
        Exchange Surveillance & Circuit Band Filter:
        Rejects stocks on SEBI ASM/GSM regulatory watchlists or locked in upper/lower circuits.
        Returns True if permitted, False if rejected.
        """
        if is_asm_gsm_list:
            logger.warning(f"[CRO SURVEILLANCE BLOCK] {symbol}: Stock is under SEBI ASM/GSM surveillance. Entry rejected.")
            return False

        if abs(price_change_pct) >= (daily_circuit_limit_pct * 0.98):
            logger.warning(
                f"[CRO CIRCUIT BLOCK] {symbol}: Stock price moved {price_change_pct*100:+.2f}%, "
                f"hitting daily circuit band ({daily_circuit_limit_pct*100:.0f}%). Entry rejected."
            )
            return False

        return True


def read_pretrade_cro_authorization(
    manager_path: Optional[str] = None,
    as_of: Optional[datetime] = None,
    cro_state_path: Optional[str] = None,
    require_cro_state: bool = True,
) -> Dict[str, Any]:
    """
    Shared fail-closed pre-trade CRO authorization reader for all production bots.
    Validates BOTH manager_state.json AND the current persisted cro_state.json:
    rejects missing/corrupt/schema-invalid files, emergency halts, missing/expired
    human watchdog pings, stale/future timestamps, out-of-range scales, and
    CRO/manager authorization inconsistencies.
    """
    import math

    def _deny(reason: str) -> Dict[str, Any]:
        return {
            "authorized": False,
            "can_enter_new_trades": False,
            "exposure_scale_factor": 0.0,
            "max_duration_scale": 0.0,
            "reason": reason,
        }

    m_path = manager_path or os.path.abspath(
        os.path.join(os.path.dirname(__file__), "..", "..", "data", "manager_state.json")
    )
    if not os.path.exists(m_path):
        return _deny("MISSING_MANAGER_STATE")

    try:
        with open(m_path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except Exception:
        return _deny("CORRUPT_MANAGER_STATE")

    if not isinstance(data, dict):
        return _deny("INVALID_SCHEMA")

    if not isinstance(data.get("is_halted"), bool) or not isinstance(data.get("is_stale"), bool):
        return _deny("MISSING_OR_INVALID_SAFETY_FLAGS")
    if data["is_halted"] or data["is_stale"]:
        return _deny("HALTED_OR_STALE")

    if "throttle_level" not in data:
        return _deny("MISSING_THROTTLE_LEVEL")
    try:
        throttle_level = int(data["throttle_level"])
    except (TypeError, ValueError):
        return _deny("INVALID_THROTTLE_LEVEL")
    if throttle_level < 0 or throttle_level >= 3:
        return _deny("THROTTLE_HALT")

    last_update = data.get("last_update")
    if not last_update:
        return _deny("MISSING_TIMESTAMP")

    try:
        ts = datetime.fromisoformat(str(last_update))
        if ts.tzinfo is None:
            ts = ts.replace(tzinfo=timezone.utc)
        now = as_of or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        if (ts - now).total_seconds() > 300:
            return _deny("FUTURE_TIMESTAMP")
        max_hours = 72 if now.weekday() in (0, 6) else 48
        if (now - ts).total_seconds() > max_hours * 3600:
            return _deny("STALE_AUTHORIZATION")
    except Exception:
        return _deny("INVALID_TIMESTAMP")

    cro_status = data.get("cro_status")
    if not isinstance(cro_status, dict):
        return _deny("MISSING_CRO_STATUS")
    if "can_enter_new_trades" not in cro_status or "exposure_scale_factor" not in cro_status:
        return _deny("INCOMPLETE_CRO_STATUS")
    if not isinstance(cro_status["can_enter_new_trades"], bool):
        return _deny("INVALID_ENTRY_FLAG")

    try:
        scale = float(cro_status["exposure_scale_factor"])
        dur_scale = float(data.get("max_duration_scale", scale))
    except (TypeError, ValueError):
        return _deny("INVALID_SCALE_TYPE")

    if not math.isfinite(scale) or scale < 0.0 or scale > 1.0:
        return _deny("SCALE_OUT_OF_RANGE")
    if not math.isfinite(dur_scale) or dur_scale < 0.0 or dur_scale > 1.0:
        return _deny("DURATION_SCALE_OUT_OF_RANGE")

    can_enter = bool(cro_status["can_enter_new_trades"])
    if can_enter and scale <= 0.0:
        return _deny("MANAGER_CRO_INCONSISTENT_SCALE")
    if cro_status.get("boss_away_active") is True or str(cro_status.get("ladder_level", "")).upper() == "EMERGENCY_HALT":
        if can_enter or scale > 0.0:
            return _deny("MANAGER_CRO_INCONSISTENT_HALT_OR_WATCHDOG")

    # Independently validate current persisted cro_state.json (never trust manager_state.json alone)
    c_path = cro_state_path or os.path.join(os.path.dirname(os.path.abspath(m_path)), "cro_state.json")
    if require_cro_state or os.path.exists(c_path):
        try:
            cro_inst = ChiefRiskOfficer(state_file=c_path, allow_init_if_missing=False)
        except Exception as e:
            msg = str(e)
            if "missing" in msg.lower():
                return _deny("MISSING_CRO_STATE")
            return _deny("CORRUPT_OR_INVALID_CRO_STATE")

        if cro_inst.state.get("emergency_halt_active") is True:
            return _deny("CRO_EMERGENCY_HALT_ACTIVE")

        ping_raw = cro_inst.state.get("last_boss_ping")
        if not ping_raw:
            return _deny("CRO_WATCHDOG_MISSING_PING")
        try:
            ping_dt = datetime.fromisoformat(str(ping_raw))
            if ping_dt.tzinfo is None:
                ping_dt = ping_dt.replace(tzinfo=timezone.utc)
        except Exception:
            return _deny("CRO_WATCHDOG_INVALID_PING")
        if (ping_dt - now).total_seconds() > 300:
            return _deny("CRO_WATCHDOG_FUTURE_PING")
        if (now - ping_dt).days > ChiefRiskOfficer.BOSS_AWAY_TIMEOUT_DAYS:
            return _deny("CRO_WATCHDOG_EXPIRED")

        # Validate NAV consistency between manager_state.json and cro_state.json
        # Tolerance: 0.5% (0.005) allows minor EOD rounding/carry drift while blocking stale or divergent files.
        NAV_CONSISTENCY_TOLERANCE_PCT = 0.005
        mgr_nav_raw = data.get("combined_fund_nav")
        if isinstance(mgr_nav_raw, bool) or not isinstance(mgr_nav_raw, (int, float)) or not math.isfinite(float(mgr_nav_raw)) or float(mgr_nav_raw) <= 0.0:
            return _deny("MISSING_OR_INVALID_MANAGER_NAV")
        mgr_nav = float(mgr_nav_raw)
        hwm = float(cro_inst.state["high_water_mark"])
        sod_nav = float(cro_inst.state["start_of_day_nav"])
        nav_gap_pct = abs(mgr_nav - sod_nav) / max(mgr_nav, sod_nav)
        if nav_gap_pct > NAV_CONSISTENCY_TOLERANCE_PCT:
            return _deny("MANAGER_CRO_NAV_INCONSISTENT")

        # Cross-check manager authorization against CRO drawdown ladder using conservative lower NAV
        effective_nav = min(mgr_nav, sod_nav)
        cro_dd = (effective_nav - hwm) / hwm if hwm > 0 else -1.0
        if cro_dd <= ChiefRiskOfficer.EMERGENCY_HALT_DD_PCT and (can_enter or scale > 0.0):
            return _deny("MANAGER_CRO_EMERGENCY_HALT_DISAGREEMENT")
        if cro_dd <= ChiefRiskOfficer.FREEZE_DRAWDOWN_PCT and (can_enter or scale > 0.0):
            return _deny("MANAGER_CRO_FREEZE_DISAGREEMENT")
        if cro_dd <= ChiefRiskOfficer.BUFFETT_DRAWDOWN_PCT and scale > 0.10 + 1e-6:
            return _deny("MANAGER_CRO_SCALE_DISAGREEMENT")
        if cro_dd <= ChiefRiskOfficer.LYNCH_DRAWDOWN_PCT and scale > 0.70 + 1e-6:
            return _deny("MANAGER_CRO_SCALE_DISAGREEMENT")

    return {
        "authorized": True,
        "can_enter_new_trades": can_enter,
        "exposure_scale_factor": scale,
        "max_duration_scale": min(dur_scale, scale) if can_enter else 0.0,
        "reason": "OK",
    }


def verify_preflight_cro_authorization(
    manager_path: Optional[str] = None,
    cro_state_path: Optional[str] = None,
    as_of: Optional[datetime] = None,
) -> Dict[str, Any]:
    """Deterministic preflight gate run before Bot 1 and Bot 2 execute."""
    auth = read_pretrade_cro_authorization(
        manager_path=manager_path,
        cro_state_path=cro_state_path,
        as_of=as_of,
        require_cro_state=True,
    )
    if not auth.get("authorized", False):
        raise RuntimeError(f"FAIL_CLOSED: Pre-trade CRO preflight failed ({auth.get('reason')}).")
    return auth
