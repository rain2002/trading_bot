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

    def __init__(
        self,
        holdout_start: pd.Timestamp,
        embargo_days: int = 5,
        label_horizon_bars: int = 1,
        feature_lookback_bars: int = 0,
    ):
        self.holdout_start = pd.Timestamp(holdout_start)
        if int(embargo_days) < 0 or int(label_horizon_bars) < 0 or int(feature_lookback_bars) < 0:
            raise ValueError(
                f"FAIL_CLOSED: embargo_days ({embargo_days}), label_horizon_bars ({label_horizon_bars}), "
                f"and feature_lookback_bars ({feature_lookback_bars}) must be >= 0."
            )
        self.embargo_days = int(embargo_days)
        self.label_horizon_bars = int(label_horizon_bars)
        self.feature_lookback_bars = int(feature_lookback_bars)

    def generate_splits(
        self,
        index: pd.DatetimeIndex,
        train_bars: int = 252,
        oos_bars: int = 63,
    ) -> List[Tuple[pd.DatetimeIndex, pd.DatetimeIndex]]:
        if not isinstance(index, pd.DatetimeIndex) or len(index) == 0:
            raise ValueError("FAIL_CLOSED: index must be a non-empty DatetimeIndex.")
        if index.has_duplicates:
            raise ValueError("FAIL_CLOSED: index contains duplicate timestamps.")
        if not index.is_monotonic_increasing:
            raise ValueError("FAIL_CLOSED: index must be strictly chronologically ordered.")
        if int(train_bars) <= 0 or int(oos_bars) <= 0:
            raise ValueError("FAIL_CLOSED: train_bars and oos_bars must be positive.")
        eligible = index[index < self.holdout_start]
        purge_gap = self.label_horizon_bars + self.embargo_days
        effective_train_bars = max(int(train_bars), self.feature_lookback_bars)
        if len(eligible) < effective_train_bars + purge_gap + oos_bars:
            raise ValueError("FAIL_CLOSED: Insufficient pre-holdout bars for purged walk-forward validation.")
        splits: List[Tuple[pd.DatetimeIndex, pd.DatetimeIndex]] = []
        pos = effective_train_bars
        while pos + purge_gap + oos_bars <= len(eligible):
            train_idx = eligible[:pos]
            oos_start_pos = pos + purge_gap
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

    def run_walk_forward_backtest(
        self,
        index: pd.DatetimeIndex,
        param_grid: List[Dict[str, Any]],
        evaluate_window_fn: Callable[[pd.DatetimeIndex, Dict[str, Any]], pd.Series],
        train_bars: int = 252,
        oos_bars: int = 63,
    ) -> Dict[str, Any]:
        """
        Complete Train-window parameter selection and strict Out-of-Sample evaluation loop.
        Returns concatenated pure-OOS returns and per-window parameter selections.
        """
        if not param_grid:
            raise ValueError("FAIL_CLOSED: param_grid cannot be empty.")
        splits = self.generate_splits(index, train_bars=train_bars, oos_bars=oos_bars)
        oos_segments: List[pd.Series] = []
        windows: List[Dict[str, Any]] = []

        for w_idx, (tr_idx, oos_idx) in enumerate(splits, start=1):
            self.assert_not_holdout(oos_idx.max())
            if tr_idx.max() >= oos_idx.min():
                raise RuntimeError("FAIL_CLOSED: Train window leaked into OOS window.")
            best_params = None
            best_train_sharpe = -float("inf")
            for params in param_grid:
                tr_rets = evaluate_window_fn(tr_idx, params).dropna().astype(float)
                if tr_rets.index.has_duplicates:
                    raise RuntimeError("FAIL_CLOSED: Train evaluation returned duplicate timestamps.")
                if len(tr_rets) > 0 and (not tr_rets.index.isin(tr_idx).all() or tr_rets.index.max() > tr_idx.max()):
                    raise RuntimeError("FAIL_CLOSED: Train evaluation accessed timestamps outside train window.")
                std = float(tr_rets.std()) if len(tr_rets) > 1 else 0.0
                sr = float((tr_rets.mean() / std) * math.sqrt(252.0)) if std > 1e-9 else -float("inf")
                if sr > best_train_sharpe:
                    best_train_sharpe = sr
                    best_params = params

            if best_params is None:
                raise RuntimeError(f"FAIL_CLOSED: No valid parameter set on train window {w_idx}.")
            oos_rets = evaluate_window_fn(oos_idx, best_params).dropna().astype(float)
            if oos_rets.index.has_duplicates:
                raise RuntimeError(f"FAIL_CLOSED: Duplicate timestamps in OOS window {w_idx}.")
            if not oos_rets.index.equals(oos_idx):
                raise RuntimeError(f"FAIL_CLOSED: Incomplete or mismatched OOS coverage in window {w_idx}.")
            if oos_rets.index.max() >= self.holdout_start:
                raise RuntimeError("FAIL_CLOSED: OOS evaluation leaked into holdout.")
            oos_segments.append(oos_rets)
            windows.append(
                {
                    "window": w_idx,
                    "train_start": str(tr_idx.min().date()),
                    "train_end": str(tr_idx.max().date()),
                    "oos_start": str(oos_idx.min().date()),
                    "oos_end": str(oos_idx.max().date()),
                    "selected_params": best_params,
                    "train_sharpe": round(best_train_sharpe, 4),
                }
            )

        combined_oos = pd.concat(oos_segments).sort_index()
        if combined_oos.index.has_duplicates:
            raise RuntimeError("FAIL_CLOSED: Overlapping OOS timestamps across walk-forward windows.")
        return {"oos_returns": combined_oos, "windows": windows}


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
    mc_block_sensitivity: Dict[int, float] = field(default_factory=dict)


def compute_deflated_sharpe_ratio(daily_returns: pd.Series, trial_count: int = 1) -> float:
    """
    Bailey & López de Prado (2014) Deflated Sharpe Ratio (DSR):
    Computes probability that the observed Sharpe exceeds the expected maximum
    false-discovery Sharpe SR_0 across `trial_count` independent trials, accounting
    for sample skewness and excess kurtosis.
    """
    rets = daily_returns.dropna().astype(float)
    n = len(rets)
    if n < 10:
        return 0.0
    std = float(rets.std())
    if std <= 1e-12:
        return 0.0
    sr_obs = float(rets.mean() / std)  # per-period Sharpe

    skew = float(rets.skew()) if n > 2 else 0.0
    kurt = float(rets.kurt()) + 3.0 if n > 3 else 3.0  # pandas .kurt() is excess kurtosis; Pearson = +3
    if not (math.isfinite(skew) and math.isfinite(kurt)):
        skew, kurt = 0.0, 3.0

    # Expected maximum Sharpe under null across M trials (Euler-Mascheroni ~ 0.5772)
    m = max(1, int(trial_count))
    if m == 1:
        sr_0 = 0.0
    else:
        from statistics import NormalDist
        emc = 0.5772156649
        nd = NormalDist()
        z1 = nd.inv_cdf(1.0 - 1.0 / m)
        z2 = nd.inv_cdf(1.0 - 1.0 / (m * math.e))
        # Daily null variance scaling (~ 1 / sqrt(n))
        sr_0 = ((1.0 - emc) * z1 + emc * z2) / math.sqrt(n)

    denom_sq = 1.0 - skew * sr_obs + ((kurt - 1.0) / 4.0) * (sr_obs ** 2)
    if denom_sq <= 1e-12:
        return 0.0
    z_stat = ((sr_obs - sr_0) * math.sqrt(max(1, n - 1))) / math.sqrt(denom_sq)
    return float(0.5 * (1.0 + math.erf(z_stat / math.sqrt(2.0))))


def evaluate_net_robustness(
    daily_returns: pd.Series,
    annual_turnover: float = 1.0,
    cost_bps_one_way: float = 15.0,
    trial_count: int = 1,
    registry: Optional[ExperimentRegistry] = None,
    mc_paths: int = 500,
    block_size: int = 10,
    block_sizes: Optional[Tuple[int, ...]] = None,
    order_costs: Optional[pd.Series] = None,
    seed: int = 42,
) -> RobustnessReport:
    """
    Evaluates net-of-cost performance (failing closed on incomplete `order_costs`),
    50% slippage stress, Bailey-López de Prado Deflated Sharpe Ratio (linked to
    `registry.total_trials()` when provided), and block-length sensitivity Monte Carlo.
    """
    rets = daily_returns.dropna().astype(float)
    if len(rets) < 60:
        return RobustnessReport(0.0, 0.0, 0.0, -1.0, 0.0, -1.0, 0.0, False, ["INSUFFICIENT_SAMPLE"])

    if order_costs is not None:
        aligned_costs = order_costs.reindex(rets.index)
        if aligned_costs.isna().any() or not np.isfinite(aligned_costs.to_numpy(dtype=float)).all():
            raise ValueError("FAIL_CLOSED: order_costs contains missing or non-finite values for return dates.")
        aligned_costs = aligned_costs.astype(float)
        net_rets = rets - aligned_costs
        stressed_rets = rets - (aligned_costs * 1.5)
    else:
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

    eff_trials = max(int(trial_count), registry.total_trials() if registry is not None else 1)
    dsr = compute_deflated_sharpe_ratio(net_rets, trial_count=eff_trials)

    # Moving-block bootstrap with block-length sensitivity
    rng = np.random.default_rng(seed)
    arr = net_rets.to_numpy()
    n_obs = len(arr)
    candidate_blocks = block_sizes if block_sizes is not None else (max(2, block_size // 2), block_size, block_size * 2)
    sensitivity: Dict[int, float] = {}
    for bs in candidate_blocks:
        b_len = max(2, min(int(bs), n_obs))
        n_blocks = max(1, math.ceil(n_obs / b_len))
        mc_dds: List[float] = []
        for _ in range(mc_paths):
            starts = rng.integers(0, n_obs - b_len + 1, size=n_blocks)
            sample = np.concatenate([arr[s : s + b_len] for s in starts])[:n_obs]
            eq = np.cumprod(1.0 + sample)
            peak = np.maximum.accumulate(eq)
            mc_dds.append(float(np.min((eq / peak) - 1.0)))
        sensitivity[int(bs)] = round(float(np.percentile(mc_dds, 5)), 4)
    mc_5th_dd = min(sensitivity.values())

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
        mc_block_sensitivity=sensitivity,
    )


# ---------------------------------------------------------------------------
# Task 12: Paper-Test Candidate Promotion Pipeline
# ---------------------------------------------------------------------------

def build_promotion_evidence(
    exp: Dict[str, Any],
    robustness: RobustnessReport,
    benchmark_name: str,
) -> Dict[str, Any]:
    """Canonical validation evidence dict bound into approval tokens for PAPER_SHADOW promotion."""
    return {
        "experiment_id": str(exp["experiment_id"]),
        "experiment_fingerprint": str(exp["fingerprint"]),
        "data_vintage_hash": str(exp["data_vintage_hash"]),
        "benchmark_name": str(benchmark_name),
        "net_cagr": round(float(robustness.net_cagr), 6),
        "net_sharpe": round(float(robustness.net_sharpe), 6),
        "max_drawdown": round(float(robustness.max_drawdown), 6),
        "deflated_sharpe": round(float(robustness.deflated_sharpe), 6),
        "stressed_cagr": round(float(robustness.stressed_cagr), 6),
        "mc_5th_pct_dd": round(float(robustness.mc_5th_pct_dd), 6),
    }


def promote_candidate_to_paper_shadow(
    registry: ExperimentRegistry,
    experiment_id: str,
    robustness: RobustnessReport,
    benchmark_name: str,
    approved_by: Optional[str] = None,
    authorized_approvers: Optional[set] = None,
    *,
    signal_registry: Optional[Any] = None,
    signal_id: Optional[str] = None,
    version: Optional[str] = None,
    requester_identity: Optional[str] = None,
    approval_token: Optional[Any] = None,
    as_of: Optional[datetime] = None,
) -> Tuple[bool, str]:
    """
    Promotes a validated research candidate to PAPER_SHADOW only when:
    1. Robustness gate passed.
    2. Candidate beats the benchmark Sharpe & drawdown.
    3. Experiment exists with status == 'PASSED_WFA' and finite stored metrics.
    4. SignalRegistry transition to 'paper' succeeds using a cryptographically
       verified, single-use, MFA-backed ApprovalToken bound to the exact
       signal fingerprint, experiment_id, and canonical validation evidence hash.

    Bare-string `approved_by` / `authorized_approvers` arguments are NOT accepted
    as authentication and always fail closed.
    """
    if signal_registry is None or not signal_id or not version or not requester_identity or approval_token is None:
        return (
            False,
            "FAIL_CLOSED: SignalRegistry, signal_id, version, requester_identity JWT, and signed "
            "approval_token bound to fingerprint/experiment_id/evidence_hash are required for paper promotion.",
        )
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
    if exp.get("status") != "PASSED_WFA":
        return False, f"FAIL_CLOSED: Experiment {experiment_id} status={exp.get('status')} is not PASSED_WFA."
    for k in ("net_cagr", "net_sharpe", "max_drawdown"):
        val = exp.get(k)
        if val is None or not math.isfinite(float(val)):
            return False, f"FAIL_CLOSED: Experiment {experiment_id} has invalid stored metric {k}={val}."

    evidence = build_promotion_evidence(exp, robustness, benchmark_name)
    try:
        signal_registry.transition_stage(
            signal_id=signal_id,
            version=version,
            target_stage="paper",
            requester_identity=requester_identity,
            approval_token=approval_token,
            validation_metrics=evidence,
            experiment_id=experiment_id,
            require_evidence_binding=True,
            reason=f"PROMOTE_TO_PAPER_SHADOW:{experiment_id}",
            as_of=as_of,
        )
    except Exception as exc:
        return False, f"FAIL_CLOSED: SignalRegistry promotion denied: {exc}"

    approver = str(approval_token.approver_id).strip()
    conn = registry._connect()
    try:
        conn.execute("BEGIN IMMEDIATE;")
        conn.execute(
            "UPDATE experiments SET status = 'PAPER_SHADOW', approved_by = ? WHERE experiment_id = ?",
            (approver, experiment_id),
        )
        conn.execute("COMMIT;")
    finally:
        conn.close()
    return True, f"PROMOTED_TO_PAPER_SHADOW ({bm_msg}, approved_by={approver}, signal={signal_id}@{version})"
