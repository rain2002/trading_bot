# Protocol QC_US_LONG2: Staged-Settlement US Quality-Gated Momentum (IBKR Cash)

**Document ID**: `PROTOCOL-QC-US-LONG2-20261201`  
**Author**: @Raja Nithin  
**Date**: 2026-12-01  
**Status**: SEALED PRE-EXECUTION  
**Supersedes**: `PROTOCOL-QC-US-LONG1-20261201` (`7.31%` CAGR, `0.34` Sharpe, `-35.60%` Max DD)

---

## 1. Changes from `QC_US_LONG1` (Diagnosed Fixes)

1. **Staged Cash Settlement (`AccountType.CASH` fix)**: Liquidate exited stocks first; wait until `unsettled_cash <= $100` (`T+1`/`T+2` settlement) before submitting new buys so `98%` of NAV is actually deployed.
2. **Quality-Gated Risk-Adjusted Momentum + Rank Buffer**:
   - Quality **Gate** (not 50% return drag): Top `500` liquid US common stocks with `Price >= $10`, `DollarVolume > $10M`, `MarketCap > $2B`, `ROE > 0`, `GrossMargin > 0`, `0 <= Debt/Equity <= 3.0`.
   - Rank by **Volatility-Adjusted Momentum**: `0.5 * (Mom_12_1 / Vol60) + 0.5 * (Mom_6_1 / Vol60)` (winsorized `1%/99%`, Z-scored).
   - **Concentrated Top `12`** (`~8.17%` each, `98%` invested, `2%` cash buffer) with a **Top `25` hold buffer** to reduce churn and settlement delays.
3. **Daily `SPY` 200-SMA Risk-OFF / Risk-ON (`3`-day confirm, no noisy 20d Vol trigger)**:
   - **Risk-OFF**: If `SPY < 200-SMA` for `3` consecutive closes, liquidate to **`100%` USD Cash** immediately (protects against fast crashes like 2020/2022).
   - **Risk-ON**: If `SPY >= 200-SMA` for `3` consecutive closes, re-enter Top `12` once cash is settled.

---

## 2. Pass Rules (`Q1–Q6`, `2010-01-01` to `2022-12-31`, `2023+` Sealed)

| # | Check | Threshold |
|---|---|---|
| **Q1** | CAGR (USD) | `>= 12.0%` (Target `15–18%`) |
| **Q2** | Sharpe Ratio | `>= 1.00` |
| **Q3** | Max Drawdown | `>= -20.0%` |
| **Q4** | Stress Years | `2020` DD `>= -15.0%` AND `2022` DD `>= -15.0%` |
| **Q5** | Stability | Positive return in both `2010–2016` and `2017–2022` |
| **Q6** | Compliance | `0` shorts, `0` margin/leverage, `0` ETFs traded (`AccountType.CASH`) |
