# Protocol DTQ1: Delivery-Volume Entry Filter for Fixed S2

**Document ID**: `PROTOCOL-NSE-DTQ1-20261129`  
**Author**: @Raja Nithin  
**Date**: 2026-11-29  
**Status**: SEALED PRE-EXECUTION  

---

## 1. What DTQ1 Tests

DTQ1 passes only if blocking S2 entries on stocks with weak delivery volume improves risk-adjusted return over plain fixed S2, and does so in the years S2 was weakest. It adds no fitted parameter: one threshold is fixed here, so there is nothing to tune. The test is one run, with a kill rule and a random-filter control.

Even a full pass adds only about 0.3–0.5 points to the whole fund at the 30% S2 cap. The fund target stays 11–13%; DTQ1 can only earn S2 a place in a zero-capital forward shadow.

**Order**: This document is committed alone with its SHA-256, then the coder builds the test script, runs it once, logs it in `trial_log.csv`, and the reviewer checks the JSON against the pass rules.

---

## 2. Frozen Inputs

Nothing below changes after this document is committed:

- **Delivery data**: `nse_delivery_panel_v1.parquet`, SHA-256 `4d1fa710d4d3863ea19f4cafb1260f293b0879c9ab421fe265e3c68b97892dd6`, `EQ` series only, `2007-09-17` to `2024-07-05`. The runner verifies the hash at the start of the run and aborts on a mismatch.
- **Price panel and universe**: `NSE_PANEL_V2` (`d2806b81342339edcd6debf60a8dfcac7042ab7b9f630db1795b925cb68a2156`) with the same S2 eligibility rules as `NSE_S2_WALK_FORWARD_PROTOCOL_V1.md` (`03ea0ad3...`).
- **S2 baseline**: Fixed S2 with `lookback_90 = 90`, `exit_sma_window = 150`, `trail_scale = 1.0`. No re-fitting anywhere in DTQ1.
- **Test period**: `2009-01-01` to `2022-12-31` (the delivery signal needs 250 sessions of history first). Results are also reported for `2013–2022` to compare with earlier S2 figures.
- **Costs**: Same V1.1 cost model as the walk-forward (`27.0` bps buy, `25.5` bps sell, `₹15.93` DP fee), and a second run at `2×` costs (`54.0` bps buy, `51.0` bps sell, `₹31.86` DP fee).
- **Sealed holdout**: `2023-01-01` to `2024-07-05` is **not read** by this test.
- **Missing data**: A delivery value that is `NaN` stays `NaN`. It is never filled or carried forward.

---

## 3. Signal and Filter Rule

The filter only decides whether S2 may open a new position. It never closes a position, so S2's exits stay exactly as in the baseline.

$$DTQ_{i,t} = \frac{\text{mean of } DELIV\_PCT_i \text{ over the last 20 sessions up to } t}{\text{median of } DELIV\_PCT_i \text{ over the last 250 sessions up to } t}$$

- **Entry rule**: S2 may buy stock $i$ at the open of $t+1$ only if $DTQ_{i,t} \ge 1.00$ (recent delivery at or above the stock's own norm).
- **Own baseline**: Normalized against the stock's own 250-session median, because median delivery drifts from ~65% in 2007 to ~53% in 2024 and differs between stocks.
- **NaN rule**: If any of the 20 recent values is `NaN`, or fewer than 200 of the 250 baseline values exist, the stock has no signal and cannot be bought that day. No fill, no carry.
- **Timing**: Delivery for day $t$ is published after the close, so it is used for the $t+1$ open only (same timing S2 uses for its own signal). No same-day use.
- **Series**: `EQ` rows only. A stock that moves to another series has `NaN` and is ineligible until it has history again.
- **Everything else**: Ranking, sizing, trail, exit SMA, and cash handling are identical to the fixed S2 baseline.

---

## 4. Trials, Controls and Holdout

DTQ1 adds 2 trials to `trial_log.csv`. The deflated Sharpe uses the cumulative count at run time, never a smaller one.

| Trial | Filter | Role |
|---|---|---|
| **T1** | `DTQ >= 1.00` | The only trial that can pass or fail DTQ1 |
| **T2** | `DTQ >= 1.10` | Sensitivity only. It can never rescue a failed T1. |

- **Random-filter control**: For T1, block the same share of entries at random, 500 times, with fixed seed `20261129`, and record the Sharpe of each run.
- **Baseline**: Fixed S2 on the same panel, period, and costs, run once and reported beside T1 and T2.
- **Holdout**: `2023-01-01` to `2024-07-05` stays sealed. It opens at most once, and only if a DTQ-filtered S2 finishes 13 weeks of forward shadow and is being considered for capital.

---

## 5. Pass Rules

All rules apply to **T1** against the fixed S2 baseline over `2009–2022`, and are also reported for `2013–2022`:

| # | Check | Threshold |
|---|---|---|
| **D1** | Sharpe | At least baseline `+ 0.10` |
| **D2** | Combined return of `2015, 2018, 2019, 2022` | At least `+3.0` percentage points above baseline, with at least 3 of the 4 years not worse |
| **D3** | Max drawdown | No worse than baseline |
| **D4** | At `2×` costs | Sharpe at least baseline (also at `2×` costs) `+ 0.05` |
| **D5** | Top 5 trades removed from both | T1 Sharpe still above baseline |
| **D6** | Share of S2 entries blocked | Between `15%` and `70%`, with valid signals on at least `95%` of entry-candidate days |
| **D7** | Random-filter control | T1 Sharpe above the 95th percentile of the 500 random-filter Sharpes |

The baseline's own numbers are computed in the same run. Earlier figures (`14.85%` CAGR, `1.15` Sharpe, `-20.79%` drawdown for `2013–2022`) are only a cross-check that the replication is right.

---

## 6. Outcomes

- **D1–D7 all pass**: A DTQ-filtered S2 starts as a separate zero-capital forward shadow with its own state branch. It needs 13 weeks with fidelity checks before any capital discussion. Live Gate B is untouched.
- **D1, D2, or D7 fails**: DTQ is archived as research. Delivery volume is not retried with other thresholds, windows, or ranking forms.
- **Only D3, D4, D5, or D6 fails**: No shadow, and one line in the report says which. DTQ is not retried without a new protocol and a new hash.
- **T2 passes but T1 fails**: No promotion. T2 is a sensitivity row only.
- **Replication mismatch**: If the baseline's `2013–2022` result differs from the earlier fixed-S2 figures by more than `0.5` points of CAGR, stop and report the gap before reading any T1 result.
