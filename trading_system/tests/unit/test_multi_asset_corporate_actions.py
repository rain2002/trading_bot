"""Regression tests for MultiAssetBacktester corporate-action event-date integrity."""

from unittest.mock import MagicMock

import pandas as pd
import pytest

from trading_system.app.backtesting.multi_asset_engine import MultiAssetBacktester
from trading_system.app.execution.paper import PaperExecutionAdapter
from trading_system.app.portfolio.basic import BasicPortfolio


def _build_hold_backtester(data_map, initial_cash=1000.0, initial_positions=None):
    portfolio = BasicPortfolio(initial_cash=initial_cash)
    if initial_positions:
        for sym, qty in initial_positions.items():
            portfolio.positions[sym] = float(qty)

    data_provider = MagicMock()
    data_provider.fetch_historical_data.side_effect = lambda sym, s, e: data_map[sym]

    strategy = MagicMock()
    strategy.generate_signals.return_value = {}

    constructor = MagicMock()
    constructor.generate_target_weights.side_effect = lambda signals, pit: {
        sym: "HOLD" for sym in portfolio.get_positions().keys()
    }

    risk_engine = MagicMock()
    risk_engine.evaluate_trade.return_value = False

    adapter = PaperExecutionAdapter(slippage_bps=0.0, fixed_fee=0.0)
    bt = MultiAssetBacktester(
        data_provider=data_provider,
        strategy=strategy,
        portfolio=portfolio,
        risk_engine=risk_engine,
        portfolio_constructor=constructor,
        execution_adapter=adapter,
        execute_next_bar=True,
    )
    return bt, portfolio


def _make_df(dates, closes, splits=None, dividends=None):
    n = len(dates)
    data = {
        "open": list(closes),
        "high": [c * 1.01 for c in closes],
        "low": [c * 0.99 for c in closes],
        "close": list(closes),
        "volume": [1000] * n,
    }
    if splits is not None:
        data["stock splits"] = list(splits)
    if dividends is not None:
        data["dividends"] = list(dividends)
    return pd.DataFrame(data, index=dates)


def test_split_applied_once_and_not_reapplied_when_symbol_has_no_bar():
    d0 = pd.Timestamp("2026-12-01", tz="UTC")
    d1 = pd.Timestamp("2026-12-02", tz="UTC")
    d2 = pd.Timestamp("2026-12-03", tz="UTC")
    d3 = pd.Timestamp("2026-12-04", tz="UTC")

    # SYM_A splits 2:1 on d1 and has NO bars on d2 or d3.
    df_a = _make_df([d0, d1], [100.0, 50.0], splits=[0.0, 2.0])
    df_b = _make_df([d0, d1, d2, d3], [10.0, 10.0, 10.0, 10.0], splits=[0.0, 0.0, 0.0, 0.0])

    bt, portfolio = _build_hold_backtester(
        {"SYM_A": df_a, "SYM_B": df_b},
        initial_cash=1000.0,
        initial_positions={"SYM_A": 10.0},
    )
    bt.run(["SYM_A", "SYM_B"], d0, d3, experiment_id="EXP-SPLIT-ONCE")

    # Must be 10 * 2 = 20, NOT 10 * 2 * 2 * 2 = 80.
    assert portfolio.positions["SYM_A"] == pytest.approx(20.0)
    assert portfolio.cash == pytest.approx(1000.0)


def test_dividend_applied_once_and_not_reapplied_when_symbol_has_no_bar():
    d0 = pd.Timestamp("2026-12-01", tz="UTC")
    d1 = pd.Timestamp("2026-12-02", tz="UTC")
    d2 = pd.Timestamp("2026-12-03", tz="UTC")
    d3 = pd.Timestamp("2026-12-04", tz="UTC")

    # SYM_A pays $2.50/share on d1 and has NO bars on d2 or d3.
    df_a = _make_df([d0, d1], [100.0, 97.5], dividends=[0.0, 2.5])
    df_b = _make_df([d0, d1, d2, d3], [10.0, 10.0, 10.0, 10.0], dividends=[0.0, 0.0, 0.0, 0.0])

    bt, portfolio = _build_hold_backtester(
        {"SYM_A": df_a, "SYM_B": df_b},
        initial_cash=1000.0,
        initial_positions={"SYM_A": 10.0},
    )
    bt.run(["SYM_A", "SYM_B"], d0, d3, experiment_id="EXP-DIV-ONCE")

    # Must add 10 * 2.5 = $25.00 once, NOT $75.00.
    assert portfolio.cash == pytest.approx(1025.0)
    assert portfolio.positions["SYM_A"] == pytest.approx(10.0)


def test_two_symbols_with_different_calendars_handled_independently():
    d0 = pd.Timestamp("2026-12-01", tz="UTC")
    d1 = pd.Timestamp("2026-12-02", tz="UTC")
    d2 = pd.Timestamp("2026-12-03", tz="UTC")
    d3 = pd.Timestamp("2026-12-04", tz="UTC")

    # SYM_A trades on d0, d2 (split 3:1 on d0, div $1 on d2)
    df_a = _make_df([d0, d2], [90.0, 30.0], splits=[3.0, 0.0], dividends=[0.0, 1.0])
    # SYM_B trades on d1, d3 (split 2:1 on d1, div $0.50 on d3)
    df_b = _make_df([d1, d3], [40.0, 20.0], splits=[2.0, 0.0], dividends=[0.0, 0.5])

    bt, portfolio = _build_hold_backtester(
        {"SYM_A": df_a, "SYM_B": df_b},
        initial_cash=500.0,
        initial_positions={"SYM_A": 4.0, "SYM_B": 6.0},
    )
    bt.run(["SYM_A", "SYM_B"], d0, d3, experiment_id="EXP-INDEP-CAL")

    # SYM_A: 4 -> 12 shares on d0, then div 12 * 1.0 = $12 on d2
    # SYM_B: 6 -> 12 shares on d1, then div 12 * 0.5 = $6 on d3
    assert portfolio.positions["SYM_A"] == pytest.approx(12.0)
    assert portfolio.positions["SYM_B"] == pytest.approx(12.0)
    assert portfolio.cash == pytest.approx(518.0)


def test_split_and_dividend_on_same_date_both_applied_in_order():
    d0 = pd.Timestamp("2026-12-01", tz="UTC")
    d1 = pd.Timestamp("2026-12-02", tz="UTC")
    d2 = pd.Timestamp("2026-12-03", tz="UTC")

    df_a = _make_df([d0, d1], [100.0, 50.0], splits=[0.0, 2.0], dividends=[0.0, 1.5])
    df_b = _make_df([d0, d1, d2], [10.0, 10.0, 10.0])

    bt, portfolio = _build_hold_backtester(
        {"SYM_A": df_a, "SYM_B": df_b},
        initial_cash=100.0,
        initial_positions={"SYM_A": 5.0},
    )
    bt.run(["SYM_A", "SYM_B"], d0, d2, experiment_id="EXP-BOTH-SAME-DATE")

    # Existing order: split first (5 * 2 = 10 shares), then dividend (10 * 1.5 = $15).
    assert portfolio.positions["SYM_A"] == pytest.approx(10.0)
    assert portfolio.cash == pytest.approx(115.0)


def test_multiple_timestamps_on_same_event_date_do_not_duplicate_actions():
    t0 = pd.Timestamp("2026-12-01 09:30:00", tz="UTC")
    t1 = pd.Timestamp("2026-12-01 15:30:00", tz="UTC")
    t2 = pd.Timestamp("2026-12-01 15:30:00", tz="UTC")  # exact duplicate row
    t3 = pd.Timestamp("2026-12-02 09:30:00", tz="UTC")

    df_a = _make_df(
        [t0, t1, t2],
        [100.0, 50.0, 50.0],
        splits=[2.0, 2.0, 2.0],
        dividends=[1.0, 1.0, 1.0],
    )
    df_b = _make_df([t0, t3], [10.0, 10.0])

    bt, portfolio = _build_hold_backtester(
        {"SYM_A": df_a, "SYM_B": df_b},
        initial_cash=200.0,
        initial_positions={"SYM_A": 10.0},
    )
    bt.run(["SYM_A", "SYM_B"], t0, t3, experiment_id="EXP-SAME-DATE-DUP")

    assert portfolio.positions["SYM_A"] == pytest.approx(20.0)
    assert portfolio.cash == pytest.approx(220.0)


def test_invalid_or_ambiguous_corporate_action_dates_and_values_fail_closed():
    d0 = pd.Timestamp("2026-12-01", tz="UTC")
    d1 = pd.Timestamp("2026-12-02", tz="UTC")
    t0 = pd.Timestamp("2026-12-01 09:30:00", tz="UTC")
    t1 = pd.Timestamp("2026-12-01 15:30:00", tz="UTC")

    # 1. NaT index entry fails closed
    df_nat = _make_df([d0, pd.NaT], [100.0, 100.0], splits=[0.0, 2.0])
    bt, _ = _build_hold_backtester({"SYM_A": df_nat}, initial_positions={"SYM_A": 1.0})
    with pytest.raises(ValueError, match="FAIL_CLOSED: SYM_A index contains missing/NaT timestamps"):
        bt.run(["SYM_A"], d0, d1, experiment_id="EXP-NAT")

    # 2. Unparseable string index entry fails closed
    df_bad_idx = _make_df(["not-a-date"], [100.0], dividends=[1.0])
    bt, _ = _build_hold_backtester({"SYM_A": df_bad_idx}, initial_positions={"SYM_A": 1.0})
    with pytest.raises(ValueError, match="FAIL_CLOSED: SYM_A index must be a pandas DatetimeIndex"):
        bt.run(["SYM_A"], d0, d1, experiment_id="EXP-BAD-IDX")

    # 3. Conflicting duplicate split values on the exact same timestamp fail closed
    df_dup_ts = _make_df([d0, d0], [100.0, 100.0], splits=[2.0, 3.0])
    bt, _ = _build_hold_backtester({"SYM_A": df_dup_ts}, initial_positions={"SYM_A": 1.0})
    with pytest.raises(ValueError, match="FAIL_CLOSED: Ambiguous stock splits"):
        bt.run(["SYM_A"], d0, d1, experiment_id="EXP-DUP-TS-SPLIT")

    # 4. Conflicting dividend values on different timestamps of the same event date fail closed
    df_dup_day = _make_df([t0, t1], [100.0, 99.0], dividends=[1.0, 2.0])
    bt, _ = _build_hold_backtester({"SYM_A": df_dup_day}, initial_positions={"SYM_A": 1.0})
    with pytest.raises(ValueError, match="FAIL_CLOSED: Ambiguous dividends on event date"):
        bt.run(["SYM_A"], t0, d1, experiment_id="EXP-DUP-DAY-DIV")

    # 5. Negative or non-finite action value fails closed
    df_neg = _make_df([d0], [100.0], dividends=[-1.0])
    bt, _ = _build_hold_backtester({"SYM_A": df_neg}, initial_positions={"SYM_A": 1.0})
    with pytest.raises(ValueError, match="FAIL_CLOSED: Invalid dividends value"):
        bt.run(["SYM_A"], d0, d1, experiment_id="EXP-NEG-DIV")

    df_inf = _make_df([d0], [100.0], splits=[float("inf")])
    bt, _ = _build_hold_backtester({"SYM_A": df_inf}, initial_positions={"SYM_A": 1.0})
    with pytest.raises(ValueError, match="FAIL_CLOSED: Invalid stock splits value"):
        bt.run(["SYM_A"], d0, d1, experiment_id="EXP-INF-SPLIT")


def test_source_dataframes_are_not_mutated():
    d0 = pd.Timestamp("2026-12-01", tz="UTC")
    d1 = pd.Timestamp("2026-12-02", tz="UTC")
    d2 = pd.Timestamp("2026-12-03", tz="UTC")

    df_a = _make_df([d0, d1], [100.0, 50.0], splits=[0.0, 2.0], dividends=[0.0, 1.0])
    df_b = _make_df([d0, d1, d2], [20.0, 21.0, 22.0], splits=[0.0, 0.0, 0.0], dividends=[0.0, 0.0, 0.0])

    df_a_before = df_a.copy(deep=True)
    df_b_before = df_b.copy(deep=True)

    bt, _ = _build_hold_backtester(
        {"SYM_A": df_a, "SYM_B": df_b},
        initial_cash=1000.0,
        initial_positions={"SYM_A": 10.0},
    )
    bt.run(["SYM_A", "SYM_B"], d0, d2, experiment_id="EXP-NO-MUTATE")

    pd.testing.assert_frame_equal(df_a, df_a_before)
    pd.testing.assert_frame_equal(df_b, df_b_before)


def test_numeric_and_boolean_timestamps_and_indexes_fail_closed():
    from trading_system.app.backtesting.multi_asset_engine import _normalize_event_date

    d0 = pd.Timestamp("2026-12-01", tz="UTC")
    d1 = pd.Timestamp("2026-12-02", tz="UTC")

    # Direct helper rejects coerced primitives
    for bad_ts in [0, 123456789, 1.5, True, False, None, pd.NaT, "2026-12-01"]:
        with pytest.raises(ValueError, match="FAIL_CLOSED: Invalid"):
            _normalize_event_date(bad_ts, label="unit")

    # Numeric integer index fails closed without modifying portfolio
    df_int = _make_df([1700000000, 1700086400], [100.0, 50.0], splits=[0.0, 2.0])
    bt, portfolio = _build_hold_backtester({"SYM_A": df_int}, initial_cash=500.0, initial_positions={"SYM_A": 5.0})
    with pytest.raises(ValueError, match="FAIL_CLOSED: SYM_A index must be a pandas DatetimeIndex"):
        bt.run(["SYM_A"], d0, d1, experiment_id="EXP-INT-IDX")
    assert portfolio.positions["SYM_A"] == pytest.approx(5.0)
    assert portfolio.cash == pytest.approx(500.0)

    # Numeric float index fails closed
    df_float = _make_df([100.5, 101.5], [100.0, 100.0], dividends=[0.0, 2.0])
    bt, portfolio = _build_hold_backtester({"SYM_A": df_float}, initial_cash=500.0, initial_positions={"SYM_A": 5.0})
    with pytest.raises(ValueError, match="FAIL_CLOSED: SYM_A index must be a pandas DatetimeIndex"):
        bt.run(["SYM_A"], d0, d1, experiment_id="EXP-FLOAT-IDX")
    assert portfolio.positions["SYM_A"] == pytest.approx(5.0)
    assert portfolio.cash == pytest.approx(500.0)

    # Boolean index fails closed
    df_bool = _make_df([True, False], [100.0, 100.0], splits=[2.0, 0.0])
    bt, portfolio = _build_hold_backtester({"SYM_A": df_bool}, initial_cash=500.0, initial_positions={"SYM_A": 5.0})
    with pytest.raises(ValueError, match="FAIL_CLOSED: SYM_A index must be a pandas DatetimeIndex"):
        bt.run(["SYM_A"], d0, d1, experiment_id="EXP-BOOL-IDX")
    assert portfolio.positions["SYM_A"] == pytest.approx(5.0)
    assert portfolio.cash == pytest.approx(500.0)


def test_mixed_and_inconsistent_timezones_fail_closed():
    d0_utc = pd.Timestamp("2026-12-01", tz="UTC")
    d1_utc = pd.Timestamp("2026-12-02", tz="UTC")
    d0_naive = pd.Timestamp("2026-12-01")
    d1_naive = pd.Timestamp("2026-12-02")
    d0_ny = pd.Timestamp("2026-12-01", tz="America/New_York")
    d1_ny = pd.Timestamp("2026-12-02", tz="America/New_York")

    # 1. Mixed tz-aware and tz-naive within a single symbol index
    df_mixed = _make_df([d0_utc, d1_naive], [100.0, 50.0], splits=[0.0, 2.0])
    bt, portfolio = _build_hold_backtester({"SYM_A": df_mixed}, initial_cash=100.0, initial_positions={"SYM_A": 4.0})
    with pytest.raises(ValueError, match="FAIL_CLOSED: SYM_A index must be a pandas DatetimeIndex"):
        bt.run(["SYM_A"], d0_utc, d1_utc, experiment_id="EXP-MIXED-TZ")
    assert portfolio.positions["SYM_A"] == pytest.approx(4.0)
    assert portfolio.cash == pytest.approx(100.0)

    # 2. Aware (UTC) vs naive across symbols
    df_a_utc = _make_df([d0_utc, d1_utc], [100.0, 100.0], dividends=[0.0, 1.0])
    df_b_naive = _make_df([d0_naive, d1_naive], [50.0, 50.0])
    bt, portfolio = _build_hold_backtester(
        {"SYM_A": df_a_utc, "SYM_B": df_b_naive},
        initial_cash=100.0,
        initial_positions={"SYM_A": 4.0},
    )
    with pytest.raises(ValueError, match="FAIL_CLOSED: Inconsistent timezone convention across symbol indexes"):
        bt.run(["SYM_A", "SYM_B"], d0_utc, d1_utc, experiment_id="EXP-AWARE-VS-NAIVE")
    assert portfolio.cash == pytest.approx(100.0)

    # 3. Different tz-aware zones across symbols (UTC vs America/New_York)
    df_b_ny = _make_df([d0_ny, d1_ny], [50.0, 50.0])
    bt, portfolio = _build_hold_backtester(
        {"SYM_A": df_a_utc, "SYM_B": df_b_ny},
        initial_cash=100.0,
        initial_positions={"SYM_A": 4.0},
    )
    with pytest.raises(ValueError, match="FAIL_CLOSED: Inconsistent timezone convention across symbol indexes"):
        bt.run(["SYM_A", "SYM_B"], d0_utc, d1_utc, experiment_id="EXP-UTC-VS-NY")
    assert portfolio.cash == pytest.approx(100.0)


def test_unsorted_datetime_index_fails_closed_without_portfolio_mutation():
    d0 = pd.Timestamp("2026-12-01", tz="UTC")
    d1 = pd.Timestamp("2026-12-02", tz="UTC")
    d2 = pd.Timestamp("2026-12-03", tz="UTC")

    df_unsorted = _make_df([d0, d2, d1], [100.0, 50.0, 50.0], splits=[0.0, 2.0, 0.0], dividends=[0.0, 1.0, 0.0])
    bt, portfolio = _build_hold_backtester(
        {"SYM_A": df_unsorted},
        initial_cash=500.0,
        initial_positions={"SYM_A": 10.0},
    )
    with pytest.raises(ValueError, match="FAIL_CLOSED: SYM_A index must be sorted in non-decreasing chronological order"):
        bt.run(["SYM_A"], d0, d2, experiment_id="EXP-UNSORTED")
    assert portfolio.positions["SYM_A"] == pytest.approx(10.0)
    assert portfolio.cash == pytest.approx(500.0)


def test_non_decreasing_ordered_index_with_identical_duplicates_passes():
    d0 = pd.Timestamp("2026-12-01", tz="UTC")
    d1 = pd.Timestamp("2026-12-02", tz="UTC")
    d2 = pd.Timestamp("2026-12-03", tz="UTC")

    df_ordered_dup = _make_df(
        [d0, d1, d1, d2],
        [100.0, 50.0, 50.0, 51.0],
        splits=[0.0, 2.0, 2.0, 0.0],
        dividends=[0.0, 1.5, 1.5, 0.0],
    )
    bt, portfolio = _build_hold_backtester(
        {"SYM_A": df_ordered_dup},
        initial_cash=200.0,
        initial_positions={"SYM_A": 5.0},
    )
    bt.run(["SYM_A"], d0, d2, experiment_id="EXP-ORDERED-DUP")
    assert portfolio.positions["SYM_A"] == pytest.approx(10.0)
    assert portfolio.cash == pytest.approx(215.0)
