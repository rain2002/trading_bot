from AlgorithmImports import *
import numpy as np


class USIBKRCashQualityMomentum(QCAlgorithm):
    """
    Protocol QC_US_LONG2: Staged-Settlement US Quality-Gated Momentum (IBKR Cash / RBI LRS)
    Protocol SHA-256: fd3985242f003ff66169e681f870a35ccc5c6522f8536eb8dda54b1e8d388646

    Rules (2010-01-01 to 2022-12-31, 2023+ sealed):
      - Zero ETFs traded. SPY is subscribed strictly as a macro trend sensor.
      - IBKR Cash Account (RBI LRS compliant): 0% margin, 0% leverage, 0% shorting.
      - Staged Settlement: sells execute first; buys wait until unsettled_cash <= $100.
      - Quality Gate: Top 500 liquid US common stocks (Price >= $10, DollarVol > $10M,
        MarketCap > $2B, ROE > 0, GrossMargin > 0, 0 <= Debt/Equity <= 3.0).
      - Rank: 50% (12M-1M Mom / Vol60) + 50% (6M-1M Mom / Vol60) Z-score.
      - Portfolio: Top 12 (8.17% each, 98% invested, 2% cash) with Top 25 hold buffer.
      - Daily Trend Guard: SPY < 200-SMA for 3 consecutive closes -> 100% USD Cash.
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

        # SPY strictly as macro trend sensor (never traded)
        self.spy = self.add_equity("SPY", Resolution.DAILY).symbol
        self.spy_sma200 = self.sma(self.spy, 200, Resolution.DAILY)

        self.set_warm_up(260, Resolution.DAILY)

        self.ranked_symbols = []
        self._last_rebal_ym = None
        self._rebal_pending = False
        self._risk_off = False
        self._below_sma_days = 0
        self._above_sma_days = 0

        self.add_universe(self.select_fundamental)
        # Check daily at 10:00 ET for staged sells, settled buys, or trend-guard exits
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
            and x.price >= 10.0
            and x.dollar_volume > 10_000_000
            and x.market_cap > 2_000_000_000
            and x.symbol != self.spy
        ]
        top_liquid = sorted(filtered, key=lambda x: x.dollar_volume, reverse=True)[:500]

        quality_syms = []
        for f in top_liquid:
            roe = f.operation_ratios.roe.value
            gm = f.operation_ratios.gross_margin.value
            de = f.operation_ratios.total_debt_equity_ratio.value
            if any(v is None or np.isnan(v) or np.isinf(v) for v in (roe, gm, de)):
                continue
            if roe <= 0 or gm <= 0 or de < 0 or de > 3.0:
                continue
            quality_syms.append(f.symbol)

        if len(quality_syms) < 30:
            self.ranked_symbols = []
            return []

        hist = self.history(quality_syms, 260, Resolution.DAILY)
        if hist.empty:
            self.ranked_symbols = []
            return []

        closes = hist["close"].unstack(level=0)
        valid_rows = []
        for sym in quality_syms:
            if sym not in closes.columns:
                continue
            s = closes[sym].dropna()
            if len(s) < 252:
                continue
            p_old = float(s.iloc[-252])
            p_6m = float(s.iloc[-126])
            p_1m = float(s.iloc[-21])
            if p_old <= 0 or p_6m <= 0 or p_1m <= 0:
                continue
            rets = s.iloc[-61:].pct_change().dropna()
            if len(rets) < 40:
                continue
            vol60 = float(np.std(rets)) * np.sqrt(252.0)
            if vol60 <= 1e-6:
                continue
            mom_12_1 = (p_1m / p_old) - 1.0
            mom_6_1 = (p_1m / p_6m) - 1.0
            valid_rows.append((sym, mom_12_1 / vol60, mom_6_1 / vol60))

        if len(valid_rows) < 25:
            self.ranked_symbols = []
            return []

        arr = np.array([[r[1], r[2]] for r in valid_rows], dtype=float)
        z_cols = []
        for j in range(2):
            col = arr[:, j]
            lo, hi = np.percentile(col, [1, 99])
            col = np.clip(col, lo, hi)
            std = np.std(col)
            z = (col - np.mean(col)) / std if std > 1e-9 else np.zeros_like(col)
            z_cols.append(z)

        composite = 0.5 * z_cols[0] + 0.5 * z_cols[1]
        ranked = sorted(
            [(valid_rows[i][0], float(composite[i])) for i in range(len(valid_rows))],
            key=lambda x: x[1],
            reverse=True,
        )
        self.ranked_symbols = [s for s, _ in ranked[:30]]
        self._rebal_pending = True

        held = [kvp.key for kvp in self.portfolio if kvp.key != self.spy and kvp.value.invested]
        return list(dict.fromkeys(self.ranked_symbols + held))

    def on_data(self, data: Slice) -> None:
        if self.is_warming_up or not self.spy_sma200.is_ready:
            return
        if self.spy in data.bars and data.bars[self.spy] is not None:
            px = float(data.bars[self.spy].close)
            sma = float(self.spy_sma200.current.value)
            if px < sma:
                self._below_sma_days += 1
                self._above_sma_days = 0
            else:
                self._above_sma_days += 1
                self._below_sma_days = 0

            if not self._risk_off and self._below_sma_days >= 3:
                self._risk_off = True
                self._rebal_pending = True
            elif self._risk_off and self._above_sma_days >= 3:
                self._risk_off = False
                self._rebal_pending = True

    def execute_rebalance(self) -> None:
        if self.is_warming_up:
            return

        # Daily Risk-OFF guard: move immediately to 100% USD Cash
        if self._risk_off:
            liquidated = False
            for kvp in self.portfolio:
                sym = kvp.key
                if sym == self.spy:
                    continue
                if kvp.value.invested:
                    self.liquidate(sym)
                    liquidated = True
            if liquidated:
                self.log(f"{self.time.date()} RISK-OFF: liquidated to 100% USD Cash")
            self._rebal_pending = False
            return

        if not self._rebal_pending or not self.ranked_symbols:
            return

        # Keep existing holdings still inside Top 25; fill remaining slots up to Top 12
        top25 = set(self.ranked_symbols[:25])
        held = [kvp.key for kvp in self.portfolio if kvp.key != self.spy and kvp.value.invested]
        kept = [s for s in held if s in top25]
        candidates = [s for s in self.ranked_symbols if s not in kept]
        selected = (kept + candidates)[:12]

        # Step 1: Liquidate exited stocks & trim overweight positions first, then let proceeds settle
        total_val = self.portfolio.total_portfolio_value
        if total_val <= 0:
            return
        target_w = 0.98 / len(selected)

        sold_any = False
        selected_set = set(selected)
        for sym in held:
            if sym not in selected_set:
                self.liquidate(sym)
                sold_any = True
            else:
                cur_w = self.portfolio[sym].holdings_value / total_val
                if cur_w > target_w + 0.02:
                    self.set_holdings(sym, target_w)
                    sold_any = True
        if sold_any:
            return

        # Step 2: Wait until cash from prior sells/trims has settled before buying
        if self.portfolio.unsettled_cash > 100:
            return

        # Step 3: Deploy settled cash into underweight/new positions
        targets = []
        for sym in selected:
            if sym not in self.securities or self.securities[sym].price <= 0:
                continue
            cur_w = self.portfolio[sym].holdings_value / total_val if sym in self.portfolio else 0.0
            if target_w - cur_w > 0.015:
                targets.append(PortfolioTarget(sym, target_w))

        if targets:
            self.set_holdings(targets)
            if self.time.month == 1:
                self.log(
                    f"{self.time.date()} Rebalance: selected={len(selected)}, "
                    f"orders={len(targets)}, nav=${total_val:,.0f}"
                )
        self._rebal_pending = False
