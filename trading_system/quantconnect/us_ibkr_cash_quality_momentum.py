from collections import deque
from AlgorithmImports import *
import numpy as np


class USIBKRCashQualityMomentum(QCAlgorithm):
    """
    Protocol QC_US_LONG5: Pure PEAD Earnings Drift (SUE) + Raised Risk Ceiling (IBKR Cash / RBI LRS)
    Protocol SHA-256: e8f726e3de46f2271034efded7efcae6b0b9ae58eb5bd940790b88a210764787

    Rules (2010-01-01 to 2022-12-31, 2023+ sealed):
      - Zero ETFs traded. SPY is subscribed strictly as a crisis tail-risk sensor.
      - IBKR Cash Account (RBI LRS compliant): 0% margin, 0% leverage, 0% shorting.
      - 5% free portfolio cash buffer + 94% max equity; staged T+1/T+2 cash settlement.
      - Universe: Top 800 liquid US common stocks (Price >= $5, DollarVol > $5M, MarketCap > $1B).
      - Pure PEAD SUE Engine (no momentum blend): Rolling quarterly BasicEPS.ThreeMonths
        (>= 9 quarters), SUE = (EPS_q - EPS_{q-4}) / std(YoY_changes).
      - Monthly Rebalance (5th trading day): Top 12 with SUE >= 2.5 (fallback: top 12 SUE > 0),
        equal-weighted, with Top 25 hold buffer.
      - Crisis-Only Tail Guard: Stay 94% invested unless SPY < 200-SMA * 0.95 for 5 consecutive
        closes (cut to 50%); return to 94% once SPY >= 200-SMA for 3 consecutive closes.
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

        # SPY strictly as crisis tail-risk sensor (never traded)
        self.spy = self.add_equity("SPY", Resolution.DAILY).symbol
        self.spy_sma200 = self.sma(self.spy, 200, Resolution.DAILY)

        # 800-day warm-up builds ~12 quarters of BasicEPS before 2010-01-01
        self.set_warm_up(800, Resolution.DAILY)

        self.eps_history = {}
        self._last_eps_scan = None
        self.ranked_symbols = []
        self._last_rebal_ym = None
        self._cur_ym = None
        self._td_in_month = 0
        self._rebal_pending = False
        self._target_gross = 0.94
        self._crisis_days = 0
        self._recover_days = 0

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
            and x.price >= 5.0
            and x.dollar_volume > 5_000_000
            and x.market_cap > 1_000_000_000
            and x.symbol != self.spy
        ]
        top_liquid = sorted(filtered, key=lambda x: x.dollar_volume, reverse=True)[:800]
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
        ym = (self.time.year, self.time.month)
        if ym != self._cur_ym:
            self._cur_ym = ym
            self._td_in_month = 1
        else:
            self._td_in_month += 1

        if self._last_eps_scan is None or (self.time - self._last_eps_scan).days >= 14:
            top_liquid = self._update_eps_history(fundamental)
            self._last_eps_scan = self.time
        else:
            top_liquid = None

        if self.is_warming_up:
            return Universe.UNCHANGED

        # Rebalance on the 5th trading day of each month
        if self._td_in_month < 5 or ym == self._last_rebal_ym:
            return Universe.UNCHANGED
        self._last_rebal_ym = ym

        if top_liquid is None:
            top_liquid = self._update_eps_history(fundamental)
            self._last_eps_scan = self.time

        sue_rows = []
        for f in top_liquid:
            sue = self._compute_sue(f.symbol)
            if sue is not None and sue > 0:
                sue_rows.append((f.symbol, sue))

        if len(sue_rows) < 10:
            self.ranked_symbols = []
            return []

        sue_rows.sort(key=lambda x: x[1], reverse=True)
        strong = [s for s, v in sue_rows if v >= 2.5]
        ordered = strong if len(strong) >= 12 else [s for s, _ in sue_rows]
        self.ranked_symbols = ordered[:30]
        self._rebal_pending = True

        held = [kvp.key for kvp in self.portfolio if kvp.key != self.spy and kvp.value.invested]
        return list(dict.fromkeys(self.ranked_symbols + held))

    def on_data(self, data: Slice) -> None:
        if self.is_warming_up or not self.spy_sma200.is_ready:
            return
        if self.spy in data.bars and data.bars[self.spy] is not None:
            px = float(data.bars[self.spy].close)
            sma200 = float(self.spy_sma200.current.value)

            if px < sma200 * 0.95:
                self._crisis_days += 1
                self._recover_days = 0
            elif px >= sma200:
                self._recover_days += 1
                self._crisis_days = 0
            else:
                self._crisis_days = 0

            new_gross = self._target_gross
            if self._crisis_days >= 5:
                new_gross = 0.50
            elif self._recover_days >= 3:
                new_gross = 0.94

            if abs(new_gross - self._target_gross) > 1e-6:
                self._target_gross = new_gross
                self._rebal_pending = True

    def execute_rebalance(self) -> None:
        if self.is_warming_up or not self._rebal_pending or not self.ranked_symbols:
            return

        held = [kvp.key for kvp in self.portfolio if kvp.key != self.spy and kvp.value.invested]
        top25 = set(self.ranked_symbols[:25])
        kept = [s for s in held if s in top25]
        candidates = [s for s in self.ranked_symbols if s not in kept]
        selected = (kept + candidates)[:12]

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
