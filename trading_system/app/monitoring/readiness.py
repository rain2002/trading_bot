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
    """
    Audits execution quality across journal orders.
    Fails closed on empty order evidence or missing intended reference prices for executed orders.
    """
    if not orders:
        return {
            "total_orders": 0,
            "full_fills": 0,
            "partial_fills": 0,
            "rejected": 0,
            "cancelled": 0,
            "outstanding": 0,
            "full_fill_rate": 0.0,
            "fill_rate": 0.0,
            "rejection_rate": 0.0,
            "avg_slippage_bps": None,
            "healthy": False,
            "reason": "NO_ORDERS_EVIDENCE",
        }

    valid_statuses = {"FILLED", "PARTIAL_FILL", "REJECTED", "CANCELLED"}
    total = len(orders)
    invalid_records = 0
    for o in orders:
        if o.get("status") not in valid_statuses:
            invalid_records += 1
            continue
        for num_k in ("avg_fill_price", "remaining_quantity"):
            if num_k in o and o[num_k] is not None and not _is_finite_num(o[num_k]):
                invalid_records += 1
                break

    full_fills = sum(1 for o in orders if o.get("status") == "FILLED")
    partial_fills = sum(1 for o in orders if o.get("status") == "PARTIAL_FILL")
    rejected = sum(1 for o in orders if o.get("status") == "REJECTED")
    cancelled = sum(1 for o in orders if o.get("status") == "CANCELLED")
    outstanding = sum(
        1 for o in orders
        if o.get("status") == "PARTIAL_FILL"
        or (_is_finite_num(o.get("remaining_quantity", 0.0)) and float(o.get("remaining_quantity", 0.0) or 0.0) != 0.0)
    )

    rej_rate = rejected / total
    full_fill_rate = full_fills / total
    fill_rate = (full_fills + partial_fills) / total

    if invalid_records > 0:
        return {
            "total_orders": total,
            "full_fills": full_fills,
            "partial_fills": partial_fills,
            "rejected": rejected,
            "cancelled": cancelled,
            "outstanding": outstanding,
            "full_fill_rate": round(full_fill_rate, 4),
            "fill_rate": round(fill_rate, 4),
            "rejection_rate": round(rej_rate, 4),
            "avg_slippage_bps": None,
            "healthy": False,
            "reason": f"INVALID_ORDER_RECORDS ({invalid_records})",
        }

    executed_orders = [o for o in orders if o.get("status") in ("FILLED", "PARTIAL_FILL")]
    weighted_slip_num = 0.0
    weighted_slip_den = 0.0
    missing_ref = False
    missing_qty = False
    for o in executed_orders:
        oid = o.get("order_id")
        ref = intended_prices.get(oid) if intended_prices else None
        fill_px = o.get("avg_fill_price")
        if not (_is_finite_num(ref) and float(ref) > 0 and _is_finite_num(fill_px) and float(fill_px) > 0):
            missing_ref = True
            break
        raw_qty = o.get("cumulative_filled_quantity", o.get("filled_quantity"))
        if not _is_finite_num(raw_qty) or abs(float(raw_qty)) <= 0:
            missing_qty = True
            break
        qty = abs(float(raw_qty))
        notional = qty * float(ref)
        slip_bps = abs(float(fill_px) - float(ref)) / float(ref) * 10000.0
        weighted_slip_num += notional * slip_bps
        weighted_slip_den += notional

    if executed_orders and (missing_ref or missing_qty or weighted_slip_den <= 0):
        reason = "MISSING_OR_INVALID_FILL_QUANTITY" if missing_qty else "INCOMPLETE_INTENDED_PRICES"
        return {
            "total_orders": total,
            "full_fills": full_fills,
            "partial_fills": partial_fills,
            "rejected": rejected,
            "cancelled": cancelled,
            "outstanding": outstanding,
            "full_fill_rate": round(full_fill_rate, 4),
            "fill_rate": round(fill_rate, 4),
            "rejection_rate": round(rej_rate, 4),
            "avg_slippage_bps": None,
            "healthy": False,
            "reason": reason,
        }

    avg_slip = (weighted_slip_num / weighted_slip_den) if weighted_slip_den > 0 else 0.0
    healthy = (rej_rate <= max_rejection_rate) and (avg_slip <= max_avg_slippage_bps) and (outstanding == 0)
    return {
        "total_orders": total,
        "full_fills": full_fills,
        "partial_fills": partial_fills,
        "rejected": rejected,
        "cancelled": cancelled,
        "outstanding": outstanding,
        "full_fill_rate": round(full_fill_rate, 4),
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
    evaluated_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


def _is_finite_num(val: Any) -> bool:
    if val is None or isinstance(val, bool):
        return False
    try:
        return math.isfinite(float(val))
    except (TypeError, ValueError):
        return False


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
    """Fail-closed readiness gate; any missing, non-finite, or unmet criterion locks PAPER_ONLY."""
    blockers: List[str] = []
    numeric_checks = {
        "verified_incubation_days": verified_incubation_days,
        "missed_sessions": missed_sessions,
        "worst_reconciliation_gap_pct": worst_reconciliation_gap_pct,
        "oos_net_sharpe": oos_net_sharpe,
        "oos_max_dd": oos_max_dd,
        "min_incubation_days": min_incubation_days,
    }
    for name, val in numeric_checks.items():
        if not _is_finite_num(val):
            blockers.append(f"INVALID_OR_NON_FINITE_INPUT:{name}")

    bool_checks = {
        "cro_is_halted": cro_is_halted,
        "is_stale": is_stale,
        "execution_healthy": execution_healthy,
        "human_signed_off": human_signed_off,
    }
    for bname, bval in bool_checks.items():
        if not isinstance(bval, bool):
            blockers.append(f"INVALID_BOOLEAN_INPUT:{bname}")

    if blockers:
        return LiveReadinessResult(ready=False, mode="PAPER_ONLY", blockers=blockers)

    if int(verified_incubation_days) < int(min_incubation_days):
        blockers.append(f"INCUBATION_INCOMPLETE ({verified_incubation_days}/{min_incubation_days}d)")
    if int(missed_sessions) < 0 or int(missed_sessions) > 2:
        blockers.append(f"EXCESS_OR_INVALID_MISSED_SESSIONS ({missed_sessions})")
    if abs(float(worst_reconciliation_gap_pct)) > 0.1:
        blockers.append(f"RECONCILIATION_GAP ({float(worst_reconciliation_gap_pct):.4f}% > 0.1%)")
    if cro_is_halted or is_stale:
        blockers.append("CRO_HALTED_OR_STALE")
    if not execution_healthy:
        blockers.append("EXECUTION_QUALITY_DEGRADED")
    if float(oos_net_sharpe) < 0.75:
        blockers.append(f"WEAK_OOS_SHARPE ({float(oos_net_sharpe):.2f} < 0.75)")
    if float(oos_max_dd) < -0.25 or float(oos_max_dd) > 0.0:
        blockers.append(f"OOS_DRAWDOWN_BREACH ({float(oos_max_dd):.2%})")
    if not human_signed_off:
        blockers.append("MISSING_HUMAN_SIGN_OFF")

    ready = len(blockers) == 0
    return LiveReadinessResult(
        ready=ready,
        mode="LIVE_ELIGIBLE" if ready else "PAPER_ONLY",
        blockers=blockers,
    )


def build_authoritative_risk_snapshot(
    manager_path: Optional[str] = None,
    ledger_csv_path: Optional[str] = None,
    ledger_csv_paths: Optional[List[str]] = None,
    order_journal_db_path: Optional[str] = None,
    max_evidence_age_days: int = 5,
    as_of: Optional[datetime] = None,
) -> Dict[str, Any]:
    """
    Derives fresh CRO authorization, worst reconciliation gap across ledgers,
    evidence freshness, and order-lifecycle execution health strictly from
    persisted operational records on disk. Missing or stale evidence fails closed.
    """
    import os
    import sqlite3
    from trading_system.app.risk.cro import read_pretrade_cro_authorization

    now_dt = as_of or datetime.now(timezone.utc)
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)

    auth = read_pretrade_cro_authorization(manager_path=manager_path, as_of=now_dt)

    paths: List[str] = []
    if ledger_csv_paths:
        paths.extend(ledger_csv_paths)
    elif ledger_csv_path:
        paths.append(ledger_csv_path)

    derived_gap: Optional[float] = None
    if paths:
        worst_abs_gap = 0.0
        all_valid = True
        for p in paths:
            if not os.path.exists(p) or os.path.getsize(p) == 0:
                all_valid = False
                break
            try:
                ldf = pd.read_csv(p)
                if ldf.empty or "reconciliation_gap_pct" not in ldf.columns or "date" not in ldf.columns:
                    all_valid = False
                    break
                ldf = ldf.sort_values("date")
                last_row = ldf.iloc[-1]
                if pd.isna(last_row["reconciliation_gap_pct"]) or pd.isna(last_row["date"]):
                    all_valid = False
                    break
                last_date = pd.Timestamp(last_row["date"])
                if last_date.tzinfo is None:
                    last_date = last_date.tz_localize(timezone.utc)
                ledger_age_s = (now_dt - last_date.to_pydatetime()).total_seconds()
                if ledger_age_s < -60.0 or ledger_age_s > float(max_evidence_age_days) * 86400.0:
                    all_valid = False
                    break
                g = float(last_row["reconciliation_gap_pct"])
                if not _is_finite_num(g) or g < 0.0:
                    all_valid = False
                    break
                worst_abs_gap = max(worst_abs_gap, abs(g))
            except Exception:
                all_valid = False
                break
        derived_gap = worst_abs_gap if all_valid else None

    valid_statuses = {"FILLED", "PARTIAL_FILL", "CANCELLED", "SUBMITTED", "PENDING", "REJECTED"}
    derived_exec_healthy = False
    if order_journal_db_path and os.path.exists(order_journal_db_path) and os.path.getsize(order_journal_db_path) > 0:
        try:
            conn = sqlite3.connect(order_journal_db_path)
            try:
                max_ts_row = conn.execute("SELECT MAX(created_at) FROM paper_orders").fetchone()
                hb_row = None
                try:
                    hb_row = conn.execute("SELECT updated_at FROM journal_heartbeat WHERE id = 1").fetchone()
                except sqlite3.OperationalError:
                    hb_row = None
                ce_row = None
                try:
                    ce_row = conn.execute("SELECT MAX(created_at) FROM paper_cash_events").fetchone()
                except sqlite3.OperationalError:
                    ce_row = None
                open_rows = conn.execute(
                    "SELECT status, remaining_quantity, created_at FROM paper_orders "
                    "WHERE UPPER(COALESCE(status, '')) IN ('PARTIAL_FILL', 'SUBMITTED', 'PENDING') "
                    "OR (UPPER(COALESCE(status, '')) NOT IN ('REJECTED', 'CANCELLED') "
                    "AND remaining_quantity IS NOT NULL AND remaining_quantity > 0)"
                ).fetchall()
                recent_rows = conn.execute(
                    "SELECT status, remaining_quantity, created_at FROM paper_orders ORDER BY rowid DESC LIMIT 50"
                ).fetchall()
            finally:
                conn.close()

            ts_candidates: List[datetime] = []
            for raw_ts in (
                max_ts_row[0] if max_ts_row else None,
                hb_row[0] if hb_row else None,
                ce_row[0] if ce_row else None,
            ):
                if raw_ts:
                    dt_c = datetime.fromisoformat(str(raw_ts))
                    if dt_c.tzinfo is None:
                        dt_c = dt_c.replace(tzinfo=timezone.utc)
                    ts_candidates.append(dt_c)

            if (recent_rows or hb_row) and ts_candidates:
                # Reject any future-dated journal timestamp; use newest valid heartbeat/activity
                if any((now_dt - c).total_seconds() < -60.0 for c in ts_candidates):
                    healthy = False
                else:
                    latest_j_dt = max(ts_candidates)
                    j_age_s = (now_dt - latest_j_dt).total_seconds()
                    healthy = (0.0 <= j_age_s <= float(max_evidence_age_days) * 86400.0) or (-60.0 <= j_age_s < 0.0)

                # Validate ALL outstanding / non-terminal orders without cap
                if healthy:
                    for status_raw, rem_qty, created_raw in open_rows:
                        st = str(status_raw or "").upper()
                        if st not in valid_statuses:
                            healthy = False
                            break
                        if st in ("PARTIAL_FILL", "SUBMITTED", "PENDING"):
                            if rem_qty is None or not _is_finite_num(rem_qty) or float(rem_qty) <= 0.0:
                                healthy = False
                                break
                            if not created_raw:
                                healthy = False
                                break
                            cdt = datetime.fromisoformat(str(created_raw))
                            if cdt.tzinfo is None:
                                cdt = cdt.replace(tzinfo=timezone.utc)
                            o_age_s = (now_dt - cdt).total_seconds()
                            if o_age_s < -60.0 or o_age_s > 36.0 * 3600.0:
                                healthy = False
                                break
                        elif st not in ("CANCELLED", "FILLED") or (rem_qty is not None and float(rem_qty) > 0.0 and st == "FILLED"):
                            healthy = False
                            break

                # Validate recent terminal orders for unknown statuses or recent rejections
                if healthy:
                    for status_raw, _rem_qty, created_raw in recent_rows:
                        st = str(status_raw or "").upper()
                        if st not in valid_statuses:
                            healthy = False
                            break
                        if st == "REJECTED":
                            if not created_raw:
                                healthy = False
                                break
                            cdt = datetime.fromisoformat(str(created_raw))
                            if cdt.tzinfo is None:
                                cdt = cdt.replace(tzinfo=timezone.utc)
                            r_age_s = (now_dt - cdt).total_seconds()
                            if r_age_s < -60.0 or r_age_s <= float(max_evidence_age_days) * 86400.0:
                                healthy = False
                                break
                derived_exec_healthy = healthy
        except Exception:
            derived_exec_healthy = False

    return {
        "snapshot_timestamp": now_dt.isoformat(),
        "cro_is_halted": not bool(auth.get("authorized", False)),
        "cro_throttle_level": auth.get("throttle_level", "UNKNOWN"),
        "cro_exposure_scale_factor": float(auth.get("exposure_scale_factor", 0.0)),
        "is_stale": auth.get("reason") == "STALE_AUTHORIZATION",
        "execution_healthy": derived_exec_healthy,
        "worst_reconciliation_gap_pct": derived_gap,
        "source": "AUTHORITATIVE_DISK_STATE",
    }


def enforce_execution_mode_gate(
    execution_mode: str,
    readiness_result: Optional[LiveReadinessResult] = None,
    has_live_broker: bool = False,
    max_readiness_age_seconds: float = 300.0,
    live_risk_snapshot: Optional[Dict[str, Any]] = None,
    risk_snapshot_provider: Optional[Any] = None,
    max_snapshot_age_seconds: float = 60.0,
) -> None:
    """Enforces fresh LiveReadinessGate, submission-time risk revalidation, and broker separation."""
    mode = str(execution_mode or "").upper()
    if mode in ("PAPER", "PAPER_ONLY"):
        return
    if not has_live_broker:
        raise RuntimeError("FAIL_CLOSED: LIVE_BROKER_NOT_WIRED (cannot submit LIVE orders via PaperExecutionAdapter).")
    if not _is_finite_num(max_readiness_age_seconds) or float(max_readiness_age_seconds) <= 0.0 or float(max_readiness_age_seconds) > 300.0:
        raise RuntimeError(
            f"FAIL_CLOSED: Invalid max_readiness_age_seconds={max_readiness_age_seconds} (must be in (0, 300])."
        )
    if readiness_result is None or not readiness_result.ready or readiness_result.mode != "LIVE_ELIGIBLE":
        reasons = readiness_result.blockers if readiness_result else ["NO_READINESS_RESULT"]
        raise RuntimeError(f"FAIL_CLOSED: Live order submission blocked by LiveReadinessGate: {reasons}")
    try:
        ev_dt = datetime.fromisoformat(str(readiness_result.evaluated_at))
        if ev_dt.tzinfo is None:
            ev_dt = ev_dt.replace(tzinfo=timezone.utc)
        age_s = (datetime.now(timezone.utc) - ev_dt).total_seconds()
    except Exception as exc:
        raise RuntimeError(f"FAIL_CLOSED: Invalid LiveReadinessResult.evaluated_at: {exc}") from exc
    if age_s < -60.0 or age_s > float(max_readiness_age_seconds):
        raise RuntimeError(
            f"FAIL_CLOSED: Stale LiveReadinessResult (age={age_s:.1f}s > {max_readiness_age_seconds}s)."
        )
    # Submission-time risk revalidation: obtain fresh snapshot from provider if supplied.
    snapshot = risk_snapshot_provider() if callable(risk_snapshot_provider) else live_risk_snapshot
    if not isinstance(snapshot, dict):
        raise RuntimeError("FAIL_CLOSED: Submission-time live_risk_snapshot required for LIVE execution.")
    snap_ts = snapshot.get("snapshot_timestamp")
    if snap_ts is not None:
        try:
            sdt = datetime.fromisoformat(str(snap_ts))
            if sdt.tzinfo is None:
                sdt = sdt.replace(tzinfo=timezone.utc)
            snap_age = (datetime.now(timezone.utc) - sdt).total_seconds()
        except Exception as exc:
            raise RuntimeError(f"FAIL_CLOSED: Invalid snapshot_timestamp: {exc}") from exc
        if snap_age < -10.0 or snap_age > float(max_snapshot_age_seconds):
            raise RuntimeError(f"FAIL_CLOSED: Stale submission-time risk snapshot (age={snap_age:.1f}s).")
    if snapshot.get("cro_is_halted") is not False:
        raise RuntimeError("FAIL_CLOSED: Submission-time revalidation blocked by CRO halt/missing flag.")
    throttle = str(snapshot.get("cro_throttle_level", "NONE")).upper()
    if throttle in ("HALT", "EMERGENCY_HALT"):
        raise RuntimeError(f"FAIL_CLOSED: Submission-time revalidation blocked by CRO throttle={throttle}.")
    if "cro_exposure_scale_factor" in snapshot:
        exp_scale = snapshot.get("cro_exposure_scale_factor")
        if not _is_finite_num(exp_scale) or float(exp_scale) <= 0.0 or float(exp_scale) > 1.0:
            raise RuntimeError(f"FAIL_CLOSED: Invalid CRO exposure_scale_factor={exp_scale}.")
    if snapshot.get("is_stale") is not False:
        raise RuntimeError("FAIL_CLOSED: Submission-time revalidation blocked by stale data/missing flag.")
    if snapshot.get("execution_healthy") is not True:
        raise RuntimeError("FAIL_CLOSED: Submission-time revalidation blocked by unhealthy execution.")
    gap = snapshot.get("worst_reconciliation_gap_pct")
    if not _is_finite_num(gap) or float(gap) > 0.005:
        raise RuntimeError(f"FAIL_CLOSED: Submission-time revalidation blocked by reconciliation gap ({gap}).")


class CapitalRampLedger:
    """Durable JSON-backed sequential capital-ramp tracker derived from verified session records."""

    def __init__(self, state_file: str):
        self.state_file = state_file
        self.state = self._load()

    def _load(self) -> Dict[str, Any]:
        import json
        import os
        if os.path.exists(self.state_file) and os.path.getsize(self.state_file) > 0:
            with open(self.state_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            data.setdefault("seen_session_ids", [])
            data.setdefault("seen_session_dates", [])
            return data
        return {
            "current_stage": "STAGE_0_PAPER",
            "capital_pct": 0.0,
            "stage_clean_days": 0,
            "stage_entered_at": datetime.now(timezone.utc).isoformat(),
            "seen_session_ids": [],
            "seen_session_dates": [],
            "history": [],
        }

    def _save(self) -> None:
        import json
        import os
        os.makedirs(os.path.dirname(os.path.abspath(self.state_file)), exist_ok=True)
        tmp = f"{self.state_file}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.state, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.state_file)

    def advance(self, additional_clean_days: int, readiness: LiveReadinessResult) -> Tuple[str, float]:
        """Disabled raw-count entry point; fails closed to prevent trusting unverified day counts."""
        raise RuntimeError(
            "FAIL_CLOSED: Use advance_from_sessions() with verified session records; raw day counts are not trusted."
        )

    def advance_from_sessions(
        self,
        sessions: List[Dict[str, Any]],
        readiness: LiveReadinessResult,
    ) -> Tuple[str, float]:
        """
        Derives eligible clean days from verified session records with unique session_id and
        chronological session_date, rejecting duplicates or unverified records.
        On promotion, resets `stage_clean_days = 0` so each stage must earn its own period.
        """
        if not isinstance(sessions, list) or len(sessions) == 0:
            raise ValueError("FAIL_CLOSED: sessions must be a non-empty list of verified session records.")

        seen_ids = set(self.state.get("seen_session_ids", []))
        seen_dates = list(self.state.get("seen_session_dates", []))
        last_date = pd.Timestamp(seen_dates[-1]) if seen_dates else None

        batch_ids: List[str] = []
        batch_dates: List[str] = []
        eligible_clean = 0
        all_clean = True

        for idx, rec in enumerate(sessions):
            if not isinstance(rec, dict):
                raise ValueError(f"FAIL_CLOSED: Session record at index {idx} is not a dict.")
            sid = str(rec.get("session_id") or "").strip()
            sdate_raw = rec.get("session_date")
            if not sid:
                raise ValueError(f"FAIL_CLOSED: Session record at index {idx} missing session_id.")
            if sid in seen_ids or sid in batch_ids:
                raise ValueError(f"FAIL_CLOSED: Duplicate session_id '{sid}' rejected.")
            try:
                sdate = pd.Timestamp(sdate_raw)
                if pd.isna(sdate):
                    raise ValueError("NaT")
            except Exception as exc:
                raise ValueError(f"FAIL_CLOSED: Invalid session_date '{sdate_raw}' for '{sid}'.") from exc
            if last_date is not None and sdate <= last_date:
                raise ValueError(
                    f"FAIL_CLOSED: Non-chronological or duplicate session_date '{sdate.date()}' <= '{last_date.date()}'."
                )
            last_date = sdate
            clean = rec.get("clean")
            cro_halted = rec.get("cro_halted")
            gap = rec.get("reconciliation_gap_pct")
            if not isinstance(clean, bool) or not isinstance(cro_halted, bool):
                raise ValueError(f"FAIL_CLOSED: Session '{sid}' requires explicit bool clean and cro_halted.")
            if not _is_finite_num(gap) or float(gap) < 0.0:
                raise ValueError(f"FAIL_CLOSED: Session '{sid}' has invalid reconciliation_gap_pct={gap}.")

            batch_ids.append(sid)
            batch_dates.append(str(sdate.date()))
            if clean and not cro_halted and float(gap) <= 0.005:
                eligible_clean += 1
            else:
                all_clean = False

        prev = self.state["current_stage"]
        if not readiness.ready or not all_clean:
            self.state["current_stage"] = "STAGE_0_PAPER"
            self.state["capital_pct"] = 0.0
            self.state["stage_clean_days"] = 0
            nxt_stage, nxt_pct = "STAGE_0_PAPER", 0.0
        else:
            accum = int(self.state.get("stage_clean_days", 0)) + eligible_clean
            nxt_stage, nxt_pct = compute_next_capital_stage(prev, accum, readiness)
            self.state["current_stage"] = nxt_stage
            self.state["capital_pct"] = nxt_pct
            if nxt_stage != prev:
                self.state["stage_clean_days"] = 0
                self.state["stage_entered_at"] = datetime.now(timezone.utc).isoformat()
            else:
                self.state["stage_clean_days"] = accum

        self.state["seen_session_ids"] = list(seen_ids) + batch_ids
        self.state["seen_session_dates"] = seen_dates + batch_dates
        self.state["history"].append(
            {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "from_stage": prev,
                "to_stage": nxt_stage,
                "sessions_count": len(batch_ids),
                "eligible_clean_days": eligible_clean,
                "stage_clean_days": self.state["stage_clean_days"],
                "capital_pct": nxt_pct,
                "ready": readiness.ready,
            }
        )
        self._save()
        return nxt_stage, nxt_pct

    def advance_from_manager_ledger(
        self,
        ledger_csv_path: str,
        readiness: LiveReadinessResult,
        max_gap_pct: float = 0.005,
    ) -> Tuple[str, float]:
        """
        Reads authoritative persisted `manager_ledger.csv` from disk.
        Requires explicit `date`, `status`, `reconciliation_gap_pct`, and `cro_halted` columns
        on every row (no assumed defaults or inferred global CRO state).
        """
        import os

        if not os.path.exists(ledger_csv_path) or os.path.getsize(ledger_csv_path) == 0:
            raise ValueError(f"FAIL_CLOSED: Authoritative ledger missing or empty: {ledger_csv_path}")
        df = pd.read_csv(ledger_csv_path)
        required_cols = {"date", "status", "reconciliation_gap_pct", "cro_halted"}
        missing_cols = required_cols - set(df.columns)
        if df.empty or missing_cols:
            raise ValueError(f"FAIL_CLOSED: Authoritative ledger missing required columns: {sorted(missing_cols)}")

        df["_norm_date"] = pd.to_datetime(df["date"]).dt.date.astype(str)
        if df["_norm_date"].duplicated().any():
            raise ValueError("FAIL_CLOSED: Authoritative ledger contains duplicate session dates.")

        seen_ids = set(self.state.get("seen_session_ids", []))
        sessions: List[Dict[str, Any]] = []
        for idx, row in df.sort_values("_norm_date").iterrows():
            if pd.isna(row["date"]) or pd.isna(row["status"]) or pd.isna(row["reconciliation_gap_pct"]) or pd.isna(row["cro_halted"]):
                raise ValueError(f"FAIL_CLOSED: Missing required operational evidence in ledger row {idx}.")
            sdate = str(row["_norm_date"])
            sid = f"LEDGER-{sdate}"
            if sid in seen_ids:
                continue
            status = str(row["status"]).strip().upper()
            gap = float(row["reconciliation_gap_pct"])
            if not _is_finite_num(gap) or gap < 0.0:
                raise ValueError(f"FAIL_CLOSED: Invalid or negative reconciliation_gap_pct ({gap}) in ledger row {idx}.")
            raw_halted = row["cro_halted"]
            if isinstance(raw_halted, bool):
                is_halted = raw_halted
            elif str(raw_halted).strip().lower() in ("true", "1"):
                is_halted = True
            elif str(raw_halted).strip().lower() in ("false", "0"):
                is_halted = False
            else:
                raise ValueError(f"FAIL_CLOSED: Invalid cro_halted value {raw_halted!r} in ledger row {idx}.")
            is_clean = status in ("OK", "CLEAN", "VERIFIED", "PAPER_OK") and not is_halted and gap <= max_gap_pct
            sessions.append(
                {
                    "session_id": sid,
                    "session_date": sdate,
                    "clean": is_clean,
                    "cro_halted": is_halted,
                    "reconciliation_gap_pct": gap,
                }
            )
        if not sessions:
            return self.state["current_stage"], float(self.state["capital_pct"])
        return self.advance_from_sessions(sessions, readiness)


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
    """
    Advances capital allocation strictly sequentially (at most +1 stage per transition)
    only when `readiness.ready` is True and `clean_live_days` meets the next stage's requirement.
    """
    if not readiness.ready or not _is_finite_num(clean_live_days) or int(clean_live_days) < 0:
        return "STAGE_0_PAPER", 0.0

    stage_names = [s[0] for s in CAPITAL_RAMP_STAGES]
    if current_stage not in stage_names:
        return "STAGE_0_PAPER", 0.0
    cur_idx = stage_names.index(current_stage)
    next_idx = min(cur_idx + 1, len(CAPITAL_RAMP_STAGES) - 1)
    next_name, next_pct, req_days = CAPITAL_RAMP_STAGES[next_idx]
    if int(clean_live_days) >= req_days:
        return next_name, next_pct
    cur_name, cur_pct, _ = CAPITAL_RAMP_STAGES[cur_idx]
    return cur_name, cur_pct


def run_kill_switch_drill(cro: Any, current_nav: float, hwm_nav: float) -> Dict[str, Any]:
    """
    Runs a strictly non-destructive kill-switch drill using an isolated in-memory clone
    of `cro.state` (never mutating `cro.state` or persisted disk state).
    """
    import copy
    import tempfile
    import os
    from trading_system.app.risk.cro import ChiefRiskOfficer

    saved_state = copy.deepcopy(cro.state)
    tf = tempfile.NamedTemporaryFile(prefix="cro_drill_", suffix=".json", delete=False)
    tf.close()
    os.unlink(tf.name)
    try:
        drill_cro = ChiefRiskOfficer(state_file=tf.name, allow_init_if_missing=True)
        drill_cro.state = copy.deepcopy(saved_state)
        drill_cro.state["high_water_mark"] = float(hwm_nav)

        # Evaluate normal baseline at current_nav first
        baseline_status = drill_cro.evaluate_daily_cycle(
            current_nav=float(current_nav),
            as_of_time=datetime.now(timezone.utc),
        )
        # Then inject -35% drawdown beyond -30% CRO emergency halt
        halted_nav = float(hwm_nav) * 0.65
        status = drill_cro.evaluate_daily_cycle(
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
            "baseline_ladder": baseline_status.ladder_level,
            "is_halted": is_halted,
            "ladder_level": status.ladder_level,
            "can_enter_new_trades": status.can_enter_new_trades,
            "exposure_scale_factor": status.exposure_scale_factor,
        }
    finally:
        cro.state = saved_state
        try:
            os.unlink(tf.name)
        except OSError:
            pass
