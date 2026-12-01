# Protocol US3: Trend-Only US ETF Sleeve (No Vol-Cut Flip)

**Document ID**: `PROTOCOL-US3-20261130`  
**Author**: @Raja Nithin  
**Date**: 2026-11-30  
**Status**: SEALED PRE-EXECUTION  
**Supersedes**: `PROTOCOL-US2-20261130` (US2 missed `P5_2x_Costs` due to `191.6%/yr` turnover from the 20d/250d SPY vol-cut)

---

## 1. Purpose

US1 and US2 both passed 7 of 8 checks (`P1–P4`, `P6–P8`) and missed `P5_2x_Costs` solely because the 20d/250d SPY volatility cut flipped weights by `12.5%–25%` frequently. **US3** removes the volatility-cut flip and tests the pure **200-day SMA trend filter** on `SPY, QQQ, TLT, GLD, SHY` with zero fitted parameters.

---

## 2. Frozen Inputs & Rules

- **Data**: `us_etf_panel_v1.parquet`, SHA-256 `5216672c19b3a3c695aa8509322466998f3bc613748d493d1ff39e23a5b43296`.
- **Test period**: `2007-01-01` to `2022-12-31` (`2023-01-01` onward stays strictly sealed).
- **Rules (fixed)**:
  - Risk assets: `SPY`, `QQQ`, `TLT`, `GLD` (`25%` target each). Cash asset: `SHY`.
  - At each month-end `t`, an asset is held at `25%` if its close `> 200-day SMA`; otherwise its `25%` goes to `SHY`.
  - Trades execute at `t+1` open. **No** 20d/250d vol-cut flip.
- **Costs**: `10 bps` per side (`1×`); `20 bps` per side (`2×`).
- **Trials**: Adds `1` trial (`U3_TREND`) to `trial_log.csv` using full `N = len(trial_log) + 1`.

---

## 3. Pass Rules (`P1–P8`)

Identical to US1/US2 (`B0` = 25% equal-weight monthly rebalanced):
- **P1**: `U3_TREND` Sharpe `>= B0 + 0.10`
- **P2**: `U3_TREND` CAGR (USD) `>= 6.0%`
- **P3**: Max drawdown `>= -20.0%`
- **P4**: `2008`, `2020`, `2022` drawdowns each `>= -15.0%`
- **P5**: At `2×` costs (`20 bps`/side), `P1` and `P2` still hold
- **P6**: Annual turnover `<= 400%` and switches `<= 12/yr`
- **P7**: Both halves (`2007–2014`, `2015–2022`) Sharpe `> 0` and MaxDD `>= -20.0%`
- **P8**: Monthly correlation with clean India Core (`C0`, `2007-09-26..2022-12-31`) `< 0.60`

**Outcome**: If `P1–P8` all pass, `US3` graduates to a **zero-capital Alpaca Paper Shadow** (`state-shadow-us` + live dashboard Pod A). Otherwise, US ETF trend is archived.
