# Protocol QC_US_LONG1: RBI-LRS Compliant US Individual-Stock Quality + Momentum (IBKR Cash)

**Document ID**: `PROTOCOL-QC-US-LONG1-20261201`  
**Author**: @Raja Nithin  
**Date**: 2026-12-01  
**Status**: SEALED PRE-EXECUTION  
**Supersedes**: `PROTOCOL-QC-US-LS1-20261130` (Shorting/margin removed per RBI LRS rules for Indian residents on IBKR)

---

## 1. Regulatory & Broker Constraints (India → US IBKR)

Under RBI Liberalised Remittance Scheme (LRS) / FEMA rules for Indian residents:
- **No margin, no leverage, no short-selling** of US equities.
- **Interactive Brokers Cash Account (`AccountType.CASH`)** only.
- **Zero ETFs traded** (individual US common stocks only; `SPY` is read-only as macro/volatility sensor).

---

## 2. Fixed Rules (`2010-01-01` to `2022-12-31`, `2023+` Sealed)

- **Universe**: Top `500` liquid US common stocks (`Price >= $5`, `DollarVolume > $5M`, `HasFundamentalData == True`, `0` ETFs).
- **Score (Monthly Rebalance)**: `50%` Quality Z-score (`ROE`, `GrossMargin`, `-DebtToEquity`) + `50%` `12M - 1M` Momentum Z-score.
- **Cash-Account Sizing & Volatile-Regime Hedge**:
  - **Normal Regime** (`SPY >= 200-SMA` and `SPY 20d Vol <= 1.5× 250d median`): **`98%` Long** across Top `20` stocks (`4.9%` each, `2%` cash buffer for cash-account settlement).
  - **Stress/Volatile Regime** (`SPY < 200-SMA` or `SPY 20d Vol > 1.5× 250d median`): Cut equity to **`25%` Long** (Top `10` stocks, `2.5%` each) and hold **`75%` USD Cash**.
- **Execution**: Rebalance at `10:00 ET` (`30` minutes after market open) on the first trading day of each month using IBKR realistic commissions.

---

## 3. Pass Rules (`Q1–Q6`)

| # | Check | Threshold |
|---|---|---|
| **Q1** | CAGR (USD) | `>= 12.0%` |
| **Q2** | Sharpe Ratio | `>= 1.00` |
| **Q3** | Max Drawdown | `>= -20.0%` |
| **Q4** | Stress Years | `2020` DD `>= -15.0%` AND `2022` DD `>= -15.0%` |
| **Q5** | Stability | Positive return in both `2010–2016` and `2017–2022` |
| **Q6** | Compliance | `0` short positions, `0` margin/leverage, `0` ETFs traded |
