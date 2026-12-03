# Protocol QC_US_LONG6: Dual-Mode Quality-Momentum / Low-Vol Rotation (IBKR Cash)

**Document ID**: `PROTOCOL-QC-US-LONG6-20261202`  
**Author**: @Raja Nithin  
**Date**: 2026-12-02  
**Status**: SEALED PRE-EXECUTION  
**Supersedes**: `PROTOCOL-QC-US-LONG5-20261202` (`8.02%` CAGR, `0.398` Sharpe, `-31.60%` Max DD, `0` BP errors)

---

## 1. Dual-Mode Cash-Account Design (Never Sit in `0%` Dead Cash)

1. **Compliance & Execution (`IBKR Cash`, `0` BP Errors)**:
   - `BrokerageName.INTERACTIVE_BROKERS_BROKERAGE`, `AccountType.CASH`, `free_portfolio_value_percentage = 0.05`, `94%` max gross equity, `0` ETFs, `0` shorts, `0` margin.
   - Staged `T+1`/`T+2` cash settlement (liquidate/trim first, wait until `unsettled_cash <= $100`, then buy within settled-cash buffer).
2. **Risk-ON Mode (`SPY >= 200-SMA` for `3` closes, OR `SPY >= 50-SMA` + `20d ROC > +4%`)**:
   - **Universe**: Top `600` liquid US common stocks (`Price >= $10`, `DollarVol > $5M`, `MarketCap > $500M`, `ROE > 0`, `GrossMargin > 0`, `0 <= D/E <= 3.0`, `0` ETFs).
   - **Rank**: `50% (Mom_12_1 / Vol60) + 50% (Mom_6_1 / Vol60)` (winsorized `1%/99%`, Z-scored).
   - **Portfolio**: Equal-weight **Top `10`** (`9.4%` each, Top `20` hold buffer).
3. **Risk-OFF Mode (`SPY < 200-SMA` for `3` closes, not in recovery)**:
   - Instead of `0%` dead USD cash, rotate into **Top `10` Lowest-Volatility Quality Large-Caps** (`MarketCap > $10B`, `ROE > 0`, `GrossMargin > 0`, `0 <= D/E <= 2.0`, lowest 252-day realized volatility, `9.4%` each, Top `20` hold buffer).

---

## 2. Pass Rules (`Q1–Q6`, `2010-01-01` to `2022-12-31`, `2023+` Sealed)

| # | Check | Threshold |
|---|---|---|
| **Q1** | CAGR (USD) | `>= 13.0%` (Target `14–18%`) |
| **Q2** | Sharpe Ratio | `>= 0.85` |
| **Q3** | Max Drawdown | `>= -25.0%` |
| **Q4** | Stress Years | `2020` DD `>= -20.0%` AND `2022` DD `>= -20.0%` |
| **Q5** | Stability | Positive return in both `2010–2016` and `2017–2022` |
| **Q6** | Compliance | `0` shorts, `0` margin/leverage, `0` ETFs traded (`AccountType.CASH`), `0` buying-power errors |
