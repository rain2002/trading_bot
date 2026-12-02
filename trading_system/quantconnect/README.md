# QuantConnect Survivor-Free US IBKR Cash Test (`QC_US_LONG4`)

1. Sign up free (`$0`) at **https://www.quantconnect.com**.
2. Open your **Python** project (`Algorithm Lab -> Upgraded Blue Flamingo`).
3. Copy the entire contents of [us_ibkr_cash_quality_momentum.py](us_ibkr_cash_quality_momentum.py) into `main.py`.
4. Click **Build & Backtest** (runs `2010-01-01` to `2022-12-31` across survivor-free AlgoSeek US equities + Morningstar PIT fundamentals: Hybrid `50%` PEAD `SUE` + `50%` Risk-Adj Momentum, Equal-Weight Top `15`, Asymmetric `SPY` `50/200-SMA` Cash Guard, Interactive Brokers Cash account, `0` shorts, `0` margin, `0` ETFs traded).
5. Click the **Overview** tab after the backtest finishes (or let me check it in the browser!).
