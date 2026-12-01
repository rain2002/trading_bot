# Protocol QC_US_LONG3: Inverse-Vol + Asymmetric Re-Entry US Momentum (IBKR Cash)

**Document ID**: `PROTOCOL-QC-US-LONG3-20261201`  
**Author**: @Raja Nithin  
**Date**: 2026-12-01  
**Status**: SEALED PRE-EXECUTION  
**Supersedes**: `PROTOCOL-QC-US-LONG2-20261201` (`10.60%` CAGR, `0.487` Sharpe, `-28.20%` Max DD, `20` buying-power errors, `55`-day flat stretches)

---

## 1. Diagnosed Fixes from QuantConnect Platform Analysis

1. **Eliminate Buying-Power Rejections**: Set `self.settings.free_portfolio_value_percentage = 0.05` and cap target gross equity at **`94%`** (`6%` cash buffer) for `AccountType.CASH`.
2. **Fix 55-Day Flat Stretches (Asymmetric Re-Entry)**:
   - **Risk-OFF (`0%` equity)**: `SPY < 200-SMA` for `3` consecutive closes.
   - **Early Recovery (`50%` equity)**: While `SPY < 200-SMA`, if `SPY >= 50-SMA` and `SPY 20d return > +4.0%`, re-enter at `50%` gross equity.
   - **Full Risk-ON (`94%` equity)**: `SPY >= 200-SMA` for `3` consecutive closes.
3. **Cut Max Drawdown & Improve Sharpe (Stock Trend + Inverse-Vol Sizing)**:
   - Universe & quality gate unchanged (`Top 500` liquid, `Price >= $10`, `DollarVol > $10M`, `MarketCap > $2B`, `ROE > 0`, `GrossMargin > 0`, `0 <= D/E <= 3.0`, `0` ETFs).
   - **Stock-Level Trend Gate**: Require `Close > 100-SMA` at selection; exit any held stock that closes below its `100-SMA` for `3` consecutive days.
   - **Inverse-Volatility Weighting (`1 / Vol60`)** across Top `15` stocks (single-stock cap `10%`) with Top `25` hold buffer.

---

## 2. Pass Rules (`Q1–Q6`, `2010-01-01` to `2022-12-31`, `2023+` Sealed)

| # | Check | Threshold |
|---|---|---|
| **Q1** | CAGR (USD) | `>= 12.0%` (Target `15–18%`) |
| **Q2** | Sharpe Ratio | `>= 1.00` |
| **Q3** | Max Drawdown | `>= -20.0%` |
| **Q4** | Stress Years | `2020` DD `>= -15.0%` AND `2022` DD `>= -15.0%` |
| **Q5** | Stability | Positive return in both `2010–2016` and `2017–2022` |
| **Q6** | Compliance | `0` shorts, `0` margin/leverage, `0` ETFs traded (`AccountType.CASH`), `0` buying-power errors |
