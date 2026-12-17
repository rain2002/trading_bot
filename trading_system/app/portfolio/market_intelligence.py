"""
Set 3: Market Intelligence & Multi-Strategy Portfolio (Tasks 13-18)
===================================================================
Provides probabilistic regime estimation, transition smoothing/hysteresis,
regime-to-strategy mapping, risk-budgeted multi-strategy allocation,
correlation/overlap penalization, and portfolio-level drawdown & liquidity caps.
"""

from dataclasses import dataclass
import math
from typing import Dict, List, Optional, Tuple

import numpy as np
import pandas as pd


REGIMES = ("BULL_TREND", "BEAR_TREND", "SIDEWAYS", "HIGH_VOL", "LOW_VOL", "CRISIS")

DEFAULT_REGIME_FAMILY_MAP: Dict[str, Dict[str, float]] = {
    "BULL_TREND": {"trend_momentum": 0.50, "breakout": 0.30, "macro_asset_allocation": 0.20},
    "BEAR_TREND": {"macro_asset_allocation": 0.60, "volatility_risk_premia": 0.40},
    "SIDEWAYS": {"mean_reversion": 0.50, "relative_value_pairs": 0.35, "macro_asset_allocation": 0.15},
    "HIGH_VOL": {"volatility_risk_premia": 0.60, "macro_asset_allocation": 0.40},
    "LOW_VOL": {"breakout": 0.40, "trend_momentum": 0.40, "mean_reversion": 0.20},
    "CRISIS": {"macro_asset_allocation": 0.70, "volatility_risk_premia": 0.30},
}


# ---------------------------------------------------------------------------
# Task 13: Probabilistic Regime Engine
# ---------------------------------------------------------------------------

def _validate_probability_distribution(probs: Dict[str, float]) -> None:
    """Validates that `probs` is a finite probability distribution over REGIMES summing to 1.0."""
    if not isinstance(probs, dict):
        raise ValueError("FAIL_CLOSED: Regime probabilities must be a dict.")
    p_sum = 0.0
    for r in REGIMES:
        val = probs.get(r, 0.0)
        if val is None or isinstance(val, bool) or not math.isfinite(float(val)) or float(val) < 0.0 or float(val) > 1.0:
            raise ValueError(f"FAIL_CLOSED: Invalid probability for {r}: {val!r}")
        p_sum += float(val)
    if abs(p_sum - 1.0) > 1e-3:
        raise ValueError(f"FAIL_CLOSED: Regime probabilities must sum to 1.0 (got {p_sum:.6f}).")


class ProbabilisticRegimeEngine:
    """Computes soft probability distribution across the 6 market regimes."""

    def estimate_probabilities(self, benchmark_prices: pd.Series) -> Dict[str, float]:
        px = benchmark_prices.dropna().astype(float)
        if len(px) < 60:
            # Uncertain fallback: defensive split
            return {r: (0.5 if r == "CRISIS" else 0.1) for r in REGIMES}

        rets = px.pct_change().dropna()
        ret_60 = float(px.iloc[-1] / px.iloc[-60] - 1.0)
        vol_20 = float(rets.iloc[-20:].std() * math.sqrt(252.0))
        vol_60 = float(rets.iloc[-60:].std() * math.sqrt(252.0))
        dd = float(px.iloc[-1] / px.iloc[-60:].max() - 1.0)

        # Raw log-odds / scores for each regime
        scores = {
            "BULL_TREND": max(0.0, ret_60 * 10.0) + max(0.0, 0.20 - vol_20) * 3.0,
            "BEAR_TREND": max(0.0, -ret_60 * 10.0) + max(0.0, -dd - 0.05) * 5.0,
            "SIDEWAYS": max(0.0, 1.5 - abs(ret_60) * 15.0) + max(0.0, 0.18 - vol_20) * 2.0,
            "HIGH_VOL": max(0.0, (vol_20 - 0.20) * 12.0) + max(0.0, (vol_20 - vol_60) * 8.0),
            "LOW_VOL": max(0.0, (0.14 - vol_20) * 12.0),
            "CRISIS": max(0.0, (-dd - 0.12) * 15.0) + max(0.0, (vol_20 - 0.30) * 12.0),
        }
        # Softmax normalization with temperature scaling
        temp = max(0.1, float(getattr(self, "temperature", 1.0)))
        max_s = max(scores.values())
        exps = {k: math.exp(min(20.0, (v - max_s) / temp)) for k, v in scores.items()}
        total = sum(exps.values())
        return {k: round(v / total, 6) for k, v in exps.items()}

    @staticmethod
    def compute_brier_score(predicted: List[Dict[str, float]], realized_regimes: List[str]) -> float:
        """Multi-class Brier calibration score with strict probability-distribution validation."""
        if not predicted or len(predicted) != len(realized_regimes):
            raise ValueError("FAIL_CLOSED: predicted and realized_regimes must be non-empty and equal length.")
        total_err = 0.0
        for probs, actual in zip(predicted, realized_regimes):
            if actual not in REGIMES:
                raise ValueError(f"FAIL_CLOSED: Unknown realized regime {actual!r}.")
            _validate_probability_distribution(probs)
            for r in REGIMES:
                y = 1.0 if r == actual else 0.0
                total_err += (float(probs.get(r, 0.0)) - y) ** 2
        return round(total_err / len(predicted), 6)


# ---------------------------------------------------------------------------
# Task 14: Regime Transition Smoothing & Hysteresis
# ---------------------------------------------------------------------------

class RegimeTransitionController:
    """Smooths regime probabilities via EMA and enforces minimum dwell-time & margin hysteresis."""

    def __init__(
        self,
        ema_alpha: float = 0.25,
        switch_margin: float = 0.10,
        min_dwell_bars: int = 3,
        state_file: Optional[str] = None,
    ):
        self.ema_alpha = float(ema_alpha)
        self.switch_margin = float(switch_margin)
        self.min_dwell_bars = max(1, int(min_dwell_bars))
        self.state_file = state_file
        self.smoothed: Optional[Dict[str, float]] = None
        self.dominant_regime: Optional[str] = None
        self.bars_in_regime: int = 0
        self.update_count: int = 0
        if self.state_file:
            self._load()

    def to_dict(self) -> Dict[str, object]:
        return {
            "smoothed": self.smoothed,
            "dominant_regime": self.dominant_regime,
            "bars_in_regime": self.bars_in_regime,
            "update_count": self.update_count,
        }

    def load_dict(self, data: Dict[str, object]) -> None:
        if not isinstance(data, dict):
            raise ValueError("FAIL_CLOSED: Corrupt regime controller state (not a dict).")
        smoothed = data.get("smoothed")
        if smoothed is not None:
            _validate_probability_distribution(smoothed)  # type: ignore[arg-type]
        dom = data.get("dominant_regime")
        if dom is not None and dom not in REGIMES:
            raise ValueError(f"FAIL_CLOSED: Invalid persisted dominant_regime {dom!r}.")
        bars = int(data.get("bars_in_regime", 0) or 0)
        if bars < 0:
            raise ValueError(f"FAIL_CLOSED: Negative bars_in_regime {bars}.")
        ucount = int(data.get("update_count", 0) or 0)
        if ucount < 0:
            raise ValueError(f"FAIL_CLOSED: Negative update_count {ucount}.")
        self.smoothed = dict(smoothed) if smoothed else None  # type: ignore[arg-type]
        self.dominant_regime = str(dom) if dom else None
        self.bars_in_regime = bars
        self.update_count = ucount

    def _load_unlocked(self) -> None:
        import json
        import os
        if self.state_file and os.path.exists(self.state_file) and os.path.getsize(self.state_file) > 0:
            with open(self.state_file, "r", encoding="utf-8") as f:
                self.load_dict(json.load(f))

    def _save_unlocked(self, lease: object) -> None:
        import json
        import os
        os.makedirs(os.path.dirname(os.path.abspath(self.state_file)), exist_ok=True)
        tmp = f"{self.state_file}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(self.to_dict(), f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        with lease.atomic_write_guard():
            os.replace(tmp, self.state_file)

    def _load(self) -> None:
        import os
        from trading_system.app.bots.recovery_integrity import _file_lock
        if self.state_file and os.path.exists(self.state_file) and os.path.getsize(self.state_file) > 0:
            with _file_lock(self.state_file):
                self._load_unlocked()

    def _save(self) -> None:
        from trading_system.app.bots.recovery_integrity import _file_lock
        if self.state_file:
            with _file_lock(self.state_file) as lease:
                self._save_unlocked(lease)

    def _apply_update_in_memory(self, raw_probs: Dict[str, float]) -> Tuple[Dict[str, float], str]:
        if self.smoothed is None:
            self.smoothed = dict(raw_probs)
            self.dominant_regime = max(self.smoothed, key=self.smoothed.get)
            self.bars_in_regime = 1
            self.update_count += 1
            return dict(self.smoothed), self.dominant_regime

        updated = {
            r: (self.ema_alpha * raw_probs.get(r, 0.0)) + ((1.0 - self.ema_alpha) * self.smoothed.get(r, 0.0))
            for r in REGIMES
        }
        total = sum(updated.values())
        if total > 0:
            updated = {r: round(v / total, 6) for r, v in updated.items()}
        self.smoothed = updated

        top_r = max(updated, key=updated.get)
        if self.dominant_regime is None:
            self.dominant_regime = top_r
            self.bars_in_regime = 1
        elif top_r != self.dominant_regime:
            if (
                self.bars_in_regime >= self.min_dwell_bars
                and updated[top_r] >= updated.get(self.dominant_regime, 0.0) + self.switch_margin
            ):
                self.dominant_regime = top_r
                self.bars_in_regime = 1
            else:
                self.bars_in_regime += 1
        else:
            self.bars_in_regime += 1
        self.update_count += 1
        return dict(self.smoothed), self.dominant_regime

    def update(self, raw_probs: Dict[str, float]) -> Tuple[Dict[str, float], str]:
        _validate_probability_distribution(raw_probs)
        if self.state_file:
            from trading_system.app.bots.recovery_integrity import _file_lock
            with _file_lock(self.state_file) as lease:
                self._load_unlocked()
                res = self._apply_update_in_memory(raw_probs)
                self._save_unlocked(lease)
                return res
        return self._apply_update_in_memory(raw_probs)


# ---------------------------------------------------------------------------
# Task 15: Regime-to-Strategy Mapping
# ---------------------------------------------------------------------------

def map_regimes_to_strategy_budgets(
    regime_probs: Dict[str, float],
    eligible_families: Optional[List[str]] = None,
    regime_map: Optional[Dict[str, Dict[str, float]]] = None,
) -> Dict[str, float]:
    """Computes blended strategy-family weights weighted by regime probabilities."""
    rmap = regime_map or DEFAULT_REGIME_FAMILY_MAP
    budgets: Dict[str, float] = {}
    for regime, prob in regime_probs.items():
        if prob <= 0:
            continue
        for fam, w in rmap.get(regime, {}).items():
            if eligible_families is not None and fam not in eligible_families:
                continue
            budgets[fam] = budgets.get(fam, 0.0) + (prob * w)
    total = sum(budgets.values())
    if total <= 0:
        return {}
    return {k: round(v / total, 6) for k, v in budgets.items()}


# ---------------------------------------------------------------------------
# Task 16 & 17: Risk-Budgeted Allocator + Correlation/Overlap Guard
# ---------------------------------------------------------------------------

def _apply_weight_caps(raw_weights: Dict[str, float], max_strategy_weight: float, gross_cap: float) -> Dict[str, float]:
    total = sum(v for v in raw_weights.values() if math.isfinite(v) and v > 0)
    if total <= 0 or gross_cap <= 0 or max_strategy_weight <= 0:
        return {}
    weights = {s: (max(0.0, v) / total) * gross_cap for s, v in raw_weights.items() if math.isfinite(v) and v > 0}
    for _ in range(len(weights) + 2):
        capped = {s: min(max_strategy_weight, w) for s, w in weights.items()}
        rem = gross_cap - sum(capped.values())
        uncapped = [s for s, w in capped.items() if w < max_strategy_weight - 1e-9]
        if rem <= 1e-9 or not uncapped:
            weights = capped
            break
        u_sum = sum(capped[s] for s in uncapped)
        if u_sum <= 0:
            weights = capped
            break
        for s in uncapped:
            capped[s] += rem * (capped[s] / u_sum)
        weights = capped
    return {s: round(w, 6) for s, w in weights.items()}


def allocate_multi_strategy_portfolio(
    strategy_budgets: Dict[str, float],
    strategy_returns: pd.DataFrame,
    max_strategy_weight: float = 0.45,
    max_pair_corr: float = 0.75,
    gross_cap: float = 1.0,
) -> Dict[str, float]:
    """
    Combines regime-driven strategy budgets with inverse-vol risk parity,
    penalizes highly correlated pairs (> max_pair_corr), and enforces weight caps
    even in short-history fallbacks.
    """
    if not (math.isfinite(max_strategy_weight) and math.isfinite(gross_cap) and math.isfinite(max_pair_corr)):
        raise ValueError("FAIL_CLOSED: max_strategy_weight, gross_cap, and max_pair_corr must be finite.")
    if not (-1.0 <= float(max_pair_corr) <= 1.0):
        raise ValueError(f"FAIL_CLOSED: max_pair_corr={max_pair_corr} must be in [-1.0, 1.0].")
    active = [
        s for s, w in strategy_budgets.items()
        if w is not None and math.isfinite(float(w)) and float(w) > 0 and s in strategy_returns.columns
    ]
    if not active:
        return {}

    rets = strategy_returns[active].replace([np.inf, -np.inf], np.nan).dropna()
    if len(rets) < 20:
        return _apply_weight_caps({s: float(strategy_budgets[s]) for s in active}, max_strategy_weight, gross_cap)

    vols = {s: max(1e-4, float(rets[s].std() * math.sqrt(252.0))) for s in active}
    corr = rets.corr().fillna(0.0)

    overlap_penalty: Dict[str, float] = {}
    for s in active:
        excess_corr = sum(
            max(0.0, float(corr.loc[s, other]) - max_pair_corr)
            for other in active
            if other != s
        )
        overlap_penalty[s] = 1.0 / (1.0 + excess_corr * 2.0)

    raw_weights = {
        s: (float(strategy_budgets[s]) / vols[s]) * overlap_penalty[s]
        for s in active
    }
    return _apply_weight_caps(raw_weights, max_strategy_weight, gross_cap)


# ---------------------------------------------------------------------------
# Task 18: Portfolio-Level Drawdown & Liquidity Overlay
# ---------------------------------------------------------------------------

def apply_portfolio_risk_and_liquidity_overlay(
    target_weights: Dict[str, float],
    asset_adv_inr: Dict[str, float],
    portfolio_nav: float,
    cro_exposure_scale: float = 1.0,
    max_adv_participation: float = 0.05,
) -> Dict[str, float]:
    """
    Applies CRO exposure scaling and per-asset ADV liquidity participation caps.
    Fails closed (zeroes weight) if ADV is missing, non-finite, or <= 0.
    """
    if not (math.isfinite(float(max_adv_participation)) and 0.0 < float(max_adv_participation) <= 1.0):
        raise ValueError(f"FAIL_CLOSED: max_adv_participation={max_adv_participation} must be in (0.0, 1.0].")
    if not (math.isfinite(float(portfolio_nav)) and math.isfinite(float(cro_exposure_scale)) and portfolio_nav > 0):
        return {}
    scale = max(0.0, min(1.0, float(cro_exposure_scale)))
    out: Dict[str, float] = {}
    for sym, w in target_weights.items():
        if w is None or not math.isfinite(float(w)) or float(w) <= 0:
            continue
        raw_adv = asset_adv_inr.get(sym)
        if raw_adv is None or not math.isfinite(float(raw_adv)) or float(raw_adv) <= 0:
            # Fail closed on missing or invalid liquidity data
            continue
        adv = float(raw_adv)
        scaled_w = float(w) * scale
        max_liq_w = (adv * max_adv_participation) / float(portfolio_nav)
        scaled_w = min(scaled_w, max_liq_w)
        if scaled_w > 0:
            out[sym] = round(scaled_w, 6)
    return out
