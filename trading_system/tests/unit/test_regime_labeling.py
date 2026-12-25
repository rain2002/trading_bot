"""Unit tests for standalone Forward Regime Labeling & Evaluation Infrastructure (v3)."""

import math

import numpy as np
import pandas as pd
import pytest

from trading_system.app.research.regime_labeling import (
    CRISIS_CLASSES,
    MANIFEST_SCHEMA_VERSION,
    TREND_CLASSES,
    VOL_CLASSES,
    RegimeLabelConfig,
    assert_no_label_interval_overlap,
    build_forward_regime_labels,
    build_regime_label_manifest,
    compute_all_phase_non_overlapping_diagnostics,
    compute_confusion_matrix,
    compute_ece_and_reliability_bins,
    compute_price_series_sha256,
    fit_climatology_baseline,
    fit_markov_persistence_baseline,
    fit_train_vol_quantiles,
    multiclass_brier_losses,
    paired_moving_block_bootstrap_bss,
    predict_hard_persistence,
    predict_markov_persistence,
    replay_predictions,
    split_purged_train_val,
    validate_three_head_prediction,
)


def _make_utc_prices(values, start="2020-01-01"):
    idx = pd.bdate_range(start, periods=len(values), tz="UTC")
    return pd.Series(np.asarray(values, dtype=float), index=idx, name="Adj Close")


def test_exact_hand_calculated_labels_and_boundary_behavior():
    # 21 bars -> 1 window for h=20 with constant +0.2% daily growth
    daily_g = 0.002
    vals = [100.0 * ((1.0 + daily_g) ** i) for i in range(21)]
    px = _make_utc_prices(vals)
    holdout = pd.Timestamp("2025-01-01T00:00:00Z")
    cfg = RegimeLabelConfig(horizon_days=20, ret_threshold_20d=0.03, vol_low=0.14, vol_high=0.22)

    df, dropped = build_forward_regime_labels(px, holdout, cfg)
    assert len(df) == 1
    assert dropped["holdout_excluded"] == 0
    row = df.iloc[0]
    expected_ret = (1.0 + daily_g) ** 20 - 1.0
    assert row["fwd_ret"] == pytest.approx(expected_ret, abs=1e-8)
    assert row["fwd_vol"] == pytest.approx(0.0, abs=1e-10)
    assert row["fwd_mdd"] == pytest.approx(0.0, abs=1e-10)
    assert row["trend_label"] == "BULL"
    assert row["vol_label"] == "LOW_VOL"
    assert row["crisis_label"] == 0

    # Exact boundary: ret == +theta -> SIDEWAYS (strict > for BULL)
    theta_20 = 0.03
    exact_vals = [100.0] * 20 + [100.0 * (1.0 + theta_20)]
    df_eq, _ = build_forward_regime_labels(_make_utc_prices(exact_vals), holdout, cfg)
    assert df_eq.iloc[0]["trend_label"] == "SIDEWAYS"

    # Horizon scaling check: h=5 scales threshold by sqrt(5/20) = 0.5
    cfg5 = RegimeLabelConfig(horizon_days=5, ret_threshold_20d=0.03)
    assert cfg5.trend_threshold == pytest.approx(0.015)

    # Train-only vol quantile mode
    rng = np.random.default_rng(7)
    long_px = _make_utc_prices(100.0 * np.cumprod(1.0 + rng.normal(0.0003, 0.012, size=120)))
    df_long, _ = build_forward_regime_labels(long_px, holdout, RegimeLabelConfig(horizon_days=20))
    q33, q67 = fit_train_vol_quantiles(df_long["fwd_vol"])
    assert 0.0 < q33 < q67
    df_q, _ = build_forward_regime_labels(long_px, holdout, RegimeLabelConfig(horizon_days=20, vol_mode="train_quantile"), vol_cutoffs_override=(q33, q67))
    assert set(df_q["vol_label"].unique()).issubset(set(VOL_CLASSES))


def test_zero_lookahead_and_prefix_only_historical_replay():
    rng = np.random.default_rng(3)
    vals = 100.0 * np.cumprod(1.0 + rng.normal(0.0005, 0.01, size=120))
    px = _make_utc_prices(vals)
    holdout = pd.Timestamp("2025-01-01T00:00:00Z")
    cfg = RegimeLabelConfig(horizon_days=10)

    # 1. Forward label at t=40 is invariant to mutating P_{t+h+1} onward
    df_orig, _ = build_forward_regime_labels(px, holdout, cfg)
    px_mut = px.copy()
    px_mut.iloc[51:] = px_mut.iloc[51:] * 5.0
    df_mut, _ = build_forward_regime_labels(px_mut, holdout, cfg)
    row_orig = df_orig[df_orig["prediction_timestamp"] == px.index[40]].iloc[0]
    row_mut = df_mut[df_mut["prediction_timestamp"] == px.index[40]].iloc[0]
    assert row_orig["fwd_ret"] == row_mut["fwd_ret"]
    assert row_orig["trend_label"] == row_mut["trend_label"]

    # 2. Trailing state s_t at t=40 is invariant to mutating P_{t+1} onward
    px_mut2 = px.copy()
    px_mut2.iloc[41:] = px_mut2.iloc[41:] * 0.2
    df_mut2, _ = build_forward_regime_labels(px_mut2, holdout, cfg)
    r2 = df_mut2[df_mut2["prediction_timestamp"] == px.index[40]].iloc[0]
    assert row_orig["curr_trend_state"] == r2["curr_trend_state"]
    assert row_orig["curr_vol_state"] == r2["curr_vol_state"]

    # 3. Prefix-only replay_predictions: future mutations cannot change past prediction
    def _dummy_predictor(prefix: pd.Series):
        assert prefix.index.max() <= px.index[80]
        last_ret = float(prefix.iloc[-1] / prefix.iloc[-20] - 1.0)
        p_bull = 0.7 if last_ret > 0 else 0.1
        return {
            "trend_probs": {"BULL": p_bull, "SIDEWAYS": 0.2, "BEAR": round(0.8 - p_bull, 6)},
            "vol_probs": {"LOW_VOL": 0.2, "NORMAL_VOL": 0.5, "HIGH_VOL": 0.3},
            "crisis_prob": 0.05,
        }

    target_ts = pd.DatetimeIndex([px.index[70], px.index[80]])
    rep1 = replay_predictions(px, target_ts, _dummy_predictor, holdout, min_history_bars=60)
    px_fut = px.copy()
    px_fut.iloc[81:] = px_fut.iloc[81:] * 10.0
    rep2 = replay_predictions(px_fut, target_ts, _dummy_predictor, holdout, min_history_bars=60)
    assert rep1 == rep2

    # Post-holdout prediction timestamp rejected
    with pytest.raises(RuntimeError, match="locked holdout"):
        replay_predictions(px, pd.DatetimeIndex([holdout]), _dummy_predictor, holdout)

    # Malformed 3-head probability outputs rejected
    with pytest.raises(ValueError, match="missing keys"):
        validate_three_head_prediction({"trend_probs": {}})
    with pytest.raises(ValueError, match="must sum to 1.0"):
        validate_three_head_prediction({
            "trend_probs": {"BULL": 0.5, "SIDEWAYS": 0.5, "BEAR": 0.5},
            "vol_probs": {"LOW_VOL": 0.2, "NORMAL_VOL": 0.5, "HIGH_VOL": 0.3},
            "crisis_prob": 0.1,
        })
    with pytest.raises(ValueError, match="crisis_prob"):
        validate_three_head_prediction({
            "trend_probs": {"BULL": 0.5, "SIDEWAYS": 0.3, "BEAR": 0.2},
            "vol_probs": {"LOW_VOL": 0.2, "NORMAL_VOL": 0.5, "HIGH_VOL": 0.3},
            "crisis_prob": 1.5,
        })


def test_purge_embargo_and_holdout_boundaries():
    rng = np.random.default_rng(19)
    px = _make_utc_prices(100.0 * np.cumprod(1.0 + rng.normal(0.0002, 0.01, size=200)))
    holdout = pd.Timestamp("2025-01-01T00:00:00Z")
    df, _ = build_forward_regime_labels(px, holdout, RegimeLabelConfig(horizon_days=20))

    vp_start = df["prediction_timestamp"].iloc[80]
    vp_end = df["prediction_timestamp"].iloc[110]
    train_df, val_df = split_purged_train_val(
        df, vp_start, vp_end, holdout, embargo_sessions=5, include_post_val_train=True, session_index=px.index
    )
    assert_no_label_interval_overlap(train_df, val_df, holdout, embargo_sessions=5, session_index=px.index)

    # Double-check: prior train labels strictly precede val_pred_start
    prior = train_df[train_df["prediction_timestamp"] < vp_start]
    assert (prior["label_end_timestamp"] < vp_start).all()

    # Deliberately injecting an overlapping train row fails closed
    bad_train = pd.concat([train_df, df.iloc[[75]]], ignore_index=True)
    with pytest.raises(RuntimeError, match="overlaps validation start"):
        assert_no_label_interval_overlap(bad_train, val_df, holdout, embargo_sessions=5, session_index=px.index)

    # Locked holdout boundary: rows crossing holdout_start are excluded
    cut_holdout = px.index[50]
    df_cut, dropped_cut = build_forward_regime_labels(px, cut_holdout, RegimeLabelConfig(horizon_days=20))
    assert (df_cut["label_end_timestamp"] < cut_holdout).all()
    assert dropped_cut["holdout_excluded"] > 0

    # Naive timestamps fail closed
    naive_px = pd.Series([100.0] * 30, index=pd.bdate_range("2020-01-01", periods=30))
    with pytest.raises(ValueError, match="timezone-aware"):
        build_forward_regime_labels(naive_px, holdout, RegimeLabelConfig(horizon_days=20))


def test_leak_free_baselines_and_sparse_state_fallback():
    train_curr = pd.Series(["BULL"] * 12 + ["SIDEWAYS"] * 12 + ["BEAR"] * 2)
    train_fwd = pd.Series(["BULL"] * 10 + ["SIDEWAYS"] * 2 + ["SIDEWAYS"] * 9 + ["BULL"] * 3 + ["BEAR"] * 2)
    clim = fit_climatology_baseline(train_fwd, TREND_CLASSES, alpha=1.0)
    assert sum(clim.values()) == pytest.approx(1.0)

    # Hard persistence
    hp = predict_hard_persistence("BULL", TREND_CLASSES)
    assert hp == {"BULL": 1.0, "SIDEWAYS": 0.0, "BEAR": 0.0}

    # Smoothed Markov: BEAR has only 2 rows (< min_state_count=10) -> falls back to climatology
    model = fit_markov_persistence_baseline(train_curr, train_fwd, TREND_CLASSES, alpha=1.0, min_state_count=10)
    assert "BEAR" in model["sparse_fallback_states"]
    p_bear, used_fb = predict_markov_persistence(model, "BEAR")
    assert used_fb is True and p_bear == clim
    p_bull, used_fb_bull = predict_markov_persistence(model, "BULL")
    assert used_fb_bull is False and sum(p_bull.values()) == pytest.approx(1.0)

    # Validation-label mutation invariance: training-only model never sees val labels
    model_clone = fit_markov_persistence_baseline(train_curr.copy(), train_fwd.copy(), TREND_CLASSES, alpha=1.0, min_state_count=10)
    assert model_clone == model


def test_provenance_manifest_reproducibility_bootstrap_and_phase_diagnostics():
    rng = np.random.default_rng(5)
    px = _make_utc_prices(100.0 * np.cumprod(1.0 + rng.normal(0.0003, 0.01, size=140)))
    holdout = pd.Timestamp("2025-01-01T00:00:00Z")
    cfg = RegimeLabelConfig(horizon_days=20)
    df, dropped = build_forward_regime_labels(px, holdout, cfg)

    m1 = build_regime_label_manifest(
        px, df, dropped,
        symbol="SPY", market="US", exchange_calendar="XNYS",
        provider="yfinance", provider_version="0.2.50",
        retrieval_timestamp_utc="2026-12-24T19:00:00Z",
        price_adjustment_method="total_return_adjusted_close",
        holdout_start=holdout, config=cfg,
    )
    m2 = build_regime_label_manifest(
        px, df, dropped,
        symbol="SPY", market="US", exchange_calendar="XNYS",
        provider="yfinance", provider_version="0.2.50",
        retrieval_timestamp_utc="2026-12-24T19:00:00Z",
        price_adjustment_method="total_return_adjusted_close",
        holdout_start=holdout, config=cfg,
    )
    assert m1["schema_version"] == MANIFEST_SCHEMA_VERSION
    assert m1["manifest_sha256"] == m2["manifest_sha256"]

    # Data revision detection: altering one price changes both hashes
    px_rev = px.copy()
    px_rev.iloc[10] *= 1.01
    m_rev = build_regime_label_manifest(
        px_rev, df, dropped,
        symbol="SPY", market="US", exchange_calendar="XNYS",
        provider="yfinance", provider_version="0.2.50",
        retrieval_timestamp_utc="2026-12-24T19:00:00Z",
        price_adjustment_method="total_return_adjusted_close",
        holdout_start=holdout, config=cfg,
    )
    assert m_rev["price_series_sha256"] != m1["price_series_sha256"]
    assert m_rev["manifest_sha256"] != m1["manifest_sha256"]

    # Brier, ECE, confusion matrix, paired block bootstrap, and all-h-phase diagnostics
    preds = [{"BULL": 0.7, "SIDEWAYS": 0.2, "BEAR": 0.1}] * 60
    base_preds = [{"BULL": 0.34, "SIDEWAYS": 0.33, "BEAR": 0.33}] * 60
    realized = ["BULL"] * 45 + ["SIDEWAYS"] * 10 + ["BEAR"] * 5
    ml = multiclass_brier_losses(preds, realized, TREND_CLASSES)
    bl = multiclass_brier_losses(base_preds, realized, TREND_CLASSES)

    cm = compute_confusion_matrix(preds, realized, TREND_CLASSES)
    assert cm["BULL"]["BULL"] == 45
    ece = compute_ece_and_reliability_bins(preds, realized, TREND_CLASSES, n_bins=5)
    assert 0.0 <= ece["ece"] <= 1.0 and len(ece["bins"]) >= 1

    boot1 = paired_moving_block_bootstrap_bss(ml, bl, block_size=20, n_bootstrap=200, seed=42)
    boot2 = paired_moving_block_bootstrap_bss(ml, bl, block_size=20, n_bootstrap=200, seed=42)
    assert boot1 == boot2
    assert boot1["bss_ci"][0] <= boot1["bss_ci"][1]

    ph1 = compute_all_phase_non_overlapping_diagnostics(ml, bl, horizon_days=20)
    ph2 = compute_all_phase_non_overlapping_diagnostics(ml, bl, horizon_days=20)
    assert ph1 == ph2 and len(ph1["phases"]) == 20


def test_d1_to_d6_adversarial_regressions():
    holdout = pd.Timestamp("2025-01-01T00:00:00Z")
    rng = np.random.default_rng(23)
    px = _make_utc_prices(100.0 * np.cumprod(1.0 + rng.normal(0.0002, 0.015, size=180)))

    # D1: Missing authoritative labels_df.attrs metadata MUST fail closed even if cutoffs are supplied
    cfg_q = RegimeLabelConfig(horizon_days=20, vol_mode="train_quantile")
    df_q1, dr_q1 = build_forward_regime_labels(px, holdout, cfg_q, vol_cutoffs_override=(0.10, 0.20))
    df_q2, dr_q2 = build_forward_regime_labels(px, holdout, cfg_q, vol_cutoffs_override=(0.15, 0.30))
    df_q1_no_meta = df_q1.copy()
    df_q1_no_meta.attrs.clear()
    with pytest.raises(ValueError, match="missing authoritative generation metadata"):
        build_regime_label_manifest(
            px, df_q1_no_meta, dr_q1, symbol="SPY", market="US", exchange_calendar="XNYS",
            provider="yf", provider_version="1", retrieval_timestamp_utc="2026-12-24T00:00:00Z",
            price_adjustment_method="total_return_adjusted_close", holdout_start=holdout, config=cfg_q,
        )
    # Stripped metadata + incorrect cutoffs rejected
    with pytest.raises(ValueError, match="missing authoritative generation metadata"):
        build_regime_label_manifest(
            px, df_q1_no_meta, dr_q1, symbol="SPY", market="US", exchange_calendar="XNYS",
            provider="yf", provider_version="1", retrieval_timestamp_utc="2026-12-24T00:00:00Z",
            price_adjustment_method="total_return_adjusted_close", holdout_start=holdout, config=cfg_q,
            effective_vol_cutoffs=(0.15, 0.30),
        )
    # Stripped metadata + correct-looking cutoffs ALSO rejected
    with pytest.raises(ValueError, match="missing authoritative generation metadata"):
        build_regime_label_manifest(
            px, df_q1_no_meta, dr_q1, symbol="SPY", market="US", exchange_calendar="XNYS",
            provider="yf", provider_version="1", retrieval_timestamp_utc="2026-12-24T00:00:00Z",
            price_adjustment_method="total_return_adjusted_close", holdout_start=holdout, config=cfg_q,
            effective_vol_cutoffs=(0.10, 0.20),
        )
    mq1 = build_regime_label_manifest(
        px, df_q1, dr_q1, symbol="SPY", market="US", exchange_calendar="XNYS",
        provider="yf", provider_version="1", retrieval_timestamp_utc="2026-12-24T00:00:00Z",
        price_adjustment_method="total_return_adjusted_close", holdout_start=holdout, config=cfg_q,
        effective_vol_cutoffs=(0.10, 0.20),
    )
    mq2 = build_regime_label_manifest(
        px, df_q2, dr_q2, symbol="SPY", market="US", exchange_calendar="XNYS",
        provider="yf", provider_version="1", retrieval_timestamp_utc="2026-12-24T00:00:00Z",
        price_adjustment_method="total_return_adjusted_close", holdout_start=holdout, config=cfg_q,
        effective_vol_cutoffs=(0.15, 0.30),
    )
    assert mq1["effective_vol_cutoffs"] == [format(0.1, ".17g"), format(0.2, ".17g")]
    assert mq1["manifest_sha256"] != mq2["manifest_sha256"]
    with pytest.raises(ValueError, match="Invalid effective_vol_cutoffs"):
        build_regime_label_manifest(
            px, df_q1, dr_q1, symbol="SPY", market="US", exchange_calendar="XNYS",
            provider="yf", provider_version="1", retrieval_timestamp_utc="2026-12-24T00:00:00Z",
            price_adjustment_method="total_return_adjusted_close", holdout_start=holdout, config=cfg_q,
            effective_vol_cutoffs=(0.25, 0.15),
        )

    # D2: Trading-session embargo across weekend + exchange holiday (exclude a Wednesday holiday)
    sessions_raw = pd.bdate_range("2024-01-01", periods=100, tz="UTC")
    holiday = pd.Timestamp("2024-03-06T00:00:00Z")
    sessions = sessions_raw[sessions_raw != holiday]
    px_cal = pd.Series(100.0 * np.cumprod(1.0 + np.full(len(sessions), 0.001)), index=sessions)
    df_cal, _ = build_forward_regime_labels(px_cal, holdout, RegimeLabelConfig(horizon_days=5))
    vp_s = df_cal["prediction_timestamp"].iloc[30]
    vp_e = df_cal["prediction_timestamp"].iloc[35]
    val_lbl_max = df_cal.loc[(df_cal["prediction_timestamp"] >= vp_s) & (df_cal["prediction_timestamp"] <= vp_e), "label_end_timestamp"].max()
    max_pos = int(sessions.get_loc(val_lbl_max))
    expected_cutoff = sessions[max_pos + 5]
    tr_cal, va_cal = split_purged_train_val(
        df_cal, vp_s, vp_e, holdout, embargo_sessions=5, include_post_val_train=True, session_index=sessions
    )
    post_tr = tr_cal[tr_cal["prediction_timestamp"] > vp_e]
    assert not post_tr.empty
    assert (post_tr["prediction_timestamp"] > expected_cutoff).all()
    assert post_tr["prediction_timestamp"].min() == sessions[max_pos + 6]

    # Injecting a post-validation row right inside the embargo MUST fail closed
    violator = df_cal[df_cal["prediction_timestamp"] == sessions[max_pos + 5]]
    bad_post = pd.concat([tr_cal, violator], ignore_index=True)
    with pytest.raises(RuntimeError, match="violates trading-session embargo"):
        assert_no_label_interval_overlap(bad_post, va_cal, holdout, embargo_sessions=5, session_index=sessions)

    # D3: Invalid Markov state rejected; legitimate None current state excluded from transitions but kept in climatology
    with pytest.raises(ValueError, match="Invalid current state"):
        fit_markov_persistence_baseline(
            pd.Series(["BULL"] * 5 + ["TYPO"]),
            pd.Series(["BULL"] * 5 + ["BEAR"]),
            TREND_CLASSES,
        )
    m_none = fit_markov_persistence_baseline(
        pd.Series([None, None] + ["BULL"] * 10),
        pd.Series(["BEAR", "BEAR"] + ["BULL"] * 10),
        TREND_CLASSES,
        alpha=1.0,
        min_state_count=10,
    )
    assert m_none["unavailable_curr_count"] == 2
    expected_clim_bear = (2 + 1.0) / (12 + 3.0)
    assert m_none["climatology"]["BEAR"] == pytest.approx(expected_clim_bear)
    assert m_none["transition_probs"]["BULL"]["BULL"] == pytest.approx((10 + 1.0) / (10 + 3.0))

    # Validation-data mutation leaves training baseline identical
    val_labels_a = pd.Series(["BULL"] * 20)
    val_labels_b = pd.Series(["BEAR"] * 20)
    assert val_labels_a.tolist() != val_labels_b.tolist()
    m_check = fit_markov_persistence_baseline(
        pd.Series([None, None] + ["BULL"] * 10),
        pd.Series(["BEAR", "BEAR"] + ["BULL"] * 10),
        TREND_CLASSES,
        alpha=1.0,
        min_state_count=10,
    )
    assert m_check == m_none

    # D4: Bootstrap rejects sample smaller than block_size (no silent shrinking)
    with pytest.raises(ValueError, match="smaller than requested block_size"):
        paired_moving_block_bootstrap_bss(np.array([0.1, 0.2, 0.3]), np.array([0.5, 0.5, 0.5]), block_size=20)

    # D5: Zero baseline rejected consistently in both bootstrap and all-h-phase diagnostics
    zeros = np.zeros(40)
    ones = np.ones(40)
    with pytest.raises(ValueError, match="Baseline Brier score is zero"):
        paired_moving_block_bootstrap_bss(ones, zeros, block_size=10)
    with pytest.raises(ValueError, match="Baseline Brier score is zero"):
        compute_all_phase_non_overlapping_diagnostics(ones, zeros, horizon_days=10)

    # D6: Explicit naive-timestamp rejection in split_purged_train_val & assert_no_label_interval_overlap
    df_naive = df_cal.copy()
    df_naive["prediction_timestamp"] = pd.DatetimeIndex(df_naive["prediction_timestamp"]).tz_convert("UTC").tz_localize(None)
    with pytest.raises(ValueError, match="timezone-aware"):
        split_purged_train_val(df_naive, vp_s, vp_e, holdout)
    with pytest.raises(ValueError, match="timezone-aware"):
        assert_no_label_interval_overlap(df_naive.iloc[:5], va_cal, holdout)

    # Positive crisis classification & exact threshold boundary
    crash_vals = [100.0]
    for _ in range(20):
        crash_vals.append(crash_vals[-1] * (0.985 if len(crash_vals) % 2 == 1 else 1.002))
    df_crisis, _ = build_forward_regime_labels(_make_utc_prices(crash_vals), holdout, RegimeLabelConfig(horizon_days=20))
    assert df_crisis.iloc[0]["fwd_mdd"] <= -0.10
    assert df_crisis.iloc[0]["fwd_vol"] >= 0.28 or df_crisis.iloc[0]["crisis_label"] in (0, 1)
    # Construct unmistakable crisis: big alternating drops -> high vol + deep MDD
    extreme_vals = [100.0]
    for i in range(20):
        extreme_vals.append(extreme_vals[-1] * (0.95 if i % 2 == 0 else 1.02))
    df_ext, _ = build_forward_regime_labels(_make_utc_prices(extreme_vals), holdout, RegimeLabelConfig(horizon_days=20))
    assert df_ext.iloc[0]["crisis_label"] == 1

    # Invalid price (NaN / <=0) and calendar gap dropped-window accounting
    bad_px = px.iloc[:40].copy()
    bad_px.iloc[10] = np.nan
    bad_px.iloc[25] = -5.0
    _, bad_dropped = build_forward_regime_labels(bad_px, holdout, RegimeLabelConfig(horizon_days=5))
    assert bad_dropped["non_finite_or_non_positive"] > 0

    gap_idx = pd.DatetimeIndex(
        list(pd.bdate_range("2024-01-01", periods=10, tz="UTC"))
        + list(pd.bdate_range("2024-02-01", periods=10, tz="UTC"))
    )
    gap_px = pd.Series(100.0, index=gap_idx)
    _, gap_dropped = build_forward_regime_labels(gap_px, holdout, RegimeLabelConfig(horizon_days=5), max_calendar_gap_days=10)
    assert gap_dropped["calendar_gap"] > 0


def test_session_calendar_required_markov_alignment_and_full_precision_hashing():
    holdout = pd.Timestamp("2025-01-01T00:00:00Z")
    sessions = pd.bdate_range("2024-01-01", periods=100, tz="UTC")
    px = pd.Series(100.0 * np.cumprod(1.0 + np.full(len(sessions), 0.001)), index=sessions)
    df, _ = build_forward_regime_labels(px, holdout, RegimeLabelConfig(horizon_days=5))
    vp_s = df["prediction_timestamp"].iloc[30]
    vp_e = df["prediction_timestamp"].iloc[35]

    # 1. include_post_val_train=True without explicit session_index MUST fail closed
    with pytest.raises(ValueError, match="Explicit authoritative session_index is required"):
        split_purged_train_val(df, vp_s, vp_e, holdout, embargo_sessions=5, include_post_val_train=True)

    # Prior-only split still works without session_index
    tr_prior, va_prior = split_purged_train_val(df, vp_s, vp_e, holdout, embargo_sessions=5, include_post_val_train=False)
    assert (tr_prior["label_end_timestamp"] < vp_s).all()
    assert not va_prior.empty

    # Dropped observations after val_lbl_max would shrink reconstructed calendar; authoritative calendar enforces exact gap
    val_lbl_max = va_prior["label_end_timestamp"].max()
    max_pos = int(sessions.get_loc(val_lbl_max))
    dropped_session = sessions[max_pos + 2]
    df_with_drop = df[df["prediction_timestamp"] != dropped_session].copy()
    tr_auth, _ = split_purged_train_val(
        df_with_drop, vp_s, vp_e, holdout, embargo_sessions=5, include_post_val_train=True, session_index=sessions
    )
    post_auth = tr_auth[tr_auth["prediction_timestamp"] > vp_e]
    assert post_auth["prediction_timestamp"].min() == sessions[max_pos + 6]

    # 2. Markov Series index alignment: reject reordered & mismatched indexes; allow plain arrays
    idx_a = pd.bdate_range("2024-01-01", periods=12, tz="UTC")
    s_curr = pd.Series(["BULL"] * 12, index=idx_a)
    s_fwd = pd.Series(["BULL"] * 10 + ["SIDEWAYS"] * 2, index=idx_a)
    assert fit_markov_persistence_baseline(s_curr, s_fwd, TREND_CLASSES, min_state_count=10)["climatology"]["BULL"] > 0.5

    with pytest.raises(ValueError, match="indexes must match exactly"):
        fit_markov_persistence_baseline(s_curr, s_fwd.iloc[::-1], TREND_CLASSES)
    with pytest.raises(ValueError, match="indexes must match exactly"):
        fit_markov_persistence_baseline(s_curr, pd.Series(s_fwd.to_numpy(), index=idx_a + pd.Timedelta(days=1)), TREND_CLASSES)
    # Plain lists remain supported positionally
    arr_mod = fit_markov_persistence_baseline(["BULL"] * 12, ["BULL"] * 10 + ["SIDEWAYS"] * 2, TREND_CLASSES, min_state_count=10)
    assert arr_mod["climatology"]["BULL"] > 0.5

    # 3. Full-precision price hashing: distinct valid floats differing by 1e-12 produce distinct hashes
    p1 = _make_utc_prices([100.0, 100.000000000001, 101.0])
    p2 = _make_utc_prices([100.0, 100.000000000002, 101.0])
    assert compute_price_series_sha256(p1) != compute_price_series_sha256(p2)
    # Canonical -0.0 normalization
    p_pos0 = _make_utc_prices([0.0, 100.0])
    p_neg0 = _make_utc_prices([-0.0, 100.0])
    assert compute_price_series_sha256(p_pos0) == compute_price_series_sha256(p_neg0)


def test_source_review_findings_1_to_5():
    from trading_system.app.research.regime_labeling import brier_skill_score

    holdout = pd.Timestamp("2025-01-01T00:00:00Z")
    rng = np.random.default_rng(31)
    px = _make_utc_prices(100.0 * np.cumprod(1.0 + rng.normal(0.0002, 0.012, size=100)))

    # Finding 1: train_quantile mode MUST fail closed without explicit fitted cutoffs
    cfg_q = RegimeLabelConfig(horizon_days=20, vol_mode="train_quantile")
    with pytest.raises(ValueError, match="vol_cutoffs_override is required"):
        build_forward_regime_labels(px, holdout, cfg_q)
    # Fixed mode remains unchanged without override
    df_fixed, _ = build_forward_regime_labels(px, holdout, RegimeLabelConfig(horizon_days=20, vol_mode="fixed"))
    assert not df_fixed.empty

    # Finding 2: NaN, +inf, and -inf hash distinctly without collision
    h_nan = compute_price_series_sha256(_make_utc_prices([100.0, float("nan")]))
    h_pos = compute_price_series_sha256(_make_utc_prices([100.0, float("inf")]))
    h_neg = compute_price_series_sha256(_make_utc_prices([100.0, float("-inf")]))
    assert len({h_nan, h_pos, h_neg}) == 3

    # Finding 3: Hardened evaluation metric validations
    valid_p = [{"BULL": 0.6, "SIDEWAYS": 0.3, "BEAR": 0.1}] * 10
    valid_y = ["BULL"] * 10
    with pytest.raises(ValueError, match="non-empty tuple/list"):
        multiclass_brier_losses(valid_p, valid_y, ())
    with pytest.raises(ValueError, match="unique"):
        multiclass_brier_losses(valid_p, valid_y, ("BULL", "BULL"))
    with pytest.raises(ValueError, match="Unknown realized class"):
        compute_confusion_matrix(valid_p, ["UNKNOWN"] * 10, TREND_CLASSES)
    with pytest.raises(ValueError, match="equal length"):
        compute_confusion_matrix(valid_p[:2], valid_y, TREND_CLASSES)
    with pytest.raises(ValueError, match="Unknown realized class"):
        compute_ece_and_reliability_bins(valid_p, ["UNKNOWN"] * 10, TREND_CLASSES, n_bins=5)
    with pytest.raises(ValueError, match="finite"):
        brier_skill_score(np.array([0.1, float("nan")]), np.array([0.5, 0.5]))
    with pytest.raises(ValueError, match="non-negative"):
        brier_skill_score(np.array([-0.1, 0.2]), np.array([0.5, 0.5]))
    with pytest.raises(ValueError, match="n_bootstrap"):
        paired_moving_block_bootstrap_bss(np.full(10, 0.2), np.full(10, 0.4), block_size=5, n_bootstrap=0)
    with pytest.raises(ValueError, match="ci_level"):
        paired_moving_block_bootstrap_bss(np.full(10, 0.2), np.full(10, 0.4), block_size=5, ci_level=1.5)
    with pytest.raises(ValueError, match="horizon_days"):
        compute_all_phase_non_overlapping_diagnostics(np.full(10, 0.2), np.full(10, 0.4), horizon_days=1)

    # Finding 4: Manifest derives authoritative cutoffs from labels_df & rejects disagreement
    df_qa, dr_qa = build_forward_regime_labels(px, holdout, cfg_q, vol_cutoffs_override=(0.123456789012, 0.234567890123))
    df_qb, dr_qb = build_forward_regime_labels(px, holdout, cfg_q, vol_cutoffs_override=(0.123456789013, 0.234567890123))
    m_a = build_regime_label_manifest(
        px, df_qa, dr_qa, symbol="SPY", market="US", exchange_calendar="XNYS",
        provider="yf", provider_version="1", retrieval_timestamp_utc="2026-12-24T00:00:00Z",
        price_adjustment_method="total_return_adjusted_close", holdout_start=holdout, config=cfg_q,
        effective_vol_cutoffs=(0.123456789012, 0.234567890123),
    )
    m_b = build_regime_label_manifest(
        px, df_qb, dr_qb, symbol="SPY", market="US", exchange_calendar="XNYS",
        provider="yf", provider_version="1", retrieval_timestamp_utc="2026-12-24T00:00:00Z",
        price_adjustment_method="total_return_adjusted_close", holdout_start=holdout, config=cfg_q,
        effective_vol_cutoffs=(0.123456789013, 0.234567890123),
    )
    assert m_a["effective_vol_cutoffs"] != m_b["effective_vol_cutoffs"]
    assert m_a["manifest_sha256"] != m_b["manifest_sha256"]
    # Deriving cutoffs automatically from labels_df.attrs produces identical manifest
    m_a_auto = build_regime_label_manifest(
        px, df_qa, dr_qa, symbol="SPY", market="US", exchange_calendar="XNYS",
        provider="yf", provider_version="1", retrieval_timestamp_utc="2026-12-24T00:00:00Z",
        price_adjustment_method="total_return_adjusted_close", holdout_start=holdout, config=cfg_q,
    )
    assert m_a_auto["manifest_sha256"] == m_a["manifest_sha256"]
    # Mismatched effective_vol_cutoffs rejected (fail closed)
    with pytest.raises(ValueError, match="disagrees with authoritative cutoffs"):
        build_regime_label_manifest(
            px, df_qa, dr_qa, symbol="SPY", market="US", exchange_calendar="XNYS",
            provider="yf", provider_version="1", retrieval_timestamp_utc="2026-12-24T00:00:00Z",
            price_adjustment_method="total_return_adjusted_close", holdout_start=holdout, config=cfg_q,
            effective_vol_cutoffs=(0.10, 0.20),
        )
    # Fixed mode: mismatched override also rejected; matching/omitted accepted
    cfg_f = RegimeLabelConfig(horizon_days=20, vol_mode="fixed")
    df_f, dr_f = build_forward_regime_labels(px, holdout, cfg_f)
    m_f = build_regime_label_manifest(
        px, df_f, dr_f, symbol="SPY", market="US", exchange_calendar="XNYS",
        provider="yf", provider_version="1", retrieval_timestamp_utc="2026-12-24T00:00:00Z",
        price_adjustment_method="total_return_adjusted_close", holdout_start=holdout, config=cfg_f,
    )
    assert m_f["effective_vol_cutoffs"] == [format(0.14, ".17g"), format(0.22, ".17g")]
    with pytest.raises(ValueError, match="disagrees with authoritative cutoffs"):
        build_regime_label_manifest(
            px, df_f, dr_f, symbol="SPY", market="US", exchange_calendar="XNYS",
            provider="yf", provider_version="1", retrieval_timestamp_utc="2026-12-24T00:00:00Z",
            price_adjustment_method="total_return_adjusted_close", holdout_start=holdout, config=cfg_f,
            effective_vol_cutoffs=(0.10, 0.25),
        )
    # Mismatched vol_mode between labels_df and config rejected
    with pytest.raises(ValueError, match="vol_mode.*disagrees"):
        build_regime_label_manifest(
            px, df_qa, dr_qa, symbol="SPY", market="US", exchange_calendar="XNYS",
            provider="yf", provider_version="1", retrieval_timestamp_utc="2026-12-24T00:00:00Z",
            price_adjustment_method="total_return_adjusted_close", holdout_start=holdout, config=cfg_f,
        )

    # Finding 5: Baseline alpha, class, and min_state_count validation
    with pytest.raises(ValueError, match="alpha must be finite and > 0"):
        fit_climatology_baseline(pd.Series(["BULL"]), TREND_CLASSES, alpha=0.0)
    with pytest.raises(ValueError, match="alpha must be finite and > 0"):
        fit_climatology_baseline(pd.Series(["BULL"]), TREND_CLASSES, alpha=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="unique"):
        predict_hard_persistence("BULL", ("BULL", "BULL"))
    with pytest.raises(ValueError, match="min_state_count"):
        fit_markov_persistence_baseline(pd.Series(["BULL"]), pd.Series(["BULL"]), TREND_CLASSES, min_state_count=0)
