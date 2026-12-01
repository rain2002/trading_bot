# QuantConnect Survivor-Free US Long/Short Test (`QC_US_LS1`)

1. Sign up free (`$0`) at **https://www.quantconnect.com**.
2. Create a new **Python** project (`Algorithm Lab -> New Project`).
3. Copy the entire contents of [us_long_short_quality_momentum.py](us_long_short_quality_momentum.py) into `main.py`.
4. Click **Build & Backtest** (runs `2010-01-01` to `2022-12-31` across survivor-free AlgoSeek US equities + Morningstar PIT fundamentals, with `0` ETFs traded).
5. Paste back the summary metrics (`CAGR`, `Sharpe`, `Max Drawdown`, `2020/2022` drawdowns, and whether `Q1–Q6` passed) so we can log it in `trial_log.csv` and—if it passes—open `2023–Present` once and deploy to Alpaca Paper!
