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
        # Softmax normalization
        max_s = max(scores.values())
        exps = {k: math.exp(min(20.0, v - max_s)) for k, v in scores.items()}
        total = sum(exps.values())
        return {k: round(v / total, 6) for k, v in exps.items()}


# ---------------------------------------------------------------------------
# Task 14: Regime Transition Smoothing & Hysteresis
# ---------------------------------------------------------------------------

class RegimeTransitionController:
    """Smooths regime probabilities via EMA and enforces minimum dwell hysteresis."""

    def __init__(self, ema_alpha: float = 0.25, switch_margin: float = 0.10):
        self.ema_alpha = float(ema_alpha)
        self.switch_margin = float(switch_margin)
        self.smoothed: Optional[Dict[str, float]] = None
        self.dominant_regime: Optional[str] = None

    def update(self, raw_probs: Dict[str, float]) -> Tuple[Dict[str, float], str]:
        if self.smoothed is None:
            self.smoothed = dict(raw_probs)
            self.dominant_regime = max(self.smoothed, key=self.smoothed.get)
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
        elif top_r != self.dominant_regime:
            if updated[top_r] >= updated.get(self.dominant_regime, 0.0) + self.switch_margin:
                self.dominant_regime = top_r
        return dict(self.smoothed), self.dominant_regime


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

def allocate_multi_strategy_portfolio(
    strategy_budgets: Dict[str, float],
    strategy_returns: pd.DataFrame,
    max_strategy_weight: float = 0.45,
    max_pair_corr: float = 0.75,
    gross_cap: float = 1.0,
) -> Dict[str, float]:
    """
    Combines regime-driven strategy budgets with inverse-vol risk parity,
    penalizes highly correlated pairs (> max_pair_corr), and enforces weight caps.
    """
    active = [s for s, w in strategy_budgets.items() if w > 0 and s in strategy_returns.columns]
    if not active:
        return {}

    rets = strategy_returns[active].dropna()
    if len(rets) < 20:
        total = sum(strategy_budgets[s] for s in active)
        return {s: round((strategy_budgets[s] / total) * gross_cap, 6) for s in active} if total > 0 else {}

    vols = {s: max(1e-4, float(rets[s].std() * math.sqrt(252.0))) for s in active}
    corr = rets.corr().fillna(0.0)

    # Task 17: Penalize strategies sharing high pairwise correlation (> max_pair_corr)
    overlap_penalty: Dict[str, float] = {}
    for s in active:
        excess_corr = sum(
            max(0.0, float(corr.loc[s, other]) - max_pair_corr)
            for other in active
            if other != s
        )
        overlap_penalty[s] = 1.0 / (1.0 + excess_corr * 2.0)

    raw_weights = {
        s: (strategy_budgets[s] / vols[s]) * overlap_penalty[s]
        for s in active
    }
    total = sum(raw_weights.values())
    if total <= 0:
        return {}

    weights = {s: (v / total) * gross_cap for s, v in raw_weights.items()}
    # Iterative cap enforcement
    for _ in range(5):
        capped = {s: min(max_strategy_weight, w) for s, w in weights.items()}
        rem = gross_cap - sum(capped.values())
        uncapped = [s for s, w in capped.items() if w < max_strategy_weight - 1e-6]
        if rem <= 1e-6 or not uncapped:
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
    Applies CRO exposure scaling and per-asset ADV liquidity participation caps
    to final portfolio weights.
    """
    scale = max(0.0, min(1.0, float(cro_exposure_scale)))
    out: Dict[str, float] = {}
    for sym, w in target_weights.items():
        scaled_w = max(0.0, float(w) * scale)
        adv = float(asset_adv_inr.get(sym, 0.0) or 0.0)
        if portfolio_nav > 0 and adv > 0:
            max_liq_w = (adv * max_adv_participation) / portfolio_nav
            scaled_w = min(scaled_w, max_liq_w)
        elif portfolio_nav > 0 and sym in asset_adv_inr and adv <= 0:
            scaled_w = 0.0
        if scaled_w > 0:
            out[sym] = round(scaled_w, 6)
    return out
