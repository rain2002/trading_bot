"""
Central Portfolio Manager & Cash Sleeve Engine (Phase 2)
=========================================================
Governed strictly by: PROTOCOL-MANAGER-BOT-CASH-SLEEVE-V1-20261113

Core Responsibilities:
1. Dynamic Capital Allocation: Distributes capital between active specialist bots and the cash sleeve.
2. Drawdown Throttle (2-Level Defense):
     - Level 1 (-15% DD): Risk assets reduced to 50% of target; 50% shifted to LIQUIDBEES.NS.
     - Level 2 (-30% DD): Risk assets reduced to 25% of target; 75% shifted to LIQUIDBEES.NS.
3. Hard Kill Switch (-40% DD): 100% of capital recalled to LIQUIDBEES.NS, flips to HALTED.
     No restart without explicit human approval.
4. Gradual Re-risking: Moves up ONE level only after drawdown recovers by +5 percentage points
     for 21 consecutive trading days. Never skips a level.
5. Daily Fiduciary Reconciliation: Compares Manager total NAV against the sum of Bot NAVs.
     A gap > 0.1% pauses all trading and flags an alert.
"""

import os
import sys
import json
import math
import logging
from datetime import datetime, timezone
from typing import Dict, Any, List, Optional, Tuple
import pandas as pd

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if PROJECT_ROOT not in sys.path:
    sys.path.insert(0, PROJECT_ROOT)

from trading_system.app.common.interfaces import BotReport, ManagerInterface

logger = logging.getLogger("PortfolioManager")

# Protocol Thresholds
THROTTLE_L1_TRIGGER = -0.15      # -15% drawdown
THROTTLE_L1_RISK_SCALE = 0.50    # 50% risk exposure
THROTTLE_L1_RECOVERY = -0.10     # -10% drawdown (5 pts better)

THROTTLE_L2_TRIGGER = -0.30      # -30% drawdown
THROTTLE_L2_RISK_SCALE = 0.25    # 25% risk exposure
THROTTLE_L2_RECOVERY = -0.25     # -25% drawdown (5 pts better)

KILL_SWITCH_TRIGGER = -0.40      # -40% hard stop
KILL_SWITCH_RISK_SCALE = 0.0     # 0% risk exposure (100% to LIQUIDBEES)

RE_RISK_CONSECUTIVE_DAYS = 21    # 21 trading days required to de-throttle one level
RECONCILIATION_MAX_GAP = 0.001   # 0.1% max permissible gap


class PortfolioManagerEngine(ManagerInterface):
    """
    Production Manager Engine implementing ManagerInterface.
    Governs multi-bot capital routing, risk throttling, kill-switch,
    re-risking and daily reconciliation.
    """
    def __init__(
        self,
        target_shares: Optional[Dict[str, float]] = None,
        initial_capital: float = 80000.0,
        state_file: Optional[str] = None,
        policy: str = "FIXED_SHARES_PLUS_KILL_SWITCH",
        mode: str = "PAPER"
    ):
        data_dir = os.path.join(PROJECT_ROOT, "trading_system", "data")
        self.state_file = state_file or os.path.join(data_dir, "manager_state.json")
        self.initial_capital = float(initial_capital)
        self.policy = policy
        self.mode = mode.upper()
        # Default: ETF Bot gets 100% of deployable capital
        self.target_shares = target_shares or {"ETF_AND_GOLD": 1.0}
        self.state = self._load_state()

    def _load_state(self) -> Dict[str, Any]:
        if os.path.exists(self.state_file):
            try:
                with open(self.state_file, "r") as f:
                    data = json.load(f)
                    if "policy" not in data:
                        data["policy"] = self.policy
                    if "mode" not in data:
                        data["mode"] = self.mode
                    if "kill_switch_active" not in data:
                        data["kill_switch_active"] = bool(
                            data.get("is_halted", False)
                            and "KILL_SWITCH" in str(data.get("halt_reason", ""))
                        )
                    if "consecutive_reconciliation_breaches" not in data:
                        data["consecutive_reconciliation_breaches"] = 0
                    return data
            except Exception as e:
                logger.error(f"Error reading manager state: {e}. Reinitializing.")

        now_iso = datetime.now(timezone.utc).isoformat()
        return {
            "manager_name": "CENTRAL_PORTFOLIO_MANAGER",
            "phase": "PHASE_2",
            "policy": self.policy,
            "mode": self.mode,
            "unitized_nav": 100.0,
            "hwm_unit_nav": 100.0,
            "current_drawdown": 0.0,
            "max_drawdown": 0.0,
            "throttle_level": 0,  # 0: Normal, 1: Moderate (-15%), 2: Severe (-30%), 3: Killed (-40%)
            "consecutive_recovery_days": 0,
            "consecutive_reconciliation_breaches": 0,
            "consecutive_unverified_quote_days": 0,
            "unverified_quotes_warning": None,
            "is_halted": False,
            "kill_switch_active": False,
            "halt_reason": None,
            "human_override_required": False,
            "last_reconciliation_gap_pct": 0.0,
            "last_rebalance_date": None,
            "max_duration_scale": 1.0,
            "current_shares": {"ETF_AND_GOLD": 1.0, "CASH_SLEEVE": 0.0},
            "last_update": now_iso
        }

    def _save_state(self):
        self.state["last_update"] = datetime.now(timezone.utc).isoformat()
        os.makedirs(os.path.dirname(self.state_file), exist_ok=True)
        tmp_path = f"{self.state_file}.tmp"
        with open(tmp_path, "w") as f:
            json.dump(self.state, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp_path, self.state_file)

    def reconcile_portfolio(
        self,
        bot_navs: Dict[str, float],
        manager_nav: float
    ) -> Tuple[bool, float]:
        """
        Daily check that Manager NAV equals the sum of Bot NAVs within 0.1%.
        Returns: (is_passed, gap_fraction)
        Fails closed on NaN, non-positive, non-finite, or missing NAV values.
        """
        # Fail-closed validation for manager_nav
        if (
            manager_nav is None
            or not isinstance(manager_nav, (int, float))
            or math.isnan(manager_nav)
            or math.isinf(manager_nav)
            or manager_nav <= 0
        ):
            logger.error(f"RECONCILIATION FAILED (FAIL-CLOSED): Non-positive or non-finite Manager NAV: {manager_nav}")
            self.state["last_reconciliation_gap_pct"] = 100.0
            return False, 1.0

        # Fail-closed validation for bot_navs
        if not bot_navs:
            logger.error("RECONCILIATION FAILED (FAIL-CLOSED): bot_navs is empty")
            self.state["last_reconciliation_gap_pct"] = 100.0
            return False, 1.0

        for bot_id, b_nav in bot_navs.items():
            if (
                b_nav is None
                or not isinstance(b_nav, (int, float))
                or math.isnan(b_nav)
                or math.isinf(b_nav)
                or b_nav < 0
            ):
                logger.error(f"RECONCILIATION FAILED (FAIL-CLOSED): Invalid NAV for bot {bot_id}: {b_nav}")
                self.state["last_reconciliation_gap_pct"] = 100.0
                return False, 1.0

        total_bot_nav = sum(bot_navs.values())
        gap = abs(manager_nav - total_bot_nav) / manager_nav
        if math.isnan(gap) or math.isinf(gap):
            logger.error(f"RECONCILIATION FAILED (FAIL-CLOSED): Computed gap is non-finite: {gap}")
            self.state["last_reconciliation_gap_pct"] = 100.0
            return False, 1.0

        self.state["last_reconciliation_gap_pct"] = round(gap * 100.0, 4)

        if gap > RECONCILIATION_MAX_GAP:
            logger.error(
                f"RECONCILIATION GAP BREACH: Gap of {gap*100:.3f}% exceeds maximum permissible {RECONCILIATION_MAX_GAP*100:.1f}%! "
                f"Manager NAV: INR {manager_nav:,.2f} vs Sum of Bots: INR {total_bot_nav:,.2f}"
            )
            return False, gap
        return True, gap

    def evaluate_shares(
        self,
        as_of: pd.Timestamp,
        reports: Dict[str, BotReport],
        nav_state: Dict[str, Any]
    ) -> Dict[str, float]:
        """
        Evaluates capital shares across specialist bots and the cash sleeve.
        Enforces drawdown throttle, kill-switch, stale report checks, and re-risking.
        """
        # 1. Daily Reconciliation Guard
        # Only bots allocated capital from the manager's portfolio are reconciled against manager total value.
        # Bots with dedicated partitioned capital (e.g. 0% target share) are reconciled independently.
        manager_total_val = float(nav_state.get("total_portfolio_value", self.initial_capital))
        bot_navs = {
            k: r.nav for k, r in reports.items()
            if self.target_shares.get(k, 0.0) > 0.0
        }
        # If no bot has target_share > 0, fallback to all reported bots except cash sleeve
        if not bot_navs:
            bot_navs = {k: r.nav for k, r in reports.items() if k != "CASH_SLEEVE"}

        rec_pass, gap = self.reconcile_portfolio(bot_navs, manager_total_val)
        if not rec_pass:
            self.state["consecutive_reconciliation_breaches"] = int(self.state.get("consecutive_reconciliation_breaches", 0)) + 1
            breaches = self.state["consecutive_reconciliation_breaches"]
            self.state["is_halted"] = True
            self.state["halt_reason"] = f"RECONCILIATION_GAP_BREACH: {gap*100:.3f}% > 0.1%"
            if breaches >= 3:
                self.state["human_override_required"] = True
                logger.critical(
                    f"PERSISTENT RECONCILIATION BREACH ({breaches} consecutive cycles). Human override required. "
                    f"100% capital routed to LIQUIDBEES.NS."
                )
            else:
                logger.warning(
                    f"TRANSIENT RECONCILIATION PAUSE (cycle {breaches}): Gap of {gap*100:.3f}% > 0.1%. "
                    f"Capital paused in CASH_SLEEVE for today's cycle."
                )
            self._save_state()
            return {"CASH_SLEEVE": 1.0}

        # Reconciliation passed today -> clear transient pause if not under hard kill switch or human override
        self.state["consecutive_reconciliation_breaches"] = 0
        if not self.state.get("kill_switch_active", False) and not self.state.get("human_override_required", False):
            if self.state.get("is_halted", False) and "RECONCILIATION" in str(self.state.get("halt_reason", "")):
                logger.info("Transient reconciliation pause resolved: Daily reconciliation passed within 0.1%. Resuming normal evaluation.")
                self.state["is_halted"] = False
                self.state["halt_reason"] = None

        # 2. Update Unitized NAV & Lifetime High-Water Mark (Fail-closed on missing/invalid NAV)
        if "nav_per_unit" not in nav_state or nav_state["nav_per_unit"] is None:
            raise ValueError("nav_per_unit is missing from nav_state")
        try:
            unit_nav = float(nav_state["nav_per_unit"])
        except (ValueError, TypeError) as e:
            raise ValueError(f"nav_per_unit is invalid in nav_state: {nav_state.get('nav_per_unit')}") from e

        if math.isnan(unit_nav) or math.isinf(unit_nav) or unit_nav <= 0:
            raise ValueError(f"nav_per_unit must be positive and finite, got {unit_nav}")

        hwm = max(float(self.state.get("hwm_unit_nav", 100.0)), unit_nav)
        dd = (unit_nav - hwm) / hwm

        self.state["unitized_nav"] = round(unit_nav, 4)
        self.state["hwm_unit_nav"] = round(hwm, 4)
        self.state["current_drawdown"] = round(dd, 4)
        self.state["max_drawdown"] = round(min(float(self.state.get("max_drawdown", 0.0)), dd), 4)

        # 3. Hard Kill Switch Check (-40%) or Human Override Lock
        if dd <= KILL_SWITCH_TRIGGER or self.state.get("kill_switch_active", False):
            self.state["kill_switch_active"] = True
            self.state["throttle_level"] = 3
            self.state["is_halted"] = True
            if not self.state.get("halt_reason"):
                self.state["halt_reason"] = f"KILL_SWITCH_TRIGGERED: Drawdown {dd*100:.2f}% breached -40.0% hard stop"
            self.state["human_override_required"] = True
            self.state["max_duration_scale"] = 0.0
            self.state["current_shares"] = {"CASH_SLEEVE": 1.0}
            self._save_state()
            logger.critical(f"MANAGER HALTED: {self.state['halt_reason']}. 100% capital routed to LIQUIDBEES.NS.")
            return {"CASH_SLEEVE": 1.0}

        if self.state.get("human_override_required", False):
            self.state["is_halted"] = True
            self.state["max_duration_scale"] = 0.0
            self.state["current_shares"] = {"CASH_SLEEVE": 1.0}
            self._save_state()
            logger.critical(f"MANAGER HALTED (HUMAN OVERRIDE REQUIRED): {self.state.get('halt_reason')}. 100% capital routed to LIQUIDBEES.NS.")
            return {"CASH_SLEEVE": 1.0}

        # 4. Drawdown Throttle Transitions (Only active under THROTTLE_AND_KILL_SWITCH policy)
        current_level = int(self.state.get("throttle_level", 0))
        recovery_days = int(self.state.get("consecutive_recovery_days", 0))

        if self.policy == "THROTTLE_AND_KILL_SWITCH":
            # Downward Risk-Off Transitions (Immediate)
            if dd <= THROTTLE_L2_TRIGGER:
                if current_level < 2:
                    logger.warning(f"THROTTLE LEVEL 2 ACTIVATED: Drawdown {dd*100:.2f}% breached -30.0%. Cutting risk to 25%.")
                current_level = 2
                recovery_days = 0
            elif dd <= THROTTLE_L1_TRIGGER:
                if current_level < 1:
                    logger.warning(f"THROTTLE LEVEL 1 ACTIVATED: Drawdown {dd*100:.2f}% breached -15.0%. Cutting risk to 50%.")
                if current_level == 0:
                    current_level = 1
                    recovery_days = 0

            # Upward Re-risking Transitions (Requires 21 days +5 pts better, never skips a level)
            if current_level == 2:
                if dd >= THROTTLE_L2_RECOVERY:  # >= -25%
                    recovery_days += 1
                    if recovery_days >= RE_RISK_CONSECUTIVE_DAYS:
                        current_level = 1
                        recovery_days = 0
                        logger.info(f"RE-RISKING: Level 2 -> Level 1 after {RE_RISK_CONSECUTIVE_DAYS} days above -25%.")
                else:
                    recovery_days = 0
            elif current_level == 1:
                if dd >= THROTTLE_L1_RECOVERY:  # >= -10%
                    recovery_days += 1
                    if recovery_days >= RE_RISK_CONSECUTIVE_DAYS:
                        current_level = 0
                        recovery_days = 0
                        logger.info(f"RE-RISKING: Level 1 -> Level 0 after {RE_RISK_CONSECUTIVE_DAYS} days above -10%.")
                else:
                    recovery_days = 0

        self.state["throttle_level"] = current_level
        self.state["consecutive_recovery_days"] = recovery_days

        # 5. Compute Risk Exposure Multiplier & Duration Scale
        if current_level == 0:
            risk_scale = 1.0
            max_duration_scale = 1.0
        elif current_level == 1:
            risk_scale = THROTTLE_L1_RISK_SCALE  # 0.50
            max_duration_scale = 0.0  # Risk-off: defensive retreat to 100% cash
        elif current_level == 2:
            risk_scale = THROTTLE_L2_RISK_SCALE  # 0.25
            max_duration_scale = 0.0  # Risk-off: defensive retreat to 100% cash
        else:
            risk_scale = KILL_SWITCH_RISK_SCALE  # 0.0
            max_duration_scale = 0.0

        self.state["max_duration_scale"] = max_duration_scale

        # 6. Allocate Shares Across Bots & Cash Sleeve
        # In LIVE mode, ONLY bots with LIVE_APPROVED are eligible for real capital allocation.
        # In PAPER mode, bots with GATE_B_PAPER (or GATE_B_INCUBATION) or LIVE_APPROVED receive paper capital.
        is_live = (self.mode == "LIVE")
        allowed_gates = ["LIVE_APPROVED"] if is_live else ["GATE_B_PAPER", "GATE_B_INCUBATION", "LIVE_APPROVED"]

        shares: Dict[str, float] = {}
        total_risk_allocated = 0.0

        for bot_id, target_share in self.target_shares.items():
            report = reports.get(bot_id)
            if report is None or report.stale:
                # Stale or missing report: freeze bot allocation to 0.0
                logger.warning(f"Bot {bot_id} report missing or stale. Freezing allocation.")
                shares[bot_id] = 0.0
                continue

            if report.gate_status in allowed_gates:
                eff_share = round(target_share * risk_scale, 4)
                shares[bot_id] = eff_share
                total_risk_allocated += eff_share
            else:
                if is_live:
                    logger.warning(
                        f"Bot {bot_id} gate status '{report.gate_status}' not cleared for LIVE trading "
                        f"(requires LIVE_APPROVED). Allocation set to 0.0."
                    )
                shares[bot_id] = 0.0

        # Unallocated capital defaults to Cash Sleeve (LIQUIDBEES.NS)
        cash_share = round(max(0.0, 1.0 - total_risk_allocated), 4)
        shares["CASH_SLEEVE"] = cash_share

        self.state["current_shares"] = shares
        self._save_state()
        return shares

    def resume_approved(self):
        """Allows human boss override to resume trading after a kill-switch halt."""
        self.state["is_halted"] = False
        self.state["halt_reason"] = None
        self.state["human_override_required"] = False
        self.state["kill_switch_active"] = False
        self.state["consecutive_reconciliation_breaches"] = 0
        self.state["consecutive_recovery_days"] = 0

        if self.policy == "FIXED_SHARES_PLUS_KILL_SWITCH":
            # Production policy has no intermediate throttle; resuming restores fully invested state
            self.state["throttle_level"] = 0
            logger.info("Human boss override received: Resuming portfolio trading at Level 0 (Fully Invested under FIXED_SHARES_PLUS_KILL_SWITCH).")
        else:
            # THROTTLE_AND_KILL_SWITCH policy restarts cautiously at Level 2 (25% risk scale)
            self.state["throttle_level"] = 2
            logger.info("Human boss override received: Resuming portfolio trading cautiously at Throttle Level 2.")

        self._save_state()

    def get_status(self) -> Dict[str, Any]:
        return {
            "throttle_level": self.state.get("throttle_level", 0),
            "current_drawdown": self.state.get("current_drawdown", 0.0),
            "hwm_unit_nav": self.state.get("hwm_unit_nav", 100.0),
            "is_halted": self.state.get("is_halted", False),
            "kill_switch_active": self.state.get("kill_switch_active", False),
            "human_override_required": self.state.get("human_override_required", False),
            "halt_reason": self.state.get("halt_reason"),
            "consecutive_recovery_days": self.state.get("consecutive_recovery_days", 0),
            "consecutive_reconciliation_breaches": self.state.get("consecutive_reconciliation_breaches", 0),
            "last_reconciliation_gap_pct": self.state.get("last_reconciliation_gap_pct", 0.0),
            "max_duration_scale": self.state.get("max_duration_scale", 1.0),
            "current_shares": self.state.get("current_shares", {})
        }
