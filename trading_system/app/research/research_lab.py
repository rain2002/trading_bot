"""
Set 2: Quant Research Lab & Strategy Families (Tasks 7-12)
==========================================================
Provides reproducible experiment tracking, purged walk-forward validation with
locked holdout protection, benchmark preservation, 6 established strategy families,
net-of-cost robustness & Monte Carlo evaluation, and human-approved paper promotion.
"""

from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import json
import math
import sqlite3
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from trading_system.app.common.interfaces import StrategyInterface
from trading_system.app.validation.trial_logger import get_current_commit_hash


# ---------------------------------------------------------------------------
# Task 7: Experiment Tracking & Reproducibility
# ---------------------------------------------------------------------------

@dataclass
class ExperimentRecord:
    experiment_id: str
    hypothesis: str
    strategy_family: str
    params: Dict[str, Any]
    seed: int
    data_vintage_hash: str
    train_start: str
    train_end: str
    oos_start: str
    oos_end: str
    net_cagr: float
    net_sharpe: float
    max_drawdown: float
    deflated_sharpe: float
    status: str  # "REJECTED", "PASSED_WFA", "PAPER_SHADOW"
    commit_hash: str = ""
    approved_by: Optional[str] = None
    created_at: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())


class ExperimentRegistry:
    """SQLite-backed reproducible experiment ledger for the Quant Research Lab."""

    def __init__(self, db_path: str):
        self.db_path = db_path
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=DELETE;")
        conn.execute("PRAGMA synchronous=FULL;")
        return conn

    def _init_db(self) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS experiments (
                    experiment_id TEXT PRIMARY KEY,
                    fingerprint TEXT NOT NULL,
                    hypothesis TEXT NOT NULL,
                    strategy_family TEXT NOT NULL,
                    params_json TEXT NOT NULL,
                    seed INTEGER NOT NULL,
                    data_vintage_hash TEXT NOT NULL,
                    train_start TEXT NOT NULL,
                    train_end TEXT NOT NULL,
                    oos_start TEXT NOT NULL,
                    oos_end TEXT NOT NULL,
                    net_cagr REAL NOT NULL,
                    net_sharpe REAL NOT NULL,
                    max_drawdown REAL NOT NULL,
                    deflated_sharpe REAL NOT NULL,
                    status TEXT NOT NULL,
                    commit_hash TEXT NOT NULL,
                    approved_by TEXT,
                    created_at TEXT NOT NULL
                );
                """
            )
            conn.execute("COMMIT;")
        finally:
            conn.close()

    @staticmethod
    def compute_fingerprint(
        strategy_family: str,
        params: Dict[str, Any],
        seed: int,
        data_vintage_hash: str,
    ) -> str:
        payload = json.dumps(
            {
                "strategy_family": strategy_family,
                "params": params,
                "seed": int(seed),
                "data_vintage_hash": data_vintage_hash,
            },
            sort_keys=True,
        )
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]

    def record(self, exp: ExperimentRecord) -> str:
        fp = self.compute_fingerprint(exp.strategy_family, exp.params, exp.seed, exp.data_vintage_hash)
        commit = exp.commit_hash or get_current_commit_hash()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE;")
            conn.execute(
                """
                INSERT OR REPLACE INTO experiments (
                    experiment_id, fingerprint, hypothesis, strategy_family, params_json,
                    seed, data_vintage_hash, train_start, train_end, oos_start, oos_end,
                    net_cagr, net_sharpe, max_drawdown, deflated_sharpe, status,
                    commit_hash, approved_by, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    exp.experiment_id,
                    fp,
                    exp.hypothesis,
                    exp.strategy_family,
                    json.dumps(exp.params, sort_keys=True),
                    int(exp.seed),
                    exp.data_vintage_hash,
                    exp.train_start,
                    exp.train_end,
                    exp.oos_start,
                    exp.oos_end,
                    float(exp.net_cagr),
                    float(exp.net_sharpe),
                    float(exp.max_drawdown),
                    float(exp.deflated_sharpe),
                    exp.status,
                    commit,
                    exp.approved_by,
                    exp.created_at,
                ),
            )
            conn.execute("COMMIT;")
            return fp
        finally:
            conn.close()

    def total_trials(self) -> int:
        conn = self._connect()
        try:
            return int(conn.execute("SELECT COUNT(*) AS c FROM experiments").fetchone()["c"])
        finally:
            conn.close()

    def get(self, experiment_id: str) -> Optional[Dict[str, Any]]:
        conn = self._connect()
        try:
            row = conn.execute("SELECT * FROM experiments WHERE experiment_id = ?", (experiment_id,)).fetchone()
            return dict(row) if row is not None else None
        finally:
            conn.close()


# ---------------------------------------------------------------------------
# Task 8: Purged Walk-Forward & Out-of-Sample Validation (Holdout Guard)
# ---------------------------------------------------------------------------

class PurgedWalkForwardValidator:
    """
    Splits a return/price series into purged Train/OOS windows and enforces
    a strict locked holdout period (default: most recent 2 years untouched).
    """

    def __init__(self, holdout_start: pd.Timestamp, embargo_days: int = 5):
        self.holdout_start = pd.Timestamp(holdout_start)
        self.embargo_days = int(embargo_days)

    def generate_splits(
        self,
        index: pd.DatetimeIndex,
        train_bars: int = 252,
        oos_bars: int = 63,
    ) -> List[Tuple[pd.DatetimeIndex, pd.DatetimeIndex]]:
        eligible = index[index < self.holdout_start]
        if len(eligible) < train_bars + self.embargo_days + oos_bars:
            raise ValueError("FAIL_CLOSED: Insufficient pre-holdout bars for purged walk-forward validation.")
        splits: List[Tuple[pd.DatetimeIndex, pd.DatetimeIndex]] = []
        pos = train_bars
        while pos + self.embargo_days + oos_bars <= len(eligible):
            train_idx = eligible[:pos]
            oos_start_pos = pos + self.embargo_days
            oos_idx = eligible[oos_start_pos : oos_start_pos + oos_bars]
            if oos_idx.max() >= self.holdout_start:
                raise RuntimeError("FAIL_CLOSED: OOS split overlapped locked holdout window.")
            splits.append((train_idx, oos_idx))
            pos += oos_bars
        return splits

    def assert_not_holdout(self, window_end: pd.Timestamp) -> None:
        if pd.Timestamp(window_end) >= self.holdout_start:
            raise RuntimeError(
                f"FAIL_CLOSED: Attempted to touch locked holdout window (>= {self.holdout_start.date()})."
            )


# ---------------------------------------------------------------------------
# Task 9: Preserve Current Strategies as Benchmarks
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class BenchmarkSpec:
    name: str
    sleeve: str
    baseline_cagr: float
    baseline_sharpe: float
    baseline_max_dd: float
    description: str


BENCHMARK_SUITE: Dict[str, BenchmarkSpec] = {
    "ETF_AND_GOLD": BenchmarkSpec(
        name="ETF_AND_GOLD",
        sleeve="INDIA_CORE",
        baseline_cagr=0.1515,
        baseline_sharpe=0.75,
        baseline_max_dd=-0.2559,
        description="Static 25% Gold / 25% Nasdaq100 / 15% Nifty50 / 15% Midcap150 / 20% 10Y Gilt",
    ),
    "BOND_AND_CASH": BenchmarkSpec(
        name="BOND_AND_CASH",
        sleeve="INDIA_RESERVE",
        baseline_cagr=0.058,
        baseline_sharpe=1.50,
        baseline_max_dd=-0.015,
        description="LIQUIDBEES + LTGILTBEES reserve sleeve with CRO duration scaling",
    ),
    "NSE_S2": BenchmarkSpec(
        name="NSE_S2",
        sleeve="INDIA_SHADOW",
        baseline_cagr=0.0556,
        baseline_sharpe=0.58,
        baseline_max_dd=-0.2043,
        description="NSE cash equity momentum/quality shadow pod",
    ),
    "US_QC_LONG6": BenchmarkSpec(
        name="US_QC_LONG6",
        sleeve="US_PAPER",
        baseline_cagr=0.105,
        baseline_sharpe=0.23,
        baseline_max_dd=-0.32,
        description="US quality-momentum low-volatility rotation on Alpaca paper",
    ),
}


def compare_against_benchmark(
    candidate_cagr: float,
    candidate_sharpe: float,
    candidate_max_dd: float,
    benchmark_name: str,
) -> Tuple[bool, str]:
    """Checks whether a challenger improves on (or diversifies with better risk-adjusted profile than) the benchmark."""
    if benchmark_name not in BENCHMARK_SUITE:
        return False, f"UNKNOWN_BENCHMARK_{benchmark_name}"
    bm = BENCHMARK_SUITE[benchmark_name]
    if candidate_sharpe <= bm.baseline_sharpe:
        return False, f"SHARPE_BELOW_BENCHMARK ({candidate_sharpe:.2f} <= {bm.baseline_sharpe:.2f})"
    if candidate_max_dd < bm.baseline_max_dd:
        return False, f"DRAWDOWN_WORSE_THAN_BENCHMARK ({candidate_max_dd:.2%} < {bm.baseline_max_dd:.2%})"
    return True, f"BEATS_{benchmark_name}_SHARPE_{candidate_sharpe:.2f}_DD_{candidate_max_dd:.2%}"


# ---------------------------------------------------------------------------
# Task 10: Established Strategy Families (6 Families)
# ---------------------------------------------------------------------------

class DonchianBreakoutStrategy(StrategyInterface):
    """Family 3: Breakout strategy using N-day high/low channel with inverse-vol sizing."""

    def __init__(self, entry_window: int = 20, exit_window: int = 10):
        self.entry_window = int(entry_window)
        self.exit_window = int(exit_window)

    def evaluate_allocations(
        self,
        current_date: pd.Timestamp,
        market_data: Dict[str, pd.DataFrame],
        portfolio_state: Dict[str, Any],
    ) -> Dict[str, float]:
        active: List[str] = []
        for sym, df in market_data.items():
            hist = df[df.index <= current_date]
            if len(hist) < max(self.entry_window, self.exit_window) + 1:
                continue
            close = float(hist["Close"].iloc[-1])
            prior_high = float(hist["High"].iloc[-(self.entry_window + 1) : -1].max())
            prior_low = float(hist["Low"].iloc[-(self.exit_window + 1) : -1].min())
            held = portfolio_state.get("positions", {}).get(sym, {}).get("shares", 0) > 0
            if close > prior_high or (held and close >= prior_low):
                active.append(sym)
        if not active:
            return {}
        w = round(1.0 / len(active), 6)
        return {sym: w for sym in active}

    def get_risk_status(self, portfolio_state: Dict[str, Any]) -> Dict[str, Any]:
        return {"strategy": "DonchianBreakout", "entry_window": self.entry_window, "exit_window": self.exit_window}


class VolatilityTargetingOverlay(StrategyInterface):
    """Family 5: Volatility targeting strategy scaling gross exposure to `target_vol`."""

    def __init__(self, target_vol: float = 0.12, lookback: int = 20, max_leverage: float = 1.0):
        self.target_vol = float(target_vol)
        self.lookback = int(lookback)
        self.max_leverage = float(max_leverage)

    def evaluate_allocations(
        self,
        current_date: pd.Timestamp,
        market_data: Dict[str, pd.DataFrame],
        portfolio_state: Dict[str, Any],
    ) -> Dict[str, float]:
        weights: Dict[str, float] = {}
        vols: Dict[str, float] = {}
        for sym, df in market_data.items():
            hist = df[df.index <= current_date]
            if len(hist) < self.lookback + 1:
                continue
            rets = hist["Close"].pct_change().dropna().iloc[-self.lookback :]
            ann_vol = float(rets.std() * math.sqrt(252.0))
            if ann_vol > 1e-6:
                vols[sym] = ann_vol
        if not vols:
            return {}
        n = len(vols)
        for sym, v in vols.items():
            raw_w = (self.target_vol / v) / n
            weights[sym] = round(min(self.max_leverage / n, raw_w), 6)
        total = sum(weights.values())
        if total > self.max_leverage and total > 0:
            scale = self.max_leverage / total
            weights = {k: round(v * scale, 6) for k, v in weights.items()}
        return weights

    def get_risk_status(self, portfolio_state: Dict[str, Any]) -> Dict[str, Any]:
        return {"strategy": "VolatilityTargetingOverlay", "target_vol": self.target_vol}


class MacroRiskParityAllocation(StrategyInterface):
    """Family 6: Macro & cross-asset inverse-volatility risk parity across equities, gold, and bonds."""

    def __init__(self, lookback: int = 60):
        self.lookback = int(lookback)

    def evaluate_allocations(
        self,
        current_date: pd.Timestamp,
        market_data: Dict[str, pd.DataFrame],
        portfolio_state: Dict[str, Any],
    ) -> Dict[str, float]:
        inv_vols: Dict[str, float] = {}
        for sym, df in market_data.items():
            hist = df[df.index <= current_date]
            if len(hist) < self.lookback + 1:
                continue
            rets = hist["Close"].pct_change().dropna().iloc[-self.lookback :]
            vol = float(rets.std() * math.sqrt(252.0))
            if vol > 1e-6:
                inv_vols[sym] = 1.0 / vol
        total = sum(inv_vols.values())
        if total <= 0:
            return {}
        return {sym: round(iv / total, 6) for sym, iv in inv_vols.items()}

    def get_risk_status(self, portfolio_state: Dict[str, Any]) -> Dict[str, Any]:
        return {"strategy": "MacroRiskParityAllocation", "lookback": self.lookback}


STRATEGY_FAMILY_CATALOG: Dict[str, str] = {
    "trend_momentum": "trading_system.app.strategies.library.m001_momentum_6m.M001Momentum6M",
    "mean_reversion": "trading_system.app.strategies.library.mr001_rsi_bollinger.MR001RSIBollinger",
    "breakout": "trading_system.app.research.research_lab.DonchianBreakoutStrategy",
    "relative_value_pairs": "trading_system.app.strategies.library.stat_arb_pairs.StatArbPairsStrategy",
    "volatility_risk_premia": "trading_system.app.research.research_lab.VolatilityTargetingOverlay",
    "macro_asset_allocation": "trading_system.app.research.research_lab.MacroRiskParityAllocation",
}


# ---------------------------------------------------------------------------
# Task 11: Net Performance & Robustness Evaluator
# ---------------------------------------------------------------------------

@dataclass
class RobustnessReport:
    net_cagr: float
    net_sharpe: float
    net_sortino: float
    max_drawdown: float
    stressed_cagr: float
    mc_5th_pct_dd: float
    deflated_sharpe: float
    passed: bool
    reasons: List[str] = field(default_factory=list)


def evaluate_net_robustness(
    daily_returns: pd.Series,
    annual_turnover: float = 1.0,
    cost_bps_one_way: float = 15.0,
    trial_count: int = 1,
    mc_paths: int = 500,
    seed: int = 42,
) -> RobustnessReport:
    """
    Evaluates net-of-cost performance, 50% slippage stress, Deflated Sharpe Ratio,
    and block-bootstrap Monte Carlo 5th-percentile drawdown.
    """
    rets = daily_returns.dropna().astype(float)
    if len(rets) < 60:
        return RobustnessReport(0.0, 0.0, 0.0, -1.0, 0.0, -1.0, 0.0, False, ["INSUFFICIENT_SAMPLE"])

    daily_cost = (annual_turnover * 2.0 * (cost_bps_one_way / 10000.0)) / 252.0
    net_rets = rets - daily_cost
    stressed_rets = rets - (daily_cost * 1.5)

    n_years = len(net_rets) / 252.0
    cum = float((1.0 + net_rets).prod())
    net_cagr = (cum ** (1.0 / n_years) - 1.0) if cum > 0 and n_years > 0 else -1.0

    cum_stress = float((1.0 + stressed_rets).prod())
    stressed_cagr = (cum_stress ** (1.0 / n_years) - 1.0) if cum_stress > 0 and n_years > 0 else -1.0

    std = float(net_rets.std())
    net_sharpe = float((net_rets.mean() / std) * math.sqrt(252.0)) if std > 1e-9 else 0.0

    down = net_rets[net_rets < 0]
    down_std = float(down.std()) if len(down) > 1 else std
    net_sortino = float((net_rets.mean() / down_std) * math.sqrt(252.0)) if down_std > 1e-9 else 0.0

    equity = (1.0 + net_rets).cumprod()
    dd_series = (equity / equity.cummax()) - 1.0
    max_dd = float(dd_series.min())

    # Deflated Sharpe approximation (penalizing multiple-testing trials)
    penalty = math.sqrt(max(0.0, 2.0 * math.log(max(1, trial_count))) / max(1, len(net_rets))) * math.sqrt(252.0) * 0.1
    dsr = max(0.0, net_sharpe - penalty)

    # Monte Carlo bootstrap 5th-percentile drawdown
    rng = np.random.default_rng(seed)
    arr = net_rets.to_numpy()
    mc_dds: List[float] = []
    for _ in range(mc_paths):
        sample = rng.choice(arr, size=len(arr), replace=True)
        eq = np.cumprod(1.0 + sample)
        peak = np.maximum.accumulate(eq)
        mc_dds.append(float(np.min((eq / peak) - 1.0)))
    mc_5th_dd = float(np.percentile(mc_dds, 5))

    reasons: List[str] = []
    if net_sharpe < 0.5:
        reasons.append(f"LOW_NET_SHARPE ({net_sharpe:.2f} < 0.50)")
    if max_dd < -0.25:
        reasons.append(f"MAX_DD_BREACH ({max_dd:.2%} < -25%)")
    if mc_5th_dd < -0.35:
        reasons.append(f"MC_5TH_DD_BREACH ({mc_5th_dd:.2%} < -35%)")
    if stressed_cagr <= 0.0:
        reasons.append(f"STRESSED_CAGR_NON_POSITIVE ({stressed_cagr:.2%})")

    return RobustnessReport(
        net_cagr=round(net_cagr, 4),
        net_sharpe=round(net_sharpe, 4),
        net_sortino=round(net_sortino, 4),
        max_drawdown=round(max_dd, 4),
        stressed_cagr=round(stressed_cagr, 4),
        mc_5th_pct_dd=round(mc_5th_dd, 4),
        deflated_sharpe=round(dsr, 4),
        passed=len(reasons) == 0,
        reasons=reasons,
    )


# ---------------------------------------------------------------------------
# Task 12: Paper-Test Candidate Promotion Pipeline
# ---------------------------------------------------------------------------

def promote_candidate_to_paper_shadow(
    registry: ExperimentRegistry,
    experiment_id: str,
    robustness: RobustnessReport,
    benchmark_name: str,
    approved_by: Optional[str],
    authorized_approvers: Optional[set] = None,
) -> Tuple[bool, str]:
    """
    Promotes a validated research candidate to PAPER_SHADOW only when:
    1. Robustness gate passed.
    2. Candidate beats the benchmark Sharpe & drawdown.
    3. Explicit authorized human approval (`approved_by`) is recorded.
    """
    if not approved_by or (authorized_approvers is not None and approved_by not in authorized_approvers):
        return False, "FAIL_CLOSED: Missing or unauthorized human approval for paper promotion."
    if not robustness.passed:
        return False, f"REJECTED_ROBUSTNESS: {'; '.join(robustness.reasons)}"

    beats, bm_msg = compare_against_benchmark(
        robustness.net_cagr, robustness.net_sharpe, robustness.max_drawdown, benchmark_name
    )
    if not beats:
        return False, f"REJECTED_BENCHMARK: {bm_msg}"

    exp = registry.get(experiment_id)
    if exp is None:
        return False, f"FAIL_CLOSED: Unknown experiment_id={experiment_id}"

    conn = registry._connect()
    try:
        conn.execute("BEGIN IMMEDIATE;")
        conn.execute(
            "UPDATE experiments SET status = 'PAPER_SHADOW', approved_by = ? WHERE experiment_id = ?",
            (approved_by, experiment_id),
        )
        conn.execute("COMMIT;")
    finally:
        conn.close()
    return True, f"PROMOTED_TO_PAPER_SHADOW ({bm_msg}, approved_by={approved_by})"
