# Protocols US1 and HG1: US ETF Sleeve and Fund Hedge Overlay

**Document ID**: `PROTOCOL-US1-HG1-20261130`  
**Author**: @Raja Nithin  
**Date**: 2026-11-30  
**Status**: SEALED PRE-EXECUTION  

---

## 1. What US1 and HG1 Test

These two tests put the US market and the hedge back into the plan with evidence behind them. **US1** asks whether a rule-based US ETF sleeve (stocks, bonds, gold, cash) beats simply holding the same ETFs, with shallower drawdowns. **HG1** asks whether cutting equity when markets turn stressed protects the existing India core without costing much return.

Both follow the Master Plan mission: two markets, hedging in volatile or uncertain conditions, and long or short where legal. Neither picks stocks, and neither touches live Gate B.

1. Commit this protocol alone with its SHA-256, before any code.
2. Build the US ETF data panel and its data gate, with no backtest.
3. Run US1 once and HG1 once, and log both in `trial_log.csv`.
4. Reviewer checks hashes and results against the pass rules.
5. Only after both pass: a separate protocol for short hedges (`SH1`).

---

## 2. Shared Rules and Frozen Data

- **Freeze before code**: Committed alone with its SHA-256. Any edit requires a new version and hash.
- **Fixed parameters**: Every window, weight, and threshold is fixed below. No grid, no search.
- **One run each**: Logged with code commit, data hash, and protocol hash.
- **Trials**: US1 adds 2 trials (`U1`, `U2`) and HG1 adds 2 (`H1`, `H2`). DSR uses the cumulative count at run time.
- **US data**: Dividend-adjusted daily closes (and opens) for `SPY`, `QQQ`, `TLT`, `GLD`, `SHY`, saved as `us_etf_panel_v1.parquet` with SHA-256 and tracked in git. Missing dates stay `NaN`, never filled.
- **Timing**: A signal uses data up to the close of day $t$ and trades at the next open (monthly rules trade at the first open of the next month).
- **Costs**: `5 bps` fees + `5 bps` slippage per side (`10 bps` total per side) on US ETFs; India uses the earlier cost model (`5.0 bps` / `20.0 bps` stressed or exact `C0` schedule). Repeated at `2×` costs.
- **Currency**: US1 is measured in USD (INR conversion reported as a side table only).
- **Sealed holdout**: `2023-01-01` onward is **not read** by either test.

---

## 3. US1: US ETF Trend and Volatility Sleeve

### Rules (Fixed)
- **Risk assets**: `SPY`, `QQQ`, `TLT`, `GLD`, each with a `25%` target weight. **Cash asset**: `SHY`.
- At each month-end, an asset is held if its close is above its own **200-day simple moving average**. Otherwise its `25%` goes to `SHY`.
- If the **20-day realized volatility of `SPY`** is above **`1.5×` its own 250-day median**, every held asset is cut to **half weight** (`12.5%`) and the rest goes to `SHY`, until the condition clears at a month-end.
- **Test period**: `2007-01-01` to `2022-12-31` (`2005–2006` provides `>= 250` warm-up sessions).

### Trials and Comparators
| Run | Description | Role |
|---|---|---|
| **U1** | Rules above (`200`-day SMA) | Only run that can pass or fail US1 |
| **U2** | Same rules with `10`-month average (`210` trading days) | Sensitivity only; cannot rescue U1 |
| **B0** | Equal-weight `25%` each (`SPY, QQQ, TLT, GLD`), rebalanced monthly | Baseline |
| **B1** | `100% SPY` buy-and-hold | Reference |

### Pass Rules (All for U1)
| # | Check | Threshold |
|---|---|---|
| **P1** | Sharpe vs B0 | At least `+0.10` |
| **P2** | CAGR (USD) | At least `6.0%` |
| **P3** | Max drawdown | No worse than `-20%` |
| **P4** | `2008`, `2020`, `2022` drawdowns | Each no worse than `-15%` |
| **P5** | At `2×` costs | `P1` and `P2` still hold |
| **P6** | Turnover | At most `400%` / year, at most `12` full switches / year |
| **P7** | Stability | Sharpe `> 0` and max drawdown `>= -20%` in both halves of `2007–2022` |
| **P8** | Monthly correlation with India core | Below `0.60` |

**Outcomes**: `P1–P4` pass and nothing else fails → `U1` becomes a zero-capital Alpaca paper shadow (13-week forward check). Any of `P1–P4` fails → archived with no retries.

---

## 4. HG1: Fund-Level Hedge Overlay

### Rules (Fixed)
- **Series tested**: Static India core replay (`C0`). If `C0` starts after `2010`, the `2008` check is marked `NOT_TESTABLE`.
- **Stress state ON** when both hold at close: `Nifty 50 < 200-day SMA` **AND** `20-day realized volatility of Nifty 50 > 1.5× its own 250-day median`.
- **Stress state OFF** when either condition clears for **5 consecutive sessions**.
- **In stress**: Equity ETFs in the India core (`NIFTYBEES`, `MID150BEES`, `MON100`) are cut to **half weight** (`50%` cut in `H1`, `75%` cut in `H2`), and the cut moves to `LTGILTBEES` / `LIQUIDBEES` already in the core at the next open.

### Trials
| Run | Equity Cut in Stress | Role |
|---|---|---|
| **H1** | `50%` | Only run that can pass or fail HG1 |
| **H2** | `75%` | Sensitivity only; cannot rescue H1 |

### Pass Rules (All for H1 against C0)
| # | Check | Threshold |
|---|---|---|
| **G1** | Max drawdown | At least `5` points shallower than `C0` |
| **G2** | CAGR | No more than `1.0` point below `C0` |
| **G3** | Sharpe | At least `C0 + 0.05` |
| **G4** | `2008` (if testable), `2020`, `2022` drawdowns | Each no worse than `C0` |
| **G5** | Share of days in stress | Between `8%` and `30%` |
| **G6** | At `2×` costs | `G1`, `G2`, `G3` still hold |
| **G7** | Switches | At most `6` stress entries / year |

**Outcomes**: `G1–G4` pass and nothing else fails → zero-capital shadow signal in manager for 13 weeks. Any of `G1–G3` fails → archived with no retries.
