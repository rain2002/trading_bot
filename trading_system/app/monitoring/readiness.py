"""
Set 4: Degradation Monitoring & Live Deployment Readiness (Tasks 19-24)
=======================================================================
Provides paper-vs-backtest comparison, strategy degradation & retirement detection,
execution quality auditing, research approval reports, fail-closed live-readiness
gating, gradual capital scaling, and kill-switch drill verification.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
import math
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd


# ---------------------------------------------------------------------------
# Task 19: Live Paper vs Backtest Comparison
# ---------------------------------------------------------------------------

@dataclass
class PaperVsBacktestReport:
    paper_cagr: float
    backtest_cagr: float
    cagr_gap: float
    paper_sharpe: float
    backtest_sharpe: float
    sharpe_gap: float
    aligned: bool
    warnings: List[str] = field(default_factory=list)


def compare_paper_vs_backtest(
    paper_returns: pd.Series,
    expected_backtest_cagr: float,
    expected_backtest_sharpe: float,
    max_sharpe_decay: float = 0.50,
    max_cagr_gap: float = 0.08,
) -> PaperVsBacktestReport:
    rets = paper_returns.dropna().astype(float)
    if len(rets) < 20:
        return PaperVsBacktestReport(0.0, expected_backtest_cagr, -expected_backtest_cagr, 0.0, expected_backtest_sharpe, -expected_backtest_sharpe, False, ["INSUFFICIENT_PAPER_DAYS"])

    n_years = len(rets) / 252.0
    cum = float((1.0 + rets).prod())
    p_cagr = (cum ** (1.0 / n_years) - 1.0) if cum > 0 and n_years > 0 else -1.0
    std = float(rets.std())
    p_sharpe = float((rets.mean() / std) * math.sqrt(252.0)) if std > 1e-9 else 0.0

    cagr_gap = p_cagr - expected_backtest_cagr
    sharpe_gap = p_sharpe - expected_backtest_sharpe
    warnings: List[str] = []
    if sharpe_gap < -max_sharpe_decay:
        warnings.append(f"SHARPE_DECAY ({p_sharpe:.2f} vs {expected_backtest_sharpe:.2f})")
    if cagr_gap < -max_cagr_gap:
        warnings.append(f"CAGR_UNDERPERFORMANCE ({p_cagr:.2%} vs {expected_backtest_cagr:.2%})")

    return PaperVsBacktestReport(
        paper_cagr=round(p_cagr, 4),
        backtest_cagr=round(expected_backtest_cagr, 4),
        cagr_gap=round(cagr_gap, 4),
        paper_sharpe=round(p_sharpe, 4),
        backtest_sharpe=round(expected_backtest_sharpe, 4),
        sharpe_gap=round(sharpe_gap, 4),
        aligned=len(warnings) == 0,
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# Task 20: Strategy Degradation & Decay Detection
# ---------------------------------------------------------------------------

def detect_strategy_degradation(
    rolling_returns: pd.Series,
    window: int = 63,
    throttle_sharpe: float = 0.25,
    retire_sharpe: float = -0.25,
    max_allowed_dd: float = -0.25,
) -> Dict[str, Any]:
    """Classifies live strategy health as HEALTHY, THROTTLED, or RETIRED."""
    rets = rolling_returns.dropna().astype(float)
    if len(rets) < window:
        return {"status": "WARMING_UP", "rolling_sharpe": 0.0, "drawdown": 0.0, "scale": 1.0}

    recent = rets.iloc[-window:]
    std = float(recent.std())
    r_sharpe = float((recent.mean() / std) * math.sqrt(252.0)) if std > 1e-9 else 0.0
    eq = (1.0 + rets).cumprod()
    dd = float((eq / eq.cummax() - 1.0).min())

    if r_sharpe <= retire_sharpe or dd < max_allowed_dd:
        return {"status": "RETIRED", "rolling_sharpe": round(r_sharpe, 4), "drawdown": round(dd, 4), "scale": 0.0}
    if r_sharpe < throttle_sharpe:
        return {"status": "THROTTLED", "rolling_sharpe": round(r_sharpe, 4), "drawdown": round(dd, 4), "scale": 0.5}
    return {"status": "HEALTHY", "rolling_sharpe": round(r_sharpe, 4), "drawdown": round(dd, 4), "scale": 1.0}


# ---------------------------------------------------------------------------
# Task 21: Execution Quality & Slippage Audit
# ---------------------------------------------------------------------------

def audit_execution_quality(
    orders: List[Dict[str, Any]],
    intended_prices: Optional[Dict[str, float]] = None,
    max_rejection_rate: float = 0.05,
    max_avg_slippage_bps: float = 25.0,
) -> Dict[str, Any]:
    """Audits fill rate, rejection rate, and realized slippage across journal orders."""
    if not orders:
        return {"total_orders": 0, "fill_rate": 1.0, "rejection_rate": 0.0, "avg_slippage_bps": 0.0, "healthy": True}

    total = len(orders)
    rejected = sum(1 for o in orders if o.get("status") == "REJECTED")
    filled = sum(1 for o in orders if o.get("status") in ("FILLED", "PARTIAL_FILL"))
    rej_rate = rejected / total
    fill_rate = filled / total

    slippages: List[float] = []
    if intended_prices:
        for o in orders:
            oid = o.get("order_id")
            if oid in intended_prices and o.get("avg_fill_price", 0) > 0 and intended_prices[oid] > 0:
                ref = float(intended_prices[oid])
                fill_px = float(o["avg_fill_price"])
                slippages.append(abs(fill_px - ref) / ref * 10000.0)
    avg_slip = float(np.mean(slippages)) if slippages else 0.0
    healthy = (rej_rate <= max_rejection_rate) and (avg_slip <= max_avg_slippage_bps)
    return {
        "total_orders": total,
        "fill_rate": round(fill_rate, 4),
        "rejection_rate": round(rej_rate, 4),
        "avg_slippage_bps": round(avg_slip, 2),
        "healthy": healthy,
    }


# ---------------------------------------------------------------------------
# Task 22: Research Automation & Human Approval Reports
# ---------------------------------------------------------------------------

def generate_research_approval_report(
    experiment: Dict[str, Any],
    benchmark_comparison_msg: str,
) -> str:
    """Formats a concise human-reviewable research promotion dossier (never auto-promotes to live)."""
    lines = [
        f"# Research Candidate Approval Dossier: {experiment.get('experiment_id')}",
        f"- **Strategy Family**: `{experiment.get('strategy_family')}`",
        f"- **Fingerprint**: `{experiment.get('fingerprint')}` (Commit: `{experiment.get('commit_hash')}`)",
        f"- **Hypothesis**: {experiment.get('hypothesis')}",
        f"- **OOS Window**: `{experiment.get('oos_start')}` -> `{experiment.get('oos_end')}`",
        f"- **Net CAGR**: `{float(experiment.get('net_cagr', 0.0)):.2%}` | **Net Sharpe**: `{float(experiment.get('net_sharpe', 0.0)):.2f}` | **Max DD**: `{float(experiment.get('max_drawdown', 0.0)):.2%}`",
        f"- **Deflated Sharpe**: `{float(experiment.get('deflated_sharpe', 0.0)):.2f}`",
        f"- **Benchmark Check**: `{benchmark_comparison_msg}`",
        f"- **Status**: `{experiment.get('status')}` (Human approval required before any capital change)",
    ]
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Task 23: Live Capital Readiness Gate (Fail-Closed)
# ---------------------------------------------------------------------------

@dataclass
class LiveReadinessResult:
    ready: bool
    mode: str  # "PAPER_ONLY" or "LIVE_ELIGIBLE"
    blockers: List[str] = field(default_factory=list)


def evaluate_live_readiness_gate(
    verified_incubation_days: int,
    missed_sessions: int,
    worst_reconciliation_gap_pct: float,
    cro_is_halted: bool,
    is_stale: bool,
    execution_healthy: bool,
    oos_net_sharpe: float,
    oos_max_dd: float,
    human_signed_off: bool,
    min_incubation_days: int = 60,
) -> LiveReadinessResult:
    """Fail-closed readiness gate; any failed criterion locks the system in PAPER_ONLY."""
    blockers: List[str] = []
    if verified_incubation_days < min_incubation_days:
        blockers.append(f"INCUBATION_INCOMPLETE ({verified_incubation_days}/{min_incubation_days}d)")
    if missed_sessions > 2:
        blockers.append(f"EXCESS_MISSED_SESSIONS ({missed_sessions} > 2)")
    if abs(worst_reconciliation_gap_pct) > 0.1:
        blockers.append(f"RECONCILIATION_GAP ({worst_reconciliation_gap_pct:.4f}% > 0.1%)")
    if cro_is_halted or is_stale:
        blockers.append("CRO_HALTED_OR_STALE")
    if not execution_healthy:
        blockers.append("EXECUTION_QUALITY_DEGRADED")
    if oos_net_sharpe < 0.75:
        blockers.append(f"WEAK_OOS_SHARPE ({oos_net_sharpe:.2f} < 0.75)")
    if oos_max_dd < -0.25:
        blockers.append(f"OOS_DRAWDOWN_BREACH ({oos_max_dd:.2%} < -25%)")
    if not human_signed_off:
        blockers.append("MISSING_HUMAN_SIGN_OFF")

    ready = len(blockers) == 0
    return LiveReadinessResult(
        ready=ready,
        mode="LIVE_ELIGIBLE" if ready else "PAPER_ONLY",
        blockers=blockers,
    )


# ---------------------------------------------------------------------------
# Task 24: Gradual Capital Scaling & Kill-Switch Drills
# ---------------------------------------------------------------------------

CAPITAL_RAMP_STAGES: List[Tuple[str, float, int]] = [
    ("STAGE_0_PAPER", 0.00, 0),
    ("STAGE_1_10PCT", 0.10, 14),
    ("STAGE_2_25PCT", 0.25, 30),
    ("STAGE_3_50PCT", 0.50, 60),
    ("STAGE_4_100PCT", 1.00, 90),
]


def compute_next_capital_stage(
    current_stage: str,
    clean_live_days: int,
    readiness: LiveReadinessResult,
) -> Tuple[str, float]:
    """Determines the allowed capital allocation fraction; immediately drops to 0.0 if not ready."""
    if not readiness.ready:
        return "STAGE_0_PAPER", 0.0
    allowed_stage, allowed_pct = "STAGE_1_10PCT", 0.10
    for st_name, pct, req_days in CAPITAL_RAMP_STAGES[1:]:
        if clean_live_days >= req_days:
            allowed_stage, allowed_pct = st_name, pct
    return allowed_stage, allowed_pct


def run_kill_switch_drill(cro: Any, current_nav: float, hwm_nav: float) -> Dict[str, Any]:
    """
    Runs a non-destructive kill-switch drill against a ChiefRiskOfficer instance
    (without mutating live persisted production files) to verify emergency halt behavior.
    """
    # Force HWM and evaluate at -35% drawdown (beyond -30% CRO emergency halt)
    cro.state["high_water_mark"] = float(hwm_nav)
    halted_nav = float(hwm_nav) * 0.65
    status = cro.evaluate_daily_cycle(
        current_nav=halted_nav,
        as_of_time=datetime.now(timezone.utc),
    )
    is_halted = status.ladder_level == "EMERGENCY_HALT"
    drill_passed = (
        is_halted
        and (not bool(status.can_enter_new_trades))
        and float(status.exposure_scale_factor) == 0.0
    )
    return {
        "drill_passed": drill_passed,
        "is_halted": is_halted,
        "ladder_level": status.ladder_level,
        "can_enter_new_trades": status.can_enter_new_trades,
        "exposure_scale_factor": status.exposure_scale_factor,
    }
