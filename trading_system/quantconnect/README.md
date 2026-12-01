# QuantConnect Survivor-Free US IBKR Cash Test (`QC_US_LONG3`)

1. Sign up free (`$0`) at **https://www.quantconnect.com**.
2. Open your **Python** project (`Algorithm Lab -> Upgraded Blue Flamingo`).
3. Copy the entire contents of [us_ibkr_cash_quality_momentum.py](us_ibkr_cash_quality_momentum.py) into `main.py`.
4. Click **Build & Backtest** (runs `2010-01-01` to `2022-12-31` across survivor-free AlgoSeek US equities + Morningstar PIT fundamentals, Interactive Brokers Cash account, `5%` free-cash buffer, inverse-vol Top `15`, asymmetric `SPY` `50-SMA`/`200-SMA` re-entry, `0` shorts, `0` margin, `0` ETFs traded).
5. Click the **Overview** tab after the backtest finishes and share:
   - `Compounding Annual Return` (CAGR)
   - `Sharpe Ratio`
   - `Drawdown` (Max DD)
   - `Total Orders` and any platform feedback!
