"""
Standalone Forward Regime Labeling & Evaluation Infrastructure (v3 Specification).

Strictly isolated from `market_intelligence.py`, production bots, CRO, allocators,
and the locked two-year holdout. Zero predictive-value claims are implied by passing
unit tests; this module provides leak-free label construction, provenance manifests,
prefix-only replay, leak-free baselines, exact purge/embargo checks, and paired
moving-block bootstrap evaluation utilities.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd


MANIFEST_SCHEMA_VERSION = "regime_label_manifest_v1"
SUPPORTED_HORIZONS: Tuple[int, ...] = (5, 10, 20)
TREND_CLASSES: Tuple[str, ...] = ("BULL", "SIDEWAYS", "BEAR")
VOL_CLASSES: Tuple[str, ...] = ("LOW_VOL", "NORMAL_VOL", "HIGH_VOL")
CRISIS_CLASSES: Tuple[int, ...] = (0, 1)


def _normalize_utc_timestamp(ts: Any, label: str = "timestamp") -> pd.Timestamp:
    if ts is None:
        raise ValueError(f"FAIL_CLOSED: Missing {label}.")
    t = pd.Timestamp(ts)
    if pd.isna(t):
        raise ValueError(f"FAIL_CLOSED: Invalid {label}={ts!r}.")
    if t.tzinfo is None:
        raise ValueError(f"FAIL_CLOSED: {label} must be timezone-aware (got naive {t!r}).")
    return t.tz_convert("UTC")


def _validate_price_series(prices: pd.Series, label: str = "prices") -> pd.Series:
    if not isinstance(prices, pd.Series) or len(prices) == 0:
        raise ValueError(f"FAIL_CLOSED: {label} must be a non-empty pandas Series.")
    if not isinstance(prices.index, pd.DatetimeIndex):
        raise ValueError(f"FAIL_CLOSED: {label} must have a DatetimeIndex.")
    if prices.index.tz is None:
        raise ValueError(f"FAIL_CLOSED: {label} index must be timezone-aware (got naive DatetimeIndex).")
    idx_utc = prices.index.tz_convert("UTC")
    if idx_utc.has_duplicates:
        raise ValueError(f"FAIL_CLOSED: {label} index contains duplicate timestamps.")
    if not idx_utc.is_monotonic_increasing:
        raise ValueError(f"FAIL_CLOSED: {label} index must be strictly chronologically ordered.")
    return pd.Series(prices.to_numpy(dtype=float), index=idx_utc, name="adj_close")


def _canonical_json_sha256(obj: Dict[str, Any]) -> str:
    raw = json.dumps(obj, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def compute_price_series_sha256(prices: pd.Series) -> str:
    """
    Deterministic full-precision SHA-256 over canonical UTC timestamps and exact
    IEEE-754 float prices (normalizing -0.0 to 0.0, preserving full precision without
    arbitrary decimal rounding, and encoding NaN / +inf / -inf distinctly).
    """
    px = _validate_price_series(prices, "prices")
    rows = []
    for ts, v in zip(px.index, px.to_numpy()):
        fv = float(v)
        if math.isnan(fv):
            rows.append([ts.isoformat(), "NAN"])
        elif math.isinf(fv):
            rows.append([ts.isoformat(), "POS_INF" if fv > 0 else "NEG_INF"])
        else:
            norm = 0.0 if fv == 0.0 else fv
            rows.append([ts.isoformat(), format(norm, ".17g")])
    return _canonical_json_sha256({"series": rows})


@dataclass(frozen=True)
class RegimeLabelConfig:
    horizon_days: int = 20
    ret_threshold_20d: float = 0.03
    vol_mode: str = "fixed"  # "fixed" | "train_quantile"
    vol_low: float = 0.14
    vol_high: float = 0.22
    crisis_mdd: float = -0.10
    crisis_vol: float = 0.28
    alpha: float = 1.0
    min_state_count: int = 10
    min_crisis_positives_fold: int = 10
    min_crisis_positives_pooled: int = 20
    embargo_days: int = 5

    def validate(self) -> None:
        if int(self.horizon_days) < 2 or int(self.horizon_days) not in SUPPORTED_HORIZONS:
            raise ValueError(
                f"FAIL_CLOSED: horizon_days={self.horizon_days!r} must be in {SUPPORTED_HORIZONS}."
            )
        if not math.isfinite(self.ret_threshold_20d) or self.ret_threshold_20d <= 0.0:
            raise ValueError("FAIL_CLOSED: ret_threshold_20d must be finite and > 0.")
        if self.vol_mode not in ("fixed", "train_quantile"):
            raise ValueError(f"FAIL_CLOSED: Unsupported vol_mode={self.vol_mode!r}.")
        if not (math.isfinite(self.vol_low) and math.isfinite(self.vol_high)) or not (0.0 < self.vol_low < self.vol_high):
            raise ValueError("FAIL_CLOSED: Must satisfy 0 < vol_low < vol_high.")
        if not math.isfinite(self.crisis_mdd) or self.crisis_mdd >= 0.0:
            raise ValueError("FAIL_CLOSED: crisis_mdd must be finite and < 0.")
        if not math.isfinite(self.crisis_vol) or self.crisis_vol <= 0.0:
            raise ValueError("FAIL_CLOSED: crisis_vol must be finite and > 0.")
        if not math.isfinite(self.alpha) or self.alpha <= 0.0:
            raise ValueError("FAIL_CLOSED: alpha must be finite and > 0.")
        if int(self.min_state_count) < 1 or int(self.embargo_days) < 0:
            raise ValueError("FAIL_CLOSED: min_state_count >= 1 and embargo_days >= 0 required.")

    @property
    def trend_threshold(self) -> float:
        return float(self.ret_threshold_20d) * math.sqrt(float(self.horizon_days) / 20.0)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "horizon_days": int(self.horizon_days),
            "ret_threshold_20d": float(self.ret_threshold_20d),
            "trend_threshold_scaled": round(self.trend_threshold, 10),
            "vol_mode": self.vol_mode,
            "vol_low": float(self.vol_low),
            "vol_high": float(self.vol_high),
            "crisis_mdd": float(self.crisis_mdd),
            "crisis_vol": float(self.crisis_vol),
            "alpha": float(self.alpha),
            "min_state_count": int(self.min_state_count),
            "min_crisis_positives_fold": int(self.min_crisis_positives_fold),
            "min_crisis_positives_pooled": int(self.min_crisis_positives_pooled),
            "embargo_days": int(self.embargo_days),
        }


def _classify_trend(fwd_ret: float, theta: float, eps: float = 1e-12) -> str:
    if fwd_ret > theta + eps:
        return "BULL"
    if fwd_ret < -theta - eps:
        return "BEAR"
    return "SIDEWAYS"


def _classify_vol(fwd_vol: float, vol_low: float, vol_high: float, eps: float = 1e-12) -> str:
    if fwd_vol < vol_low - eps:
        return "LOW_VOL"
    if fwd_vol > vol_high + eps:
        return "HIGH_VOL"
    return "NORMAL_VOL"


def fit_train_vol_quantiles(train_fwd_vol: pd.Series) -> Tuple[float, float]:
    """Fits (q33, q67) volatility cutoffs strictly on training-fold forward volatilities."""
    vals = pd.Series(train_fwd_vol, dtype=float).replace([np.inf, -np.inf], np.nan).dropna()
    if len(vals) < 10:
        raise ValueError("FAIL_CLOSED: Need at least 10 finite training volatility observations for quantiles.")
    q33 = float(np.percentile(vals.to_numpy(), 33.3333))
    q67 = float(np.percentile(vals.to_numpy(), 66.6667))
    if not (0.0 < q33 < q67):
        raise ValueError(f"FAIL_CLOSED: Degenerate training vol quantiles (q33={q33}, q67={q67}).")
    return q33, q67


def build_forward_regime_labels(
    prices: pd.Series,
    holdout_start: pd.Timestamp,
    config: Optional[RegimeLabelConfig] = None,
    vol_cutoffs_override: Optional[Tuple[float, float]] = None,
    max_calendar_gap_days: int = 10,
) -> Tuple[pd.DataFrame, Dict[str, int]]:
    """
    Constructs strictly pre-holdout, factored forward regime labels (Trend, Volatility, Crisis)
    and trailing contemporaneous states (for leak-free persistence baselines).

    Returns (labels_df, dropped_window_counts).
    """
    cfg = config or RegimeLabelConfig()
    cfg.validate()
    h = int(cfg.horizon_days)
    h_utc = _normalize_utc_timestamp(holdout_start, "holdout_start")
    px = _validate_price_series(prices, "prices")
    if len(px) <= h:
        raise ValueError(f"FAIL_CLOSED: Insufficient price observations ({len(px)} <= horizon_days={h}).")

    if cfg.vol_mode == "train_quantile" and vol_cutoffs_override is None:
        raise ValueError(
            "FAIL_CLOSED: vol_cutoffs_override is required when config.vol_mode == 'train_quantile' "
            "(never silently fall back to fixed thresholds)."
        )
    if vol_cutoffs_override is not None:
        if len(vol_cutoffs_override) != 2:
            raise ValueError(f"FAIL_CLOSED: vol_cutoffs_override must be a 2-tuple, got {vol_cutoffs_override!r}.")
        v_low, v_high = float(vol_cutoffs_override[0]), float(vol_cutoffs_override[1])
        if not (math.isfinite(v_low) and math.isfinite(v_high) and 0.0 < v_low < v_high):
            raise ValueError(f"FAIL_CLOSED: Invalid vol_cutoffs_override={vol_cutoffs_override!r}.")
    else:
        v_low, v_high = cfg.vol_low, cfg.vol_high

    theta = cfg.trend_threshold
    dropped: Dict[str, int] = {
        "holdout_excluded": 0,
        "non_finite_or_non_positive": 0,
        "calendar_gap": 0,
    }
    rows: List[Dict[str, Any]] = []
    arr = px.to_numpy(dtype=float)
    idx = px.index

    for i in range(len(px) - h):
        pred_ts = idx[i]
        lbl_start = idx[i + 1]
        lbl_end = idx[i + h]
        if lbl_end >= h_utc:
            dropped["holdout_excluded"] += 1
            continue

        window = arr[i : i + h + 1]
        if not np.all(np.isfinite(window)) or np.any(window <= 0.0):
            dropped["non_finite_or_non_positive"] += 1
            continue

        win_idx = idx[i : i + h + 1]
        max_gap = float((win_idx[1:] - win_idx[:-1]).total_seconds().max() / 86400.0)
        if max_gap > float(max_calendar_gap_days):
            dropped["calendar_gap"] += 1
            continue

        fwd_ret = float(window[-1] / window[0] - 1.0)
        log_rets = np.diff(np.log(window))
        fwd_vol = float(np.std(log_rets, ddof=1) * math.sqrt(252.0))
        running_peak = np.maximum.accumulate(window)
        fwd_mdd = float(np.min(window / running_peak - 1.0))

        # Strictly backward-looking trailing state s_t using [i-h .. i] only (zero future data).
        curr_trend: Optional[str] = None
        curr_vol: Optional[str] = None
        curr_crisis: Optional[int] = None
        if i >= h:
            tr_win = arr[i - h : i + 1]
            if np.all(np.isfinite(tr_win)) and np.all(tr_win > 0.0):
                tr_ret = float(tr_win[-1] / tr_win[0] - 1.0)
                tr_log = np.diff(np.log(tr_win))
                tr_vol = float(np.std(tr_log, ddof=1) * math.sqrt(252.0))
                tr_peak = np.maximum.accumulate(tr_win)
                tr_mdd = float(np.min(tr_win / tr_peak - 1.0))
                curr_trend = _classify_trend(tr_ret, theta)
                curr_vol = _classify_vol(tr_vol, v_low, v_high)
                curr_crisis = int(tr_mdd <= cfg.crisis_mdd and tr_vol >= cfg.crisis_vol)

        rows.append(
            {
                "prediction_timestamp": pred_ts,
                "label_start_timestamp": lbl_start,
                "label_end_timestamp": lbl_end,
                "fwd_ret": round(fwd_ret, 10),
                "fwd_vol": round(fwd_vol, 10),
                "fwd_mdd": round(fwd_mdd, 10),
                "trend_label": _classify_trend(fwd_ret, theta),
                "vol_label": _classify_vol(fwd_vol, v_low, v_high),
                "crisis_label": int(fwd_mdd <= cfg.crisis_mdd and fwd_vol >= cfg.crisis_vol),
                "curr_trend_state": curr_trend,
                "curr_vol_state": curr_vol,
                "curr_crisis_state": curr_crisis,
            }
        )

    df = pd.DataFrame(rows)
    df.attrs["effective_vol_cutoffs"] = (float(v_low), float(v_high))
    df.attrs["vol_mode"] = cfg.vol_mode
    return df, dropped


def build_regime_label_manifest(
    prices: pd.Series,
    labels_df: pd.DataFrame,
    dropped_counts: Dict[str, int],
    *,
    symbol: str,
    market: str,
    exchange_calendar: str,
    provider: str,
    provider_version: str,
    retrieval_timestamp_utc: Any,
    price_adjustment_method: str,
    holdout_start: Any,
    config: RegimeLabelConfig,
    effective_vol_cutoffs: Optional[Tuple[float, float]] = None,
) -> Dict[str, Any]:
    """Builds a deterministic v3 provenance manifest with SHA-256 revision detection."""
    config.validate()
    if market not in ("US", "INDIA"):
        raise ValueError(f"FAIL_CLOSED: market must be 'US' or 'INDIA', got {market!r}.")
    if price_adjustment_method not in ("total_return_adjusted_close", "index_price_return_close"):
        raise ValueError(
            f"FAIL_CLOSED: Unsupported price_adjustment_method={price_adjustment_method!r}."
        )
    auth_raw = labels_df.attrs.get("effective_vol_cutoffs") if hasattr(labels_df, "attrs") else None
    auth_mode = labels_df.attrs.get("vol_mode") if hasattr(labels_df, "attrs") else None
    if auth_mode is not None and str(auth_mode) != str(config.vol_mode):
        raise ValueError(
            f"FAIL_CLOSED: Manifest config.vol_mode={config.vol_mode!r} disagrees with "
            f"labels_df vol_mode={auth_mode!r}."
        )

    def _validate_cutoff_pair(pair: Any, label: str) -> Tuple[float, float]:
        if not isinstance(pair, (tuple, list)) or len(pair) != 2:
            raise ValueError(f"FAIL_CLOSED: {label} must be a 2-tuple, got {pair!r}.")
        lo, hi = float(pair[0]), float(pair[1])
        if not (math.isfinite(lo) and math.isfinite(hi) and 0.0 < lo < hi):
            raise ValueError(f"FAIL_CLOSED: Invalid {label}={pair!r} (require 0 < low < high).")
        return lo, hi

    if auth_raw is not None:
        auth_low, auth_high = _validate_cutoff_pair(auth_raw, "labels_df effective_vol_cutoffs")
        if effective_vol_cutoffs is not None:
            eff_low, eff_high = _validate_cutoff_pair(effective_vol_cutoffs, "effective_vol_cutoffs")
            if eff_low != auth_low or eff_high != auth_high:
                raise ValueError(
                    "FAIL_CLOSED: Supplied effective_vol_cutoffs "
                    f"({eff_low!r}, {eff_high!r}) disagrees with authoritative cutoffs used to "
                    f"generate labels_df ({auth_low!r}, {auth_high!r})."
                )
        final_low, final_high = auth_low, auth_high
    else:
        if config.vol_mode == "train_quantile":
            if effective_vol_cutoffs is None:
                raise ValueError(
                    "FAIL_CLOSED: effective_vol_cutoffs must be provided when config.vol_mode == 'train_quantile' "
                    "and labels_df lacks authoritative cutoffs metadata."
                )
        if effective_vol_cutoffs is not None:
            final_low, final_high = _validate_cutoff_pair(effective_vol_cutoffs, "effective_vol_cutoffs")
        else:
            final_low, final_high = float(config.vol_low), float(config.vol_high)

    cutoffs_payload: List[str] = [format(final_low, ".17g"), format(final_high, ".17g")]

    px = _validate_price_series(prices, "prices")
    ret_ts = _normalize_utc_timestamp(retrieval_timestamp_utc, "retrieval_timestamp_utc")
    h_utc = _normalize_utc_timestamp(holdout_start, "holdout_start")
    max_lbl_end = (
        _normalize_utc_timestamp(labels_df["label_end_timestamp"].max(), "max_label_end").isoformat()
        if not labels_df.empty
        else None
    )
    if max_lbl_end is not None and pd.Timestamp(max_lbl_end) >= h_utc:
        raise RuntimeError("FAIL_CLOSED: Manifest max_label_end touches locked holdout.")

    manifest: Dict[str, Any] = {
        "schema_version": MANIFEST_SCHEMA_VERSION,
        "symbol": str(symbol).strip(),
        "market": market,
        "exchange_calendar": str(exchange_calendar).strip(),
        "provider": str(provider).strip(),
        "provider_version": str(provider_version).strip(),
        "retrieval_timestamp_utc": ret_ts.isoformat(),
        "price_adjustment_method": price_adjustment_method,
        "timezone": "UTC",
        "date_range_start_utc": px.index.min().isoformat(),
        "date_range_end_utc": px.index.max().isoformat(),
        "holdout_start_utc": h_utc.isoformat(),
        "max_label_end_utc": max_lbl_end,
        "row_count_raw": int(len(px)),
        "row_count_valid": int(len(labels_df)),
        "dropped_window_counts": {str(k): int(v) for k, v in sorted(dropped_counts.items())},
        "label_config": config.to_dict(),
        "effective_vol_cutoffs": cutoffs_payload,
        "price_series_sha256": compute_price_series_sha256(px),
    }
    manifest["manifest_sha256"] = _canonical_json_sha256(manifest)
    return manifest


def _validate_simplex(probs: Any, classes: Tuple[Any, ...], label: str) -> Dict[Any, float]:
    if not isinstance(probs, dict):
        raise ValueError(f"FAIL_CLOSED: {label} must be a dict.")
    if set(probs.keys()) != set(classes):
        raise ValueError(f"FAIL_CLOSED: {label} keys {sorted(map(str, probs.keys()))} != {sorted(map(str, classes))}.")
    out: Dict[Any, float] = {}
    total = 0.0
    for c in classes:
        val = probs[c]
        if val is None or isinstance(val, bool) or not math.isfinite(float(val)) or not (0.0 <= float(val) <= 1.0):
            raise ValueError(f"FAIL_CLOSED: Invalid {label}[{c!r}]={val!r}.")
        out[c] = float(val)
        total += out[c]
    if abs(total - 1.0) > 1e-4:
        raise ValueError(f"FAIL_CLOSED: {label} must sum to 1.0 (got {total:.6f}).")
    return out


def validate_three_head_prediction(pred: Dict[str, Any]) -> Dict[str, Any]:
    """Validates independent trend (3-simplex), volatility (3-simplex), and crisis (binary) outputs."""
    if not isinstance(pred, dict):
        raise ValueError("FAIL_CLOSED: Prediction output must be a dict.")
    required = {"trend_probs", "vol_probs", "crisis_prob"}
    if not required.issubset(pred.keys()):
        raise ValueError(f"FAIL_CLOSED: Prediction output missing keys {sorted(required - set(pred.keys()))}.")
    trend = _validate_simplex(pred["trend_probs"], TREND_CLASSES, "trend_probs")
    vol = _validate_simplex(pred["vol_probs"], VOL_CLASSES, "vol_probs")
    cp = pred["crisis_prob"]
    if cp is None or isinstance(cp, bool) or not math.isfinite(float(cp)) or not (0.0 <= float(cp) <= 1.0):
        raise ValueError(f"FAIL_CLOSED: Invalid crisis_prob={cp!r}.")
    return {"trend_probs": trend, "vol_probs": vol, "crisis_prob": float(cp)}


def replay_predictions(
    prices: pd.Series,
    prediction_timestamps: pd.DatetimeIndex,
    predict_fn: Callable[[pd.Series], Dict[str, Any]],
    holdout_start: pd.Timestamp,
    min_history_bars: int = 60,
) -> List[Dict[str, Any]]:
    """
    Strict prefix-only historical replay. Passes ONLY a defensive copy of `prices.loc[:t]`
    to `predict_fn` and rejects post-holdout timestamps or malformed 3-head distributions.
    """
    px = _validate_price_series(prices, "prices")
    h_utc = _normalize_utc_timestamp(holdout_start, "holdout_start")
    if not isinstance(prediction_timestamps, pd.DatetimeIndex) or len(prediction_timestamps) == 0:
        raise ValueError("FAIL_CLOSED: prediction_timestamps must be a non-empty DatetimeIndex.")
    if prediction_timestamps.tz is None:
        raise ValueError("FAIL_CLOSED: prediction_timestamps must be timezone-aware.")
    pred_utc = prediction_timestamps.tz_convert("UTC")
    if pred_utc.has_duplicates or not pred_utc.is_monotonic_increasing:
        raise ValueError("FAIL_CLOSED: prediction_timestamps must be unique and strictly increasing.")
    if pred_utc.max() >= h_utc:
        raise RuntimeError(
            f"FAIL_CLOSED: prediction_timestamps touched locked holdout ({pred_utc.max().isoformat()} >= {h_utc.isoformat()})."
        )

    out: List[Dict[str, Any]] = []
    for t in pred_utc:
        prefix = px.loc[:t].copy()
        if len(prefix) < int(min_history_bars):
            continue
        if prefix.index.max() > t:
            raise RuntimeError("FAIL_CLOSED: Future observation leaked into replay prefix.")
        raw_pred = predict_fn(prefix)
        validated = validate_three_head_prediction(raw_pred)
        out.append({"prediction_timestamp": t, **validated})
    return out


# ---------------------------------------------------------------------------
# Exact Purge, Embargo & Interval-Intersection Utilities
# ---------------------------------------------------------------------------

def _to_utc_datetime_index(values: Any, label: str) -> pd.DatetimeIndex:
    if values is None or len(values) == 0:
        raise ValueError(f"FAIL_CLOSED: {label} must be non-empty.")
    idx = pd.DatetimeIndex(values)
    if idx.tz is None:
        raise ValueError(f"FAIL_CLOSED: {label} must be timezone-aware (got naive DatetimeIndex).")
    return idx.tz_convert("UTC")


def _compute_session_embargo_cutoff(
    val_lbl_max: pd.Timestamp,
    embargo_sessions: int,
    session_index: Optional[pd.DatetimeIndex],
) -> pd.Timestamp:
    """
    Returns the exact UTC timestamp of the `embargo_sessions`-th trading session strictly
    after `val_lbl_max`. Post-validation training timestamps must be STRICTLY GREATER (`>`)
    than this cutoff.
    """
    emb = int(embargo_sessions)
    if emb < 0:
        raise ValueError(f"FAIL_CLOSED: embargo_sessions must be >= 0, got {emb}.")
    if session_index is None:
        raise ValueError("FAIL_CLOSED: Ordered session_index is required for trading-session embargo.")
    s_idx = _to_utc_datetime_index(session_index, "session_index")
    if s_idx.has_duplicates or not s_idx.is_monotonic_increasing:
        raise ValueError("FAIL_CLOSED: session_index must be unique and strictly chronologically ordered.")
    if emb == 0:
        return val_lbl_max
    pos = int(s_idx.searchsorted(val_lbl_max, side="right")) - 1
    if pos < 0 or s_idx[pos] != val_lbl_max:
        raise ValueError(
            f"FAIL_CLOSED: val_label_end_max={val_lbl_max.isoformat()} not found in session_index."
        )
    target_pos = pos + emb
    if target_pos >= len(s_idx):
        # Fewer than `emb` sessions remain in the index -> no post-val training rows permitted.
        return s_idx[-1]
    return s_idx[target_pos]


def assert_no_label_interval_overlap(
    train_df: pd.DataFrame,
    val_df: pd.DataFrame,
    holdout_start: pd.Timestamp,
    embargo_sessions: int = 0,
    session_index: Optional[pd.DatetimeIndex] = None,
) -> None:
    """
    Enforces exact v3 purge & trading-session embargo semantics without double-counting horizon h:
    - All train and val `label_end_timestamp` < `holdout_start`.
    - Prior training rows: `label_end_timestamp(t_tr) < val_pred_start`.
    - Subsequent training rows (if any): `prediction_timestamp(t_post) > session[idx(val_lbl_max) + embargo_sessions]`.
    - Zero interval overlap between any train and validation `[prediction_timestamp, label_end_timestamp]`.
    """
    h_utc = _normalize_utc_timestamp(holdout_start, "holdout_start")
    if train_df.empty or val_df.empty:
        raise ValueError("FAIL_CLOSED: train_df and val_df must be non-empty.")

    tr_start = _to_utc_datetime_index(train_df["prediction_timestamp"], "train_df.prediction_timestamp")
    tr_end = _to_utc_datetime_index(train_df["label_end_timestamp"], "train_df.label_end_timestamp")
    va_start = _to_utc_datetime_index(val_df["prediction_timestamp"], "val_df.prediction_timestamp")
    va_end = _to_utc_datetime_index(val_df["label_end_timestamp"], "val_df.label_end_timestamp")

    if tr_end.max() >= h_utc or va_end.max() >= h_utc:
        raise RuntimeError("FAIL_CLOSED: Train or validation labels touched locked holdout.")

    val_pred_min = va_start.min()
    val_lbl_max = va_end.max()
    has_post_val = bool((tr_start >= val_pred_min).any())
    embargo_cutoff: Optional[pd.Timestamp] = None
    if has_post_val:
        if session_index is None:
            raise ValueError(
                "FAIL_CLOSED: session_index is required when validating post-validation training embargo."
            )
        embargo_cutoff = _compute_session_embargo_cutoff(val_lbl_max, embargo_sessions, session_index)

    for ts, te in zip(tr_start, tr_end):
        if ts < val_pred_min:
            if te >= val_pred_min:
                raise RuntimeError(
                    f"FAIL_CLOSED: Prior train label interval [{ts.isoformat()}, {te.isoformat()}] "
                    f"overlaps validation start {val_pred_min.isoformat()}."
                )
        else:
            assert embargo_cutoff is not None
            if ts <= embargo_cutoff:
                raise RuntimeError(
                    f"FAIL_CLOSED: Post-validation train row {ts.isoformat()} violates trading-session embargo "
                    f"(must be > {embargo_cutoff.isoformat()})."
                )


def split_purged_train_val(
    labels_df: pd.DataFrame,
    val_pred_start: pd.Timestamp,
    val_pred_end: pd.Timestamp,
    holdout_start: pd.Timestamp,
    embargo_sessions: int = 5,
    include_post_val_train: bool = False,
    session_index: Optional[pd.DatetimeIndex] = None,
) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """Splits labels into strictly purged train and validation sets using trading-session embargo."""
    vp_start = _normalize_utc_timestamp(val_pred_start, "val_pred_start")
    vp_end = _normalize_utc_timestamp(val_pred_end, "val_pred_end")
    h_utc = _normalize_utc_timestamp(holdout_start, "holdout_start")
    if vp_start > vp_end:
        raise ValueError("FAIL_CLOSED: val_pred_start must be <= val_pred_end.")
    if labels_df.empty:
        raise ValueError("FAIL_CLOSED: labels_df must be non-empty.")

    p_ts = _to_utc_datetime_index(labels_df["prediction_timestamp"], "labels_df.prediction_timestamp")
    l_ts = _to_utc_datetime_index(labels_df["label_end_timestamp"], "labels_df.label_end_timestamp")
    if l_ts.max() >= h_utc:
        raise RuntimeError("FAIL_CLOSED: labels_df contains rows touching locked holdout.")

    val_mask = (p_ts >= vp_start) & (p_ts <= vp_end)
    val_df = labels_df.loc[val_mask].copy()
    if val_df.empty:
        raise ValueError("FAIL_CLOSED: Empty validation fold.")
    val_lbl_max = _to_utc_datetime_index(val_df["label_end_timestamp"], "val_df.label_end_timestamp").max()

    if include_post_val_train and session_index is None:
        raise ValueError(
            "FAIL_CLOSED: Explicit authoritative session_index is required when include_post_val_train=True."
        )

    prior_mask = (p_ts < vp_start) & (l_ts < vp_start)
    if include_post_val_train:
        cutoff = _compute_session_embargo_cutoff(val_lbl_max, embargo_sessions, session_index)
        post_mask = p_ts > cutoff
        train_df = labels_df.loc[prior_mask | post_mask].copy()
    else:
        train_df = labels_df.loc[prior_mask].copy()

    assert_no_label_interval_overlap(
        train_df,
        val_df,
        h_utc,
        embargo_sessions=embargo_sessions,
        session_index=session_index,
    )
    return train_df, val_df


# ---------------------------------------------------------------------------
# Leak-Free Baselines (Climatology, Hard Persistence, Smoothed Markov)
# ---------------------------------------------------------------------------

def _validate_classes(classes: Any, label: str = "classes") -> Tuple[Any, ...]:
    if not isinstance(classes, (tuple, list)) or len(classes) == 0:
        raise ValueError(f"FAIL_CLOSED: {label} must be a non-empty tuple/list.")
    if len(set(classes)) != len(classes):
        raise ValueError(f"FAIL_CLOSED: {label} must contain unique values.")
    return tuple(classes)


def _validate_alpha(alpha: Any) -> float:
    if isinstance(alpha, bool) or not math.isfinite(float(alpha)) or float(alpha) <= 0.0:
        raise ValueError(f"FAIL_CLOSED: alpha must be finite and > 0, got {alpha!r}.")
    return float(alpha)


def _validate_loss_arrays(model_losses: Any, baseline_losses: Any) -> Tuple[np.ndarray, np.ndarray]:
    m = np.asarray(model_losses, dtype=float)
    b = np.asarray(baseline_losses, dtype=float)
    if m.ndim != 1 or b.ndim != 1 or len(m) == 0 or len(m) != len(b):
        raise ValueError("FAIL_CLOSED: model_losses and baseline_losses must be non-empty 1D arrays of equal length.")
    if not np.all(np.isfinite(m)) or not np.all(np.isfinite(b)):
        raise ValueError("FAIL_CLOSED: model_losses and baseline_losses must contain only finite values.")
    if np.any(m < 0.0) or np.any(b < 0.0):
        raise ValueError("FAIL_CLOSED: model_losses and baseline_losses must be non-negative.")
    return m, b


def fit_climatology_baseline(
    train_labels: pd.Series,
    classes: Tuple[Any, ...],
    alpha: float = 1.0,
) -> Dict[Any, float]:
    cls = _validate_classes(classes)
    a = _validate_alpha(alpha)
    if len(train_labels) == 0:
        raise ValueError("FAIL_CLOSED: Empty train_labels for climatology baseline.")
    k = len(cls)
    counts = {c: 0 for c in cls}
    for y in train_labels:
        if y not in counts:
            raise ValueError(f"FAIL_CLOSED: Unknown label {y!r} in train_labels.")
        counts[y] += 1
    n = len(train_labels)
    return {c: (counts[c] + a) / (n + k * a) for c in cls}


def predict_hard_persistence(curr_state: Any, classes: Tuple[Any, ...]) -> Dict[Any, float]:
    cls = _validate_classes(classes)
    if curr_state not in cls:
        raise ValueError(f"FAIL_CLOSED: Unknown or missing trailing state {curr_state!r}.")
    return {c: (1.0 if c == curr_state else 0.0) for c in cls}


def fit_markov_persistence_baseline(
    train_curr_states: pd.Series,
    train_fwd_labels: pd.Series,
    classes: Tuple[Any, ...],
    alpha: float = 1.0,
    min_state_count: int = 10,
) -> Dict[str, Any]:
    """
    Fits Laplace-smoothed first-order Markov transition baseline strictly on training fold.
    - All valid `train_fwd_labels` (including rows whose `curr_state` is `None`/unavailable)
      contribute to the training-only climatology baseline.
    - Any non-null `curr_state` outside `classes` raises ValueError (fail closed).
    """
    cls = _validate_classes(classes)
    a = _validate_alpha(alpha)
    if isinstance(min_state_count, bool) or int(min_state_count) < 1:
        raise ValueError(f"FAIL_CLOSED: min_state_count must be >= 1, got {min_state_count!r}.")
    if len(train_curr_states) != len(train_fwd_labels) or len(train_fwd_labels) == 0:
        raise ValueError("FAIL_CLOSED: train_curr_states and train_fwd_labels must be non-empty and equal length.")
    if isinstance(train_curr_states, pd.Series) and isinstance(train_fwd_labels, pd.Series):
        if not train_curr_states.index.equals(train_fwd_labels.index):
            raise ValueError(
                "FAIL_CLOSED: train_curr_states and train_fwd_labels Series indexes must match exactly "
                "(no reordered or mismatched indexes)."
            )
    clim = fit_climatology_baseline(train_fwd_labels, cls, alpha=a)
    k = len(cls)
    trans_counts: Dict[Any, Dict[Any, int]] = {s: {c: 0 for c in cls} for s in cls}
    unavailable_curr_count = 0
    for s, y in zip(train_curr_states, train_fwd_labels):
        if s is None or (isinstance(s, float) and math.isnan(s)):
            unavailable_curr_count += 1
            continue
        if s not in trans_counts:
            raise ValueError(f"FAIL_CLOSED: Invalid current state {s!r} not in declared classes {cls!r}.")
        if y not in trans_counts[s]:
            raise ValueError(f"FAIL_CLOSED: Invalid forward label {y!r} not in declared classes {cls!r}.")
        trans_counts[s][y] += 1

    trans_probs: Dict[Any, Dict[Any, float]] = {}
    sparse_states: List[Any] = []
    for s in cls:
        ns = sum(trans_counts[s].values())
        if ns < int(min_state_count):
            trans_probs[s] = dict(clim)
            sparse_states.append(s)
        else:
            trans_probs[s] = {c: (trans_counts[s][c] + a) / (ns + k * a) for c in cls}
    return {
        "climatology": clim,
        "transition_probs": trans_probs,
        "sparse_fallback_states": tuple(sparse_states),
        "unavailable_curr_count": int(unavailable_curr_count),
    }


def predict_markov_persistence(model: Dict[str, Any], curr_state: Any) -> Tuple[Dict[Any, float], bool]:
    """Returns (probability_dict, used_fallback)."""
    if curr_state in model["transition_probs"] and curr_state not in model["sparse_fallback_states"]:
        return dict(model["transition_probs"][curr_state]), False
    return dict(model["climatology"]), True


# ---------------------------------------------------------------------------
# Evaluation Metrics, Bootstrap CIs & All-h-Phase Diagnostics
# ---------------------------------------------------------------------------

def multiclass_brier_losses(
    predicted: List[Dict[Any, float]],
    realized: List[Any],
    classes: Tuple[Any, ...],
) -> np.ndarray:
    cls = _validate_classes(classes)
    if not predicted or len(predicted) != len(realized):
        raise ValueError("FAIL_CLOSED: predicted and realized must be non-empty and equal length.")
    losses = np.zeros(len(predicted), dtype=float)
    for i, (probs, y_true) in enumerate(zip(predicted, realized)):
        if y_true not in cls:
            raise ValueError(f"FAIL_CLOSED: Unknown realized class {y_true!r}.")
        p = _validate_simplex(probs, cls, f"predicted[{i}]")
        losses[i] = sum((p[c] - (1.0 if c == y_true else 0.0)) ** 2 for c in cls)
    return losses


def brier_skill_score(model_losses: np.ndarray, baseline_losses: np.ndarray) -> float:
    m, b = _validate_loss_arrays(model_losses, baseline_losses)
    bm = float(np.mean(b))
    if bm <= 1e-12:
        raise ValueError("FAIL_CLOSED: Baseline Brier score is zero; BSS undefined.")
    return float(1.0 - (np.mean(m) / bm))


def compute_confusion_matrix(
    predicted: List[Dict[Any, float]],
    realized: List[Any],
    classes: Tuple[Any, ...],
) -> Dict[Any, Dict[Any, int]]:
    cls = _validate_classes(classes)
    if not predicted or len(predicted) != len(realized):
        raise ValueError("FAIL_CLOSED: predicted and realized must be non-empty and equal length.")
    cm: Dict[Any, Dict[Any, int]] = {a: {p: 0 for p in cls} for a in cls}
    for probs, y_true in zip(predicted, realized):
        if y_true not in cls:
            raise ValueError(f"FAIL_CLOSED: Unknown realized class {y_true!r}.")
        p = _validate_simplex(probs, cls, "predicted")
        y_hat = max(cls, key=lambda c: p[c])
        cm[y_true][y_hat] += 1
    return cm


def compute_ece_and_reliability_bins(
    predicted: List[Dict[Any, float]],
    realized: List[Any],
    classes: Tuple[Any, ...],
    n_bins: int = 10,
) -> Dict[str, Any]:
    """Top-label Expected Calibration Error (ECE) and reliability-diagram bins."""
    cls = _validate_classes(classes)
    if not predicted or len(predicted) != len(realized) or isinstance(n_bins, bool) or int(n_bins) < 2:
        raise ValueError("FAIL_CLOSED: Invalid inputs for ECE.")
    confs = np.zeros(len(predicted), dtype=float)
    correct = np.zeros(len(predicted), dtype=float)
    for i, (probs, y_true) in enumerate(zip(predicted, realized)):
        if y_true not in cls:
            raise ValueError(f"FAIL_CLOSED: Unknown realized class {y_true!r}.")
        p = _validate_simplex(probs, cls, "predicted")
        y_hat = max(cls, key=lambda c: p[c])
        confs[i] = p[y_hat]
        correct[i] = 1.0 if y_hat == y_true else 0.0

    edges = np.linspace(0.0, 1.0, int(n_bins) + 1)
    bins: List[Dict[str, Any]] = []
    ece = 0.0
    n = len(predicted)
    for b in range(int(n_bins)):
        lo, hi = edges[b], edges[b + 1]
        mask = (confs >= lo) & (confs <= hi if b == n_bins - 1 else confs < hi)
        cnt = int(np.sum(mask))
        if cnt == 0:
            continue
        avg_conf = float(np.mean(confs[mask]))
        avg_acc = float(np.mean(correct[mask]))
        ece += (cnt / n) * abs(avg_acc - avg_conf)
        bins.append(
            {
                "bin_low": round(float(lo), 4),
                "bin_high": round(float(hi), 4),
                "count": cnt,
                "mean_confidence": round(avg_conf, 6),
                "empirical_accuracy": round(avg_acc, 6),
            }
        )
    return {"ece": round(float(ece), 6), "bins": bins}


def paired_moving_block_bootstrap_bss(
    model_losses: np.ndarray,
    baseline_losses: np.ndarray,
    block_size: int = 20,
    n_bootstrap: int = 1000,
    seed: int = 42,
    ci_level: float = 0.95,
) -> Dict[str, Any]:
    """
    Deterministic paired moving-block bootstrap CI for Brier Score and BSS.
    Requires `len(model_losses) >= block_size >= 1`, `n_bootstrap >= 1`,
    `0 < ci_level < 1`, finite non-negative losses, and non-zero baseline Brier score.
    The exact same sampled block indices are applied to model and baseline losses.
    """
    m, b = _validate_loss_arrays(model_losses, baseline_losses)
    if len(m) < 2:
        raise ValueError("FAIL_CLOSED: model_losses and baseline_losses must have len >= 2.")
    if isinstance(block_size, bool) or int(block_size) < 1:
        raise ValueError(f"FAIL_CLOSED: block_size must be >= 1, got {block_size!r}.")
    if isinstance(n_bootstrap, bool) or int(n_bootstrap) < 1:
        raise ValueError(f"FAIL_CLOSED: n_bootstrap must be >= 1, got {n_bootstrap!r}.")
    if isinstance(ci_level, bool) or not math.isfinite(float(ci_level)) or not (0.0 < float(ci_level) < 1.0):
        raise ValueError(f"FAIL_CLOSED: ci_level must be in (0, 1), got {ci_level!r}.")
    bs = int(block_size)
    if len(m) < bs:
        raise ValueError(
            f"FAIL_CLOSED: Sample size ({len(m)}) is smaller than requested block_size ({bs}); "
            "cannot produce meaningful moving-block bootstrap confidence intervals."
        )
    if float(np.mean(b)) <= 1e-12:
        raise ValueError("FAIL_CLOSED: Baseline Brier score is zero; BSS bootstrap is undefined.")

    n_blocks = max(1, math.ceil(len(m) / bs))
    rng = np.random.default_rng(int(seed))

    bs_samples = np.zeros(int(n_bootstrap), dtype=float)
    bss_samples = np.zeros(int(n_bootstrap), dtype=float)
    n_obs = len(m)
    max_start = n_obs - bs
    for i in range(int(n_bootstrap)):
        starts = rng.integers(0, max_start + 1, size=n_blocks)
        idx = np.concatenate([np.arange(s, s + bs) for s in starts])[:n_obs]
        m_mean = float(np.mean(m[idx]))
        b_mean = float(np.mean(b[idx]))
        if b_mean <= 1e-12:
            raise ValueError("FAIL_CLOSED: Resampled baseline Brier score is zero; BSS undefined.")
        bs_samples[i] = m_mean
        bss_samples[i] = 1.0 - (m_mean / b_mean)

    alpha = (1.0 - float(ci_level)) / 2.0
    return {
        "brier_score": round(float(np.mean(m)), 6),
        "baseline_brier_score": round(float(np.mean(b)), 6),
        "bss": round(brier_skill_score(m, b), 6),
        "brier_ci": (
            round(float(np.percentile(bs_samples, 100.0 * alpha)), 6),
            round(float(np.percentile(bs_samples, 100.0 * (1.0 - alpha))), 6),
        ),
        "bss_ci": (
            round(float(np.percentile(bss_samples, 100.0 * alpha)), 6),
            round(float(np.percentile(bss_samples, 100.0 * (1.0 - alpha))), 6),
        ),
        "block_size": bs,
        "n_bootstrap": int(n_bootstrap),
        "seed": int(seed),
        "n_obs": n_obs,
    }


def compute_all_phase_non_overlapping_diagnostics(
    model_losses: np.ndarray,
    baseline_losses: np.ndarray,
    horizon_days: int,
) -> Dict[str, Any]:
    """
    Subsamples rolling losses at stride `horizon_days` across all h phase offsets.
    Raises ValueError if any phase's baseline Brier score is zero (consistent with `brier_skill_score`).
    """
    m, b = _validate_loss_arrays(model_losses, baseline_losses)
    if isinstance(horizon_days, bool) or int(horizon_days) < 2:
        raise ValueError(f"FAIL_CLOSED: horizon_days must be >= 2, got {horizon_days!r}.")
    h = int(horizon_days)
    if len(m) < h:
        raise ValueError("FAIL_CLOSED: Insufficient observations for all-h-phase diagnostics.")
    phases: List[Dict[str, Any]] = []
    bss_vals: List[float] = []
    bs_vals: List[float] = []
    for phi in range(h):
        sub_m = m[phi::h]
        sub_b = b[phi::h]
        bs_val = float(np.mean(sub_m))
        bss_val = brier_skill_score(sub_m, sub_b)
        bs_vals.append(bs_val)
        bss_vals.append(bss_val)
        phases.append(
            {
                "phase": phi,
                "n_obs": int(len(sub_m)),
                "brier_score": round(bs_val, 6),
                "bss": round(bss_val, 6),
            }
        )
    return {
        "horizon_days": h,
        "median_brier": round(float(np.median(bs_vals)), 6),
        "min_brier": round(float(np.min(bs_vals)), 6),
        "max_brier": round(float(np.max(bs_vals)), 6),
        "median_bss": round(float(np.median(bss_vals)), 6),
        "min_bss": round(float(np.min(bss_vals)), 6),
        "max_bss": round(float(np.max(bss_vals)), 6),
        "phases": phases,
    }
