# Protocol QC_US_EVENT1: Price-Reaction Earnings/Catalyst Drift (IBKR Cash)

**Document ID**: `PROTOCOL-QC-US-EVENT1-20261212`  
**Author**: @Raja Nithin  
**Date**: 2026-12-12  
**Status**: SEALED PRE-EXECUTION (Research Only — Live Paper Bots Untouched)  
**Context**: Separate event-driven alpha sleeve following `QC_US_LONG1–7` (`QC_US_LONG6` remains live on Alpaca Paper).

---

## 1. Fixed Rules (`2010-01-01` to `2022-12-31`, `2023+` Sealed)

- **Compliance & Account**: `BrokerageName.INTERACTIVE_BROKERS_BROKERAGE`, `AccountType.CASH`, `free_portfolio_value_percentage = 0.05`, `94%` max gross equity, `0` shorts, `0` margin, `0` ETFs traded (`SPY` read-only macro gate).
- **Universe (Monthly Quality Refresh)**: Top `800` liquid US common stocks (`Price >= $10`, `DollarVolume > $10M`, `MarketCap > $1B`, `ROE > 0`, `HasFundamentalData == True`, `0` ETFs).
- **Catalyst Event Entry (Daily Scan at `10:00 ET` on Prior Completed Bar)**:
  1. **Gap & Surge**: `Open_t / Close_{t-1} - 1 >= +3.0%` AND `Close_t / Close_{t-1} - 1 >= +6.0%`.
  2. **Strong Close**: `Close_t >= Low_t + 0.65 * (High_t - Low_t)` (closes in top 35% of day's range).
  3. **Volume Surge**: `Volume_t >= 2.5 * AvgVolume_20d`.
  4. **52W High Proximity**: `Close_t >= 0.90 * High_252d`.
- **Portfolio & Exit Rules**:
  - **Slots**: Max `10` equal-weight slots (`9.4%` each, `6%` cash buffer), ranked by `Volume_Ratio * Daily_Return` when multiple signals fire.
  - **Macro Entry Gate**: New entries allowed only when `SPY >= 200-SMA` (or `SPY >= 50-SMA` and `20d ROC > +4%`).
  - **Exits**: Hold up to `30` trading days, OR exit early on `-10%` hard stop from entry, OR `Close < 50-SMA` after `5` trading days.
  - **Staged Cash Settlement**: Sells execute first; new buys wait until `unsettled_cash <= $100` and stay within `settled_cash - 5.5% * NAV`.

---

## 2. Pass Rules (`E1–E6`)

| # | Check | Threshold |
|---|---|---|
| **E1** | CAGR (USD) | `>= 14.0%` (Target `15–18%`) |
| **E2** | Sharpe Ratio | `>= 0.85` |
| **E3** | Max Drawdown | `>= -25.0%` |
| **E4** | Stress Years | `2020` DD `>= -20.0%` AND `2022` DD `>= -20.0%` |
| **E5** | Stability | Positive return in both `2010–2016` and `2017–2022` |
| **E6** | Compliance | `0` shorts, `0` margin, `0` ETFs traded, `0` buying-power errors |
