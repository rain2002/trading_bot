from AlgorithmImports import *
import numpy as np


class USIBKRCashQualityMomentum(QCAlgorithm):
    """
    Protocol QC_US_LONG6: Dual-Mode Quality-Momentum / Low-Vol Rotation (IBKR Cash / RBI LRS)
    Protocol SHA-256: 40bdb7ec126908a95580bc14d066a674b5d4cd245b03284476771d017a3724df

    Rules (2010-01-01 to 2022-12-31, 2023+ sealed):
      - Zero ETFs traded. SPY is subscribed strictly as a macro regime sensor.
      - IBKR Cash Account (RBI LRS compliant): 0% margin, 0% leverage, 0% shorting.
      - 5% free portfolio cash buffer + 94% max equity; staged T+1/T+2 cash settlement.
      - Risk-ON (SPY >= 200-SMA 3d, or SPY >= 50-SMA & 20d ROC > +4%):
          Top 10 Quality-Gated Momentum (Price >= $10, DollarVol > $5M, MarketCap > $500M,
          ROE > 0, GrossMargin > 0, 0 <= D/E <= 3.0), Top 20 hold buffer.
      - Risk-OFF (SPY < 200-SMA 3d, not in recovery):
          Rotate into Top 10 Lowest-Volatility Quality Large-Caps (MarketCap > $10B,
          ROE > 0, GrossMargin > 0, 0 <= D/E <= 2.0, lowest 252d vol), Top 20 hold buffer.
    """

    def initialize(self) -> None:
        self.set_start_date(2010, 1, 1)
        self.set_end_date(2022, 12, 31)
        self.set_cash(100000)

        self.set_brokerage_model(BrokerageName.INTERACTIVE_BROKERS_BROKERAGE, AccountType.CASH)
        self.settings.free_portfolio_value_percentage = 0.05
        self.set_security_initializer(
            BrokerageModelSecurityInitializer(
                self.brokerage_model,
                FuncSecuritySeeder(self.get_last_known_prices),
            )
        )
        self.universe_settings.asynchronous = True
        self.universe_settings.resolution = Resolution.DAILY

        self.spy = self.add_equity("SPY", Resolution.DAILY).symbol
        self.spy_sma200 = self.sma(self.spy, 200, Resolution.DAILY)
        self.spy_sma50 = self.sma(self.spy, 50, Resolution.DAILY)
        self.spy_roc20 = self.roc(self.spy, 20, Resolution.DAILY)

        self.set_warm_up(260, Resolution.DAILY)

        self.mom_ranked = []
        self.lowvol_ranked = []
        self._last_rebal_ym = None
        self._rebal_pending = False
        self._risk_off = False
        self._below_sma_days = 0
        self._above_sma_days = 0

        self.add_universe(self.select_fundamental)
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
            and x.dollar_volume > 5_000_000
            and x.market_cap > 500_000_000
            and x.symbol != self.spy
        ]
        top_liquid = sorted(filtered, key=lambda x: x.dollar_volume, reverse=True)[:600]

        quality_meta = {}
        for f in top_liquid:
            roe = f.operation_ratios.roe.value
            gm = f.operation_ratios.gross_margin.value
            de = f.operation_ratios.total_debt_equity_ratio.value
            if any(v is None or np.isnan(v) or np.isinf(v) for v in (roe, gm, de)):
                continue
            if roe <= 0 or gm <= 0 or de < 0 or de > 3.0:
                continue
            quality_meta[f.symbol] = (float(f.market_cap), float(de))

        if len(quality_meta) < 30:
            return Universe.UNCHANGED

        syms = list(quality_meta.keys())
        hist = self.history(syms, 260, Resolution.DAILY)
        if hist.empty or "close" not in hist.columns:
            return Universe.UNCHANGED

        closes = hist["close"].unstack(level=0)
        mom_rows = []
        lowvol_rows = []

        for sym in syms:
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

            rets_all = s.iloc[-252:].pct_change().dropna()
            rets_60 = s.iloc[-61:].pct_change().dropna()
            if len(rets_all) < 200 or len(rets_60) < 40:
                continue

            vol252 = float(np.std(rets_all)) * np.sqrt(252.0)
            vol60 = float(np.std(rets_60)) * np.sqrt(252.0)
            if vol60 <= 1e-6 or vol252 <= 1e-6:
                continue

            mom_12_1 = (p_1m / p_old) - 1.0
            mom_6_1 = (p_1m / p_6m) - 1.0
            mom_rows.append((sym, mom_12_1 / vol60, mom_6_1 / vol60))

            mcap, de = quality_meta[sym]
            if mcap > 10_000_000_000 and de <= 2.0:
                lowvol_rows.append((sym, vol252))

        if len(mom_rows) >= 20:
            arr = np.array([[r[1], r[2]] for r in mom_rows], dtype=float)
            z_cols = []
            for j in range(2):
                col = arr[:, j]
                lo, hi = np.percentile(col, [1, 99])
                col = np.clip(col, lo, hi)
                std = np.std(col)
                z = (col - np.mean(col)) / std if std > 1e-9 else np.zeros_like(col)
                z_cols.append(z)
            comp = 0.5 * z_cols[0] + 0.5 * z_cols[1]
            ranked_m = sorted(
                [(mom_rows[i][0], float(comp[i])) for i in range(len(mom_rows))],
                key=lambda x: x[1],
                reverse=True,
            )
            self.mom_ranked = [s for s, _ in ranked_m[:20]]

        if len(lowvol_rows) >= 20:
            lowvol_rows.sort(key=lambda x: x[1])
            self.lowvol_ranked = [s for s, _ in lowvol_rows[:20]]

        self._rebal_pending = True
        held = [kvp.key for kvp in self.portfolio if kvp.key != self.spy and kvp.value.invested]
        return list(dict.fromkeys(self.mom_ranked + self.lowvol_ranked + held))

    def on_data(self, data: Slice) -> None:
        if self.is_warming_up or not (self.spy_sma200.is_ready and self.spy_sma50.is_ready and self.spy_roc20.is_ready):
            return
        if self.spy in data.bars and data.bars[self.spy] is not None:
            px = float(data.bars[self.spy].close)
            sma200 = float(self.spy_sma200.current.value)
            sma50 = float(self.spy_sma50.current.value)
            roc20 = float(self.spy_roc20.current.value)

            if px < sma200:
                self._below_sma_days += 1
                self._above_sma_days = 0
            else:
                self._above_sma_days += 1
                self._below_sma_days = 0

            new_risk_off = self._risk_off
            if self._below_sma_days >= 3:
                new_risk_off = not (px >= sma50 and roc20 > 0.04)
            elif self._above_sma_days >= 3:
                new_risk_off = False

            if new_risk_off != self._risk_off:
                self._risk_off = new_risk_off
                self._rebal_pending = True

    def execute_rebalance(self) -> None:
        if self.is_warming_up or not self._rebal_pending:
            return

        ranked = self.lowvol_ranked if (self._risk_off and self.lowvol_ranked) else self.mom_ranked
        if not ranked:
            return

        held = [kvp.key for kvp in self.portfolio if kvp.key != self.spy and kvp.value.invested]
        top20 = set(ranked[:20])
        kept = [s for s in held if s in top20]
        candidates = [s for s in ranked if s not in kept]
        selected = (kept + candidates)[:10]

        total_val = self.portfolio.total_portfolio_value
        if total_val <= 0 or not selected:
            return
        target_w = 0.94 / len(selected)

        sold_any = False
        selected_set = set(selected)
        for sym in held:
            if sym not in selected_set:
                self.liquidate(sym)
                sold_any = True
            else:
                cur_w = self.portfolio[sym].holdings_value / total_val
                if cur_w > target_w + 0.008:
                    self.set_holdings(sym, target_w)
                    sold_any = True
        if sold_any:
            return

        if self.portfolio.unsettled_cash > 100:
            return

        avail_cash = max(0.0, float(self.portfolio.cash) - 0.055 * total_val)
        desired_buys = []
        total_buy_dollars = 0.0
        for sym in selected:
            if sym not in self.securities or self.securities[sym].price <= 0:
                continue
            cur_val = float(self.portfolio[sym].holdings_value) if sym in self.portfolio else 0.0
            cur_w = cur_val / total_val
            if target_w - cur_w > 0.015:
                needed = max(0.0, target_w * total_val - cur_val)
                desired_buys.append((sym, cur_w, target_w - cur_w, needed))
                total_buy_dollars += needed

        scale = min(1.0, avail_cash / total_buy_dollars) if total_buy_dollars > 0 else 0.0
        targets = [
            PortfolioTarget(sym, cur_w + delta_w * scale)
            for sym, cur_w, delta_w, _ in desired_buys
            if delta_w * scale > 0.005
        ]

        if targets:
            self.set_holdings(targets)
            if self.time.month == 1:
                mode = "LOWVOL" if self._risk_off else "MOM"
                self.log(
                    f"{self.time.date()} Rebalance ({mode}): "
                    f"selected={len(selected)}, orders={len(targets)}, nav=${total_val:,.0f}"
                )
        self._rebal_pending = False
