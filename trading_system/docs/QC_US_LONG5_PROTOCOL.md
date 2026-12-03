# Protocol QC_US_LONG5: Pure PEAD Earnings Drift (`SUE`) + Raised Risk Ceiling (IBKR Cash)

**Document ID**: `PROTOCOL-QC-US-LONG5-20261202`  
**Author**: @Raja Nithin  
**Date**: 2026-12-02  
**Status**: SEALED PRE-EXECUTION  
**Supersedes**: `PROTOCOL-QC-US-LONG4-20261201` (`8.96%` CAGR, `0.489` Sharpe, `-17.80%` Max DD, `0` BP errors)

---

## 1. Pure Engine Design (No Hybrid Blend, Raised Risk Ceiling)

1. **Compliance & Execution (`IBKR Cash`, `0` BP Errors)**:
   - `BrokerageName.INTERACTIVE_BROKERS_BROKERAGE`, `AccountType.CASH`, `free_portfolio_value_percentage = 0.05`, `94%` max gross equity, `0` ETFs, `0` shorts, `0` margin.
   - Staged `T+1`/`T+2` cash settlement (liquidate/trim first, wait until `unsettled_cash <= $100`, then buy within settled-cash buffer).
2. **Pure PEAD (`SUE`) Engine (No Momentum Blend)**:
   - **Universe**: Top `800` liquid US common stocks (`Price >= $5`, `DollarVolume > $5M`, `MarketCap > $1B`, `HasFundamentalData == True`, `0` ETFs).
   - **Signal**: Rolling quarterly `BasicEPS.ThreeMonths` (`>= 9` quarters, `800`-day warm-up): `SUE = (EPS_q - EPS_{q-4}) / std(YoY_changes)`.
   - **Selection & Schedule**: Rebalance on the **`5th` trading day of each month** into Top `12` stocks with `SUE >= 2.5` (falling back to top `12` positive `SUE` if fewer than `12` meet `2.5`), equal-weighted, with Top `25` hold buffer.
3. **Crisis-Only Tail Guard (Eliminates Bull-Dip Cash Drag)**:
   - Stay `94%` invested through normal `SPY` pullbacks.
   - Only cut to **`50%` equity / `50%` USD cash** during severe bear markets (`SPY < 200-SMA * 0.95` for `5` consecutive closes); return to `94%` once `SPY >= 200-SMA` for `3` consecutive closes.

---

## 2. Pass Rules (`Q1–Q6`, `2010-01-01` to `2022-12-31`, `2023+` Sealed)

| # | Check | Threshold |
|---|---|---|
| **Q1** | CAGR (USD) | `>= 14.0%` (Target `15–18%`) |
| **Q2** | Sharpe Ratio | `>= 0.75` |
| **Q3** | Max Drawdown | `>= -28.0%` (Raised risk ceiling, still `< SPY`'s `-33.7%`) |
| **Q4** | Stress Years | `2020` DD `>= -25.0%` AND `2022` DD `>= -25.0%` |
| **Q5** | Stability | Positive return in both `2010–2016` and `2017–2022` |
| **Q6** | Compliance | `0` shorts, `0` margin/leverage, `0` ETFs traded (`AccountType.CASH`), `0` buying-power errors |
