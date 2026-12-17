"""End-to-end connected decision-chain integration test (Sets 1 -> 2 -> 3 -> 4)."""

from datetime import datetime, timezone
import numpy as np
import pandas as pd
import pytest

from trading_system.app.bots.etf_gold_bot import ETFGoldsPaperRunner
from trading_system.app.monitoring.readiness import (
    audit_execution_quality,
    evaluate_live_readiness_gate,
)
from trading_system.app.portfolio.market_intelligence import (
    ProbabilisticRegimeEngine,
    RegimeTransitionController,
    allocate_multi_strategy_portfolio,
    apply_portfolio_risk_and_liquidity_overlay,
    map_regimes_to_strategy_budgets,
)
from trading_system.app.research.research_lab import (
    ExperimentRecord,
    ExperimentRegistry,
    PurgedWalkForwardValidator,
    evaluate_net_robustness,
    promote_candidate_to_paper_shadow,
)


def test_connected_decision_chain_from_research_to_paper_execution(tmp_path):
    # 1. Set 2: Research -> Purged WFA -> Robustness -> Human-approved PAPER_SHADOW
    dates = pd.bdate_range("2021-01-01", "2024-12-31")
    rng = np.random.default_rng(77)
    strat_rets = pd.Series(0.0007 + rng.normal(0, 0.006, size=len(dates)), index=dates)

    wfa = PurgedWalkForwardValidator(holdout_start=pd.Timestamp("2024-06-01"), embargo_days=5)
    wfa_res = wfa.run_walk_forward_backtest(
        dates, [{"k": 1.0}], lambda idx, p: strat_rets.loc[idx] * p["k"], train_bars=252, oos_bars=63
    )
    rep = evaluate_net_robustness(wfa_res["oos_returns"], mc_paths=100)
    assert rep.passed is True

    reg = ExperimentRegistry(str(tmp_path / "exp.db"))
    reg.record(
        ExperimentRecord(
            experiment_id="CHAIN-EXP-1",
            hypothesis="Connected chain validation",
            strategy_family="macro_asset_allocation",
            params={"k": 1.0},
            seed=77,
            data_vintage_hash="v1",
            train_start="2021-01-01",
            train_end="2024-05-31",
            oos_start="2022-01-01",
            oos_end="2024-05-31",
            net_cagr=rep.net_cagr,
            net_sharpe=rep.net_sharpe,
            max_drawdown=rep.max_drawdown,
            deflated_sharpe=rep.deflated_sharpe,
            status="PASSED_WFA",
        )
    )
    ok_prom, _ = promote_candidate_to_paper_shadow(reg, "CHAIN-EXP-1", rep, "ETF_AND_GOLD", "rain2002", {"rain2002"})
    assert ok_prom is True

    # 2. Set 3: Market Intelligence -> Regime -> Allocator -> CRO & Liquidity Overlay
    px = pd.Series(100.0 * np.cumprod(1.0 + strat_rets.iloc[-80:].to_numpy()))
    probs = ProbabilisticRegimeEngine().estimate_probabilities(px)
    smoothed, _ = RegimeTransitionController().update(probs)
    budgets = map_regimes_to_strategy_budgets(smoothed, eligible_families=["macro_asset_allocation", "trend_momentum"])
    strat_df = pd.DataFrame({
        "macro_asset_allocation": strat_rets.iloc[-60:].to_numpy(),
        "trend_momentum": rng.normal(0.0005, 0.008, size=60),
    })
    weights = allocate_multi_strategy_portfolio(budgets, strat_df, max_strategy_weight=0.60)
    assert sum(weights.values()) == pytest.approx(1.0, abs=1e-3)
    overlay = apply_portfolio_risk_and_liquidity_overlay(
        {"GOLDBEES.NS": 0.5, "LTGILTBEES.NS": 0.5},
        {"GOLDBEES.NS": 500_000_000.0, "LTGILTBEES.NS": 500_000_000.0},
        portfolio_nav=80_000.0,
        cro_exposure_scale=1.0,
    )
    assert len(overlay) == 2

    # 3. Set 4 + Set 1: Readiness Gate blocks LIVE, allows PAPER_ONLY execution with SQLite journal
    readiness = evaluate_live_readiness_gate(
        verified_incubation_days=31,
        missed_sessions=0,
        worst_reconciliation_gap_pct=0.0,
        cro_is_halted=False,
        is_stale=False,
        execution_healthy=True,
        oos_net_sharpe=rep.net_sharpe,
        oos_max_dd=rep.max_drawdown,
        human_signed_off=False,
    )
    assert readiness.mode == "PAPER_ONLY"

    quotes = {"GOLDBEES.NS": 100.0, "MON100.NS": 200.0, "NIFTYBEES.NS": 250.0, "MID150BEES.NS": 200.0, "LTGILTBEES.NS": 30.0}
    inav = {"MON100.NS": (200.0, datetime.now(timezone.utc))}

    # Attempted LIVE mode without LIVE_ELIGIBLE readiness fails closed at order submission
    live_blocked_bot = ETFGoldsPaperRunner(
        state_file=str(tmp_path / "live_s.json"),
        trades_file=str(tmp_path / "live_t.csv"),
        equity_log_file=str(tmp_path / "live_e.csv"),
        execution_mode="LIVE",
        readiness_result=readiness,
    )
    with pytest.raises(RuntimeError, match="LIVE_BROKER_NOT_WIRED|Live order submission blocked by LiveReadinessGate"):
        live_blocked_bot.run_daily_cycle(quotes=quotes, inav_quotes=inav)

    # PAPER_ONLY succeeds and persists durable SQLite fills
    paper_bot = ETFGoldsPaperRunner(
        state_file=str(tmp_path / "p_s.json"),
        trades_file=str(tmp_path / "p_t.csv"),
        equity_log_file=str(tmp_path / "p_e.csv"),
        execution_mode="PAPER_ONLY",
        readiness_result=readiness,
    )
    res = paper_bot.run_daily_cycle(quotes=quotes, inav_quotes=inav)
    assert res["status"] == "SUCCESS"
    assert len(paper_bot.order_journal.get_all_fills()) == 5
