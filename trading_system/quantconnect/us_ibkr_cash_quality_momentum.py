from collections import deque
from AlgorithmImports import *
import numpy as np


class USIBKRCashQualityMomentum(QCAlgorithm):
    """
    Protocol QC_US_LONG4: Hybrid PEAD Earnings Drift + Quality-Momentum (IBKR Cash / RBI LRS)
    Protocol SHA-256: 64e8c3b10113cb0ca691a10cc7d9c49d662274204ad0f2c18d521a71730072df

    Rules (2010-01-01 to 2022-12-31, 2023+ sealed):
      - Zero ETFs traded. SPY is subscribed strictly as a macro trend sensor.
      - IBKR Cash Account (RBI LRS compliant): 0% margin, 0% leverage, 0% shorting.
      - 5% free portfolio cash buffer + 94% max equity; staged T+1/T+2 cash settlement.
      - Quality Gate: Top 500 liquid US common stocks (Price >= $10, DollarVol > $10M,
        MarketCap > $5B, ROE > 0, GrossMargin > 0, 0 <= D/E <= 3.0).
      - Hybrid Alpha: 50% PEAD SUE (BasicEPS 3M YoY surprise / 8Q+ std) + 50% Risk-Adj Momentum.
      - Portfolio: Equal-weight Top 15 (Top 25 hold buffer; no daily stock stops, no inv-vol drag).
      - Asymmetric Macro Guard:
          * SPY < 200-SMA (3d) -> 0% Cash, UNLESS SPY >= 50-SMA & 20d return > +4% (50% Recovery).
          * SPY >= 200-SMA (3d) -> 94% Risk-ON.
    """

    def initialize(self) -> None:
        self.set_start_date(2010, 1, 1)
        self.set_end_date(2022, 12, 31)
        self.set_cash(100000)

        # Interactive Brokers Cash account (no margin, no shorting — RBI LRS compliant)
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

        # SPY strictly as macro trend sensor (never traded)
        self.spy = self.add_equity("SPY", Resolution.DAILY).symbol
        self.spy_sma200 = self.sma(self.spy, 200, Resolution.DAILY)
        self.spy_sma50 = self.sma(self.spy, 50, Resolution.DAILY)
        self.spy_roc20 = self.roc(self.spy, 20, Resolution.DAILY)

        # 800-day warm-up builds ~12 quarters of BasicEPS before 2010-01-01
        self.set_warm_up(800, Resolution.DAILY)

        self.eps_history = {}
        self._last_eps_scan = None
        self.ranked_symbols = []
        self._last_rebal_ym = None
        self._rebal_pending = False
        self._target_gross = 0.94
        self._below_sma_days = 0
        self._above_sma_days = 0

        self.add_universe(self.select_fundamental)
        self.schedule.on(
            self.date_rules.every_day(self.spy),
            self.time_rules.after_market_open(self.spy, 30),
            self.execute_rebalance,
        )

    def _update_eps_history(self, fundamental: list[Fundamental]) -> list[Fundamental]:
        filtered = [
            x for x in fundamental
            if x.has_fundamental_data
            and x.price >= 10.0
            and x.dollar_volume > 10_000_000
            and x.market_cap > 5_000_000_000
            and x.symbol != self.spy
        ]
        top_liquid = sorted(filtered, key=lambda x: x.dollar_volume, reverse=True)[:500]
        for f in top_liquid:
            eps = f.earning_reports.basic_eps.three_months
            if eps is None or np.isnan(eps) or np.isinf(eps) or eps == 0:
                continue
            eps_val = float(eps)
            q = self.eps_history.setdefault(f.symbol, deque(maxlen=12))
            if not q or abs(q[-1] - eps_val) > 1e-6:
                q.append(eps_val)
        return top_liquid

    def _compute_sue(self, sym: Symbol):
        q = self.eps_history.get(sym)
        if q is None or len(q) < 9:
            return None
        hist_list = list(q)
        changes = [hist_list[i + 4] - hist_list[i] for i in range(len(hist_list) - 4)]
        if len(changes) < 4:
            return None
        std_dev = float(np.std(changes))
        if std_dev <= 1e-6:
            return None
        return float((hist_list[-1] - hist_list[-5]) / std_dev)

    def select_fundamental(self, fundamental: list[Fundamental]) -> list[Symbol]:
        if self._last_eps_scan is None or (self.time - self._last_eps_scan).days >= 14:
            top_liquid = self._update_eps_history(fundamental)
            self._last_eps_scan = self.time
        else:
            top_liquid = None

        if self.is_warming_up:
            return Universe.UNCHANGED

        ym = (self.time.year, self.time.month)
        if ym == self._last_rebal_ym:
            return Universe.UNCHANGED
        self._last_rebal_ym = ym

        if top_liquid is None:
            top_liquid = self._update_eps_history(fundamental)
            self._last_eps_scan = self.time

        sue_by_sym = {}
        for f in top_liquid:
            roe = f.operation_ratios.roe.value
            gm = f.operation_ratios.gross_margin.value
            de = f.operation_ratios.total_debt_equity_ratio.value
            if any(v is None or np.isnan(v) or np.isinf(v) for v in (roe, gm, de)):
                continue
            if roe <= 0 or gm <= 0 or de < 0 or de > 3.0:
                continue
            sue = self._compute_sue(f.symbol)
            if sue is not None:
                sue_by_sym[f.symbol] = sue

        if len(sue_by_sym) < 25:
            self.ranked_symbols = []
            return []

        syms = list(sue_by_sym.keys())
        hist = self.history(syms, 260, Resolution.DAILY)
        if hist.empty or "close" not in hist.columns:
            self.ranked_symbols = []
            return []

        closes = hist["close"].unstack(level=0)
        valid_rows = []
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
            rets = s.iloc[-61:].pct_change().dropna()
            if len(rets) < 40:
                continue
            vol60 = float(np.std(rets)) * np.sqrt(252.0)
            if vol60 <= 1e-6:
                continue
            mom_12_1 = (p_1m / p_old) - 1.0
            mom_6_1 = (p_1m / p_6m) - 1.0
            mom_raw = 0.5 * (mom_12_1 / vol60) + 0.5 * (mom_6_1 / vol60)
            valid_rows.append((sym, sue_by_sym[sym], mom_raw))

        if len(valid_rows) < 15:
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

            new_gross = self._target_gross
            if self._below_sma_days >= 3:
                new_gross = 0.50 if (px >= sma50 and roc20 > 0.04) else 0.0
            elif self._above_sma_days >= 3:
                new_gross = 0.94

            if abs(new_gross - self._target_gross) > 1e-6:
                self._target_gross = new_gross
                self._rebal_pending = True

    def execute_rebalance(self) -> None:
        if self.is_warming_up:
            return

        held = [kvp.key for kvp in self.portfolio if kvp.key != self.spy and kvp.value.invested]

        # Daily Risk-OFF guard: move immediately to 100% USD Cash
        if self._target_gross <= 0.0:
            if held:
                for sym in held:
                    self.liquidate(sym)
                self.log(f"{self.time.date()} RISK-OFF: liquidated {len(held)} positions to 100% USD Cash")
            self._rebal_pending = False
            return

        if not self._rebal_pending or not self.ranked_symbols:
            return

        top25 = set(self.ranked_symbols[:25])
        kept = [s for s in held if s in top25]
        candidates = [s for s in self.ranked_symbols if s not in kept]
        selected = (kept + candidates)[:15]

        total_val = self.portfolio.total_portfolio_value
        if total_val <= 0 or not selected:
            return
        target_w = self._target_gross / len(selected)

        # Step 1: Liquidate exited stocks & trim overweight positions first, then let proceeds settle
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

        # Step 2: Wait until cash from prior sells/trims has settled before buying
        if self.portfolio.unsettled_cash > 100:
            return

        # Step 3: Deploy settled cash into underweight/new positions (never exceed settled cash - 5.5% buffer)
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
                self.log(
                    f"{self.time.date()} Rebalance: gross={self._target_gross:.0%}, "
                    f"selected={len(selected)}, orders={len(targets)}, nav=${total_val:,.0f}"
                )
        self._rebal_pending = False
