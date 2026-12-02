# Protocol QC_US_LONG4: Hybrid PEAD Earnings Drift + Quality-Momentum (IBKR Cash)

**Document ID**: `PROTOCOL-QC-US-LONG4-20261201`  
**Author**: @Raja Nithin  
**Date**: 2026-12-01  
**Status**: SEALED PRE-EXECUTION  
**Supersedes**: `PROTOCOL-QC-US-LONG3-20261201` (`6.11%` CAGR, `0.369` Sharpe, `-15.30%` Max DD, `0` BP errors)

---

## 1. Hybrid Design (Combining PEAD `SUE` + `LONG2` Momentum + `LONG3` Cash Guard)

1. **Compliance & Execution (`IBKR Cash`, `0` BP Errors)**:
   - `BrokerageName.INTERACTIVE_BROKERS_BROKERAGE`, `AccountType.CASH`, `free_portfolio_value_percentage = 0.05`, `94%` max gross equity, `0` ETFs, `0` shorts, `0` margin.
   - Staged `T+1`/`T+2` cash settlement (liquidate/trim first, wait until `unsettled_cash <= $100`, then buy).
2. **Quality-Gated Hybrid Alpha (`50%` PEAD `SUE` + `50%` Risk-Adjusted Momentum)**:
   - **Universe**: Top `500` liquid US common stocks (`Price >= $10`, `DollarVol > $10M`, `MarketCap > $5B`, `ROE > 0`, `GrossMargin > 0`, `0 <= D/E <= 3.0`).
   - **PEAD `SUE` (`50%`)**: Rolling quarterly `BasicEPS.ThreeMonths` (`>= 9` quarters, `800`-day warm-up): `(EPS_q - EPS_{q-4}) / std(YoY_changes)`, winsorized `1%/99%` & Z-scored.
   - **Momentum (`50%`)**: `0.5 * (Mom_12_1 / Vol60) + 0.5 * (Mom_6_1 / Vol60)`, winsorized `1%/99%` & Z-scored.
   - **Portfolio**: Equal-weight **Top `15`** (`~6.27%` each) with **Top `25` hold buffer** (no daily stock stops, no inverse-vol drag).
3. **Asymmetric `SPY` Macro Cash Guard (`LONG3` Drawdown Control)**:
   - **Risk-OFF (`0%` Cash)**: `SPY < 200-SMA` for `3` consecutive closes.
   - **Early Recovery (`50%` Equity)**: While `SPY < 200-SMA`, if `SPY >= 50-SMA` and `SPY 20d return > +4.0%`, hold `50%` equity.
   - **Full Risk-ON (`94%` Equity)**: `SPY >= 200-SMA` for `3` consecutive closes.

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
