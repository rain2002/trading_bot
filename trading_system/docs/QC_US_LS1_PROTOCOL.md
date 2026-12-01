# Protocol QC_US_LS1: Survivor-Free US Individual-Stock Long/Short (QuantConnect)

**Document ID**: `PROTOCOL-QC-US-LS1-20261130`  
**Author**: @Raja Nithin  
**Date**: 2026-11-30  
**Status**: SEALED PRE-EXECUTION  

---

## 1. Purpose

Free Yahoo/Stooq feeds miss `47.5%` of delisted US individual stocks. **QuantConnect LEAN** provides free, survivor-free AlgoSeek US equities (including delistings/mergers back to 1998) and Morningstar point-in-time fundamentals. **QC_US_LS1** tests a **zero-ETF, Long/Short + Volatility-Hedged** US individual-stock strategy over `2010-01-01` to `2022-12-31` (`2023-01-01` onward stays sealed).

---

## 2. Fixed Rules (No Tuning)

- **Universe**: Top `500` liquid US common stocks by dollar volume (`Price >= $5`, `HasFundamentalData == True`, `SecurityType.Equity`, zero ETFs).
- **Composite Rank (evaluated at month-end close)**:
  - **Quality (50%)**: Equal-weighted Z-score of `ROE`, `GrossMargin`, and `-DebtToEquity` (from Morningstar PIT fundamentals).
  - **Momentum (50%)**: `12M - 1M` total return (`t-252` to `t-21`, skipping the 1-month short-term reversal).
- **Portfolio Construction (Monthly Rebalance)**:
  - **Normal Regime** (`SPY >= 200-SMA` and `SPY 20d Vol <= 1.5× 250d median`): **+80% Long** (top `20` stocks, `4%` each) and **-40% Short** (bottom `20` stocks, `2%` each) → `+40%` net long.
  - **Stress/Volatile Regime** (`SPY < 200-SMA` or `SPY 20d Vol > 1.5× 250d median`): **+40% Long** (top `20`, `2%` each) and **-40% Short** (bottom `20`, `2%` each) → `0%` market-neutral!
- **Costs & Slippage**: QuantConnect realistic equity commissions + slippage + short borrow fees.
- **Test Period**: `2010-01-01` to `2022-12-31` (`2023-01-01+` sealed).

---

## 3. Pass Rules (`Q1–Q6`)

| # | Check | Threshold |
|---|---|---|
| **Q1** | CAGR (USD) | `>= 12.0%` |
| **Q2** | Sharpe Ratio | `>= 1.00` |
| **Q3** | Max Drawdown | `>= -20.0%` |
| **Q4** | Stress Years | Positive return in `2022` AND `2020` max drawdown `>= -15.0%` |
| **Q5** | Stability | Positive return in both `2010–2016` and `2017–2022` |
| **Q6** | Zero ETFs | `0` ETFs traded |

**Outcome**: If `Q1–Q6` pass in QuantConnect (`2010–2022`), open `2023–Present` once on QuantConnect; if it holds, deploy live/paper to **Alpaca Paper** via QuantConnect or synced Python runner.
