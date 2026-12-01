# Protocol US2: Lower-Turnover US Trend and Volatility Sleeve

**Document ID**: `PROTOCOL-US2-20261130`  
**Author**: @Raja Nithin  
**Date**: 2026-11-30  
**Status**: SEALED PRE-EXECUTION  
**Supersedes**: `PROTOCOL-US1-HG1-20261130` (US1 failed `P5_2x_Costs` alone due to `196%/yr` turnover)

---

## 1. Purpose

US1 passed 7 of 8 checks (`0.9356` Sharpe, `6.72%` USD CAGR, `-11.66%` MaxDD, `0.5088` India correlation) and missed `P5_2x_Costs` by `0.038` Sharpe (`0.8809` vs `0.9191`). **US2** tests whether adding a **10% drift band** (skipping tiny rebalances when target weights change by `< 10%` per asset) reduces turnover enough to clear `P1–P8` at both `1×` and `2×` costs, without fitting any new parameters.

---

## 2. Frozen Inputs & Rules

- **Data**: `us_etf_panel_v1.parquet` (`SPY, QQQ, TLT, GLD, SHY`), SHA-256 `5216672c19b3a3c695aa8509322466998f3bc613748d493d1ff39e23a5b43296`.
- **Test period**: `2007-01-01` to `2022-12-31` (`2023-01-01` onward stays strictly sealed).
- **Signal**: Same as US1 (`25%` target each in `SPY, QQQ, TLT, GLD` when `close > 200-SMA`, else `SHY`; `50%` cut to `SHY` when `SPY` 20d realized vol `> 1.5×` its 250d median).
- **Drift-band rule (new in US2)**: At each month-end `t`, compute target weights `w_target` and current open-estimated weights `w_curr`. Rebalance is executed at `t+1` open **only if** `max_i |w_target[i] - w_curr[i]| >= 0.10` (`10%` band). Otherwise, hold existing shares (zero trades, zero cost).
- **Costs**: `10 bps` per side (`5 bps` fees + `5 bps` slippage); stressed `2×` = `20 bps` per side.
- **Trials**: Adds `1` trial (`U2_BAND`) to `trial_log.csv` using full cumulative `N = len(trial_log) + 1`.

---

## 3. Pass Rules (`P1–P8`)

Identical to US1 (`B0` = 25% equal-weight monthly rebalanced, `B1` = `SPY` buy-and-hold):
- **P1**: `U2_BAND` Sharpe `>= B0 + 0.10`
- **P2**: `U2_BAND` CAGR (USD) `>= 6.0%`
- **P3**: Max drawdown `>= -20.0%`
- **P4**: `2008`, `2020`, `2022` drawdowns each `>= -15.0%`
- **P5**: At `2×` costs (`20 bps`/side), `P1` and `P2` still hold
- **P6**: Annual turnover `<= 400%` and switches `<= 12/yr`
- **P7**: Both halves (`2007–2014`, `2015–2022`) Sharpe `> 0` and MaxDD `>= -20.0%`
- **P8**: Monthly correlation with India Core (`C0`, clean `2007-09-26..2022-12-31`) `< 0.60`

**Outcome**: If `P1–P8` all pass, `US2` graduates to a **zero-capital Alpaca Paper Shadow** (`state-shadow-us` + live dashboard Pod A) for a 13-week forward check. Otherwise, US2 is archived with no retries.
