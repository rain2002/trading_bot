from AlgorithmImports import *
import numpy as np


class USIBKRCashQualityMomentum(QCAlgorithm):
    """
    Protocol QC_US_LONG1: Survivor-Free US Individual-Stock Quality-Momentum (IBKR Cash / RBI LRS)
    Protocol SHA-256: 4c61d6c77ba86b90ddd04fa5d177a7d76a49838dc614947215a020a342c5a73d

    Rules (2010-01-01 to 2022-12-31, 2023+ sealed):
      - Zero ETFs traded. SPY is subscribed strictly as a macro regime/volatility sensor.
      - IBKR Cash Account (RBI LRS compliant): 0% margin, 0% leverage, 0% shorting.
      - Universe: Top 500 liquid US common stocks (Price >= $5, DollarVolume > $5M, HasFundamentalData=True).
      - Score: 50% Quality Z-score (ROE, Gross Margin, -Debt/Equity) + 50% 12M-1M Momentum Z-score.
      - Normal regime: +98% Long Top 20 (4.9% each) + 2% USD Cash buffer.
      - Stress regime (SPY < 200-SMA or SPY 20d Vol > 1.5x 250d median): +25% Long Top 10 (2.5% each) + 75% USD Cash.
    """

    def initialize(self) -> None:
        self.set_start_date(2010, 1, 1)
        self.set_end_date(2022, 12, 31)
        self.set_cash(100000)

        # Interactive Brokers Cash account (no margin, no shorting — RBI LRS compliant)
        self.set_brokerage_model(BrokerageName.INTERACTIVE_BROKERS_BROKERAGE, AccountType.CASH)
        self.set_security_initializer(
            BrokerageModelSecurityInitializer(
                self.brokerage_model,
                FuncSecuritySeeder(self.get_last_known_prices),
            )
        )
        self.universe_settings.asynchronous = True
        self.universe_settings.resolution = Resolution.DAILY

        # SPY strictly as macro sensor (never traded)
        self.spy = self.add_equity("SPY", Resolution.DAILY).symbol
        self.spy_sma200 = self.sma(self.spy, 200, Resolution.DAILY)
        self.spy_vol_window = RollingWindow[float](250)
        self.spy_ret_window = RollingWindow[float](20)
        self._prev_spy_close = None

        self.set_warm_up(260, Resolution.DAILY)

        self.long_targets = []
        self._last_rebal_ym = None
        self._needs_rebalance = False

        self.add_universe(self.select_fundamental)
        # Execute monthly rebalance 30 min after US market open (10:00 ET)
        self.schedule.on(
            self.date_rules.every_day(self.spy),
            self.time_rules.after_market_open(self.spy, 30),
            self.execute_rebalance,
        )

    def select_fundamental(self, fundamental: list[Fundamental]) -> list[Symbol]:
        if self.is_warming_up:
            return Universe.UNCHANGED

        ym = (self.time.year, self.time.month)
        if ym == self._last_rebal_ym:
            return Universe.UNCHANGED
        self._last_rebal_ym = ym

        filtered = [
            x for x in fundamental
            if x.has_fundamental_data
            and x.price >= 5.0
            and x.dollar_volume > 5_000_000
            and x.symbol != self.spy
        ]
        top_liquid = sorted(filtered, key=lambda x: x.dollar_volume, reverse=True)[:500]

        records = []
        for f in top_liquid:
            roe = f.operation_ratios.roe.value
            gm = f.operation_ratios.gross_margin.value
            de = f.operation_ratios.total_debt_equity_ratio.value
            if any(v is None or np.isnan(v) or np.isinf(v) for v in (roe, gm, de)):
                continue
            if de < 0 or de > 20:
                continue
            records.append((f.symbol, float(roe), float(gm), float(de)))

        if len(records) < 60:
            self.long_targets = []
            return []

        syms = [r[0] for r in records]
        hist = self.history(syms, 260, Resolution.DAILY)
        if hist.empty:
            self.long_targets = []
            return []

        closes = hist["close"].unstack(level=0)
        valid_rows = []
        for sym, roe, gm, de in records:
            if sym not in closes.columns:
                continue
            s = closes[sym].dropna()
            if len(s) < 252:
                continue
            # 12M - 1M momentum: return from t-252 to t-21
            p_old = float(s.iloc[-252])
            p_1m = float(s.iloc[-21])
            if p_old <= 0 or p_1m <= 0:
                continue
            mom_12_1 = (p_1m / p_old) - 1.0
            valid_rows.append((sym, roe, gm, -de, mom_12_1))

        if len(valid_rows) < 60:
            self.long_targets = []
            return []

        arr = np.array([[r[1], r[2], r[3], r[4]] for r in valid_rows], dtype=float)
        # Winsorize at 1%/99% and z-score each factor
        z_cols = []
        for j in range(4):
            col = arr[:, j]
            lo, hi = np.percentile(col, [1, 99])
            col = np.clip(col, lo, hi)
            std = np.std(col)
            z = (col - np.mean(col)) / std if std > 1e-9 else np.zeros_like(col)
            z_cols.append(z)

        quality_z = (z_cols[0] + z_cols[1] + z_cols[2]) / 3.0
        mom_z = z_cols[3]
        composite = 0.5 * quality_z + 0.5 * mom_z

        ranked = sorted(
            [(valid_rows[i][0], float(composite[i])) for i in range(len(valid_rows))],
            key=lambda x: x[1],
            reverse=True,
        )
        self.long_targets = [s for s, _ in ranked[:20]]
        self._needs_rebalance = True
        return self.long_targets

    def _is_stress_regime(self) -> bool:
        if not self.spy_sma200.is_ready or not self.spy_vol_window.is_ready:
            return False
        spy_px = self.securities[self.spy].price
        if spy_px < self.spy_sma200.current.value:
            return True
        cur_vol = self.spy_vol_window[0]
        med_vol = float(np.median([self.spy_vol_window[i] for i in range(self.spy_vol_window.count)]))
        return cur_vol > 1.5 * med_vol

    def on_data(self, data: Slice) -> None:
        # Update SPY 20d realized volatility sensor daily at close
        if self.spy in data.bars and data.bars[self.spy] is not None:
            px = float(data.bars[self.spy].close)
            if self._prev_spy_close is not None and self._prev_spy_close > 0:
                ret = (px / self._prev_spy_close) - 1.0
                self.spy_ret_window.add(ret)
                if self.spy_ret_window.is_ready:
                    vol20 = float(np.std([self.spy_ret_window[i] for i in range(20)])) * np.sqrt(252.0)
                    self.spy_vol_window.add(vol20)
            self._prev_spy_close = px

    def execute_rebalance(self) -> None:
        if self.is_warming_up or not self._needs_rebalance:
            return
        self._needs_rebalance = False

        stress = self._is_stress_regime()
        if stress:
            selected = self.long_targets[:10]
            long_gross = 0.25
        else:
            selected = self.long_targets[:20]
            long_gross = 0.98

        desired = {}
        if selected:
            w = long_gross / len(selected)
            for s in selected:
                desired[s] = w

        # Liquidate names not in new desired set first (never trade SPY)
        for kvp in self.portfolio:
            sym = kvp.key
            if sym == self.spy:
                continue
            if kvp.value.invested and sym not in desired:
                self.liquidate(sym)

        targets = [
            PortfolioTarget(sym, wt)
            for sym, wt in desired.items()
            if sym in self.securities and self.securities[sym].price > 0
        ]
        if targets:
            self.set_holdings(targets)
            if self.time.month == 1:
                self.log(
                    f"{self.time.date()} Rebalance: stress={stress}, "
                    f"targets={len(targets)}, gross={long_gross:.0%}, "
                    f"nav=${self.portfolio.total_portfolio_value:,.0f}"
                )
