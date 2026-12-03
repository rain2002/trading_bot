# Protocol QC_US_LONG7: Dual-Mode Momentum / 50% Low-Vol + 50% Cash (IBKR Cash)

**Document ID**: `PROTOCOL-QC-US-LONG7-20261202`  
**Author**: @Raja Nithin  
**Date**: 2026-12-02  
**Status**: SEALED PRE-EXECUTION  
**Supersedes**: `PROTOCOL-QC-US-LONG6-20261202` (`12.57%` CAGR, `0.548` Sharpe, `-30.20%` Max DD, `0` BP errors)

---

## 1. Targeted Risk Refinement (Keep `LONG6` Bull Engine, Cut Risk-OFF Exposure to `50%`)

1. **Compliance & Execution (`IBKR Cash`, `0` BP Errors)**:
   - `BrokerageName.INTERACTIVE_BROKERS_BROKERAGE`, `AccountType.CASH`, `free_portfolio_value_percentage = 0.05`, `94%` max gross equity, `0` ETFs, `0` shorts, `0` margin.
   - Staged `T+1`/`T+2` cash settlement.
2. **Risk-ON Mode (`94%` Equity — Unchanged from `QC_US_LONG6`)**:
   - `SPY >= 200-SMA` (`3` closes) OR (`SPY >= 50-SMA` & `20d ROC > +4%`): Top `10` Quality-Gated Momentum (`Price >= $10`, `DollarVol > $5M`, `MarketCap > $500M`, `ROE > 0`, `GrossMargin > 0`, `0 <= D/E <= 3.0`), `9.4%` each, Top `20` hold buffer.
3. **Risk-OFF Mode (`50%` Low-Vol + `50%` USD Cash)**:
   - `SPY < 200-SMA` (`3` closes, not in recovery): Rotate into Top `10` Lowest-Volatility Quality Large-Caps (`MarketCap > $10B`, `ROE > 0`, `GrossMargin > 0`, `0 <= D/E <= 2.0`, lowest 252d vol) at **`50%` gross equity** (`5.0%` each) + **`50%` USD Cash** (instead of `94%` equity).

---

## 2. Pass Rules (`Q1–Q6`, `2010-01-01` to `2022-12-31`, `2023+` Sealed)

| # | Check | Threshold |
|---|---|---|
| **Q1** | CAGR (USD) | `>= 12.0%` |
| **Q2** | Sharpe Ratio | `>= 0.70` |
| **Q3** | Max Drawdown | `>= -22.0%` |
| **Q4** | Stress Years | `2020` DD `>= -20.0%` AND `2022` DD `>= -20.0%` |
| **Q5** | Stability | Positive return in both `2010–2016` and `2017–2022` |
| **Q6** | Compliance | `0` shorts, `0` margin/leverage, `0` ETFs traded (`AccountType.CASH`), `0` buying-power errors |
