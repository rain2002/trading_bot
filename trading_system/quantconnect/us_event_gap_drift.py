from collections import deque
from AlgorithmImports import *
import numpy as np


class USEventGapDrift(QCAlgorithm):
    """
    Protocol QC_US_EVENT1: Price-Reaction Earnings/Catalyst Drift (IBKR Cash / RBI LRS)
    Protocol SHA-256: 803c4f7d5c0d17c07140ee24e394e1428e06415d23d901fd9e692de6844d463f

    Rules (2010-01-01 to 2022-12-31, 2023+ sealed):
      - Zero ETFs traded. SPY is read-only macro entry gate.
      - IBKR Cash Account (RBI LRS compliant): 0% margin, 0% leverage, 0% shorting.
      - Universe: Top 800 liquid US common stocks (Price >= $10, DollarVol > $10M, MarketCap > $1B, ROE > 0).
      - Event Entry: Gap >= +3%, Surge >= +6%, Close in top 35% of range, Vol >= 2.5x 20d avg,
        Close >= 90% of 252d High.
      - Portfolio: Max 10 equal-weight slots (9.4% each, 6% cash buffer); hold 30 trading days,
        -10% hard stop, or Close < 50-SMA after day 5.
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

        self._last_univ_ym = None
        self.bars_window = {}      # sym -> deque of (o, h, l, c, v)
        self.entry_info = {}       # sym -> {"entry_price": float, "days": int}
        self.daily_candidates = [] # ranked [(sym, score)] from latest completed close

        self.add_universe(self.select_fundamental)
        self.schedule.on(
            self.date_rules.every_day(self.spy),
            self.time_rules.after_market_open(self.spy, 30),
            self.daily_trade_cycle,
        )

    def select_fundamental(self, fundamental: list[Fundamental]) -> list[Symbol]:
        if self.is_warming_up:
            return Universe.UNCHANGED

        ym = (self.time.year, self.time.month)
        if ym == self._last_univ_ym:
            return Universe.UNCHANGED
        self._last_univ_ym = ym

        filtered = []
        for f in fundamental:
            if not f.has_fundamental_data or f.symbol == self.spy:
                continue
            if f.price < 10.0 or f.dollar_volume <= 10_000_000 or f.market_cap <= 1_000_000_000:
                continue
            roe = f.operation_ratios.roe.value
            if roe is None or np.isnan(roe) or np.isinf(roe) or roe <= 0:
                continue
            filtered.append(f)

        top_liquid = sorted(filtered, key=lambda x: x.dollar_volume, reverse=True)[:800]
        selected = [f.symbol for f in top_liquid]
        held = [kvp.key for kvp in self.portfolio if kvp.key != self.spy and kvp.value.invested]
        return list(dict.fromkeys(selected + held))

    def on_securities_changed(self, changes: SecurityChanges) -> None:
        to_seed = [sec.symbol for sec in changes.added_securities if sec.symbol != self.spy and sec.symbol not in self.bars_window]
        if to_seed and not self.is_warming_up:
            hist = self.history(to_seed, 255, Resolution.DAILY)
            if not hist.empty and "close" in hist.columns:
                for sym in to_seed:
                    if sym in hist.index.get_level_values(0):
                        df = hist.loc[sym].dropna()
                        q = deque(maxlen=252)
                        for _, row in df.iterrows():
                            q.append((float(row["open"]), float(row["high"]), float(row["low"]), float(row["close"]), float(row["volume"])))
                        self.bars_window[sym] = q

        for sec in changes.removed_securities:
            sym = sec.symbol
            if sym not in self.portfolio or not self.portfolio[sym].invested:
                self.bars_window.pop(sym, None)

    def on_data(self, data: Slice) -> None:
        candidates = []
        for sym, bar in data.bars.items():
            if sym == self.spy or bar is None:
                continue
            q = self.bars_window.setdefault(sym, deque(maxlen=252))
            q.append((float(bar.open), float(bar.high), float(bar.low), float(bar.close), float(bar.volume)))

            if self.is_warming_up or len(q) < 252:
                continue

            prev_c = q[-2][3]
            o, h, l, c, v = q[-1]
            if prev_c <= 0 or h <= l:
                continue

            gap_pct = (o / prev_c) - 1.0
            ret_pct = (c / prev_c) - 1.0
            close_pos = (c - l) / (h - l)
            if gap_pct < 0.03 or ret_pct < 0.06 or close_pos < 0.65:
                continue

            avg_vol20 = float(np.mean([q[i][4] for i in range(-21, -1)]))
            if avg_vol20 <= 0:
                continue
            vol_ratio = v / avg_vol20
            if vol_ratio < 2.5:
                continue

            high_252 = max(q[i][1] for i in range(len(q)))
            if high_252 <= 0 or c < 0.90 * high_252:
                continue

            candidates.append((sym, vol_ratio * ret_pct))

        candidates.sort(key=lambda x: x[1], reverse=True)
        self.daily_candidates = candidates

    def _macro_allows_entries(self) -> bool:
        if not (self.spy_sma200.is_ready and self.spy_sma50.is_ready and self.spy_roc20.is_ready):
            return False
        px = float(self.securities[self.spy].price)
        sma200 = float(self.spy_sma200.current.value)
        sma50 = float(self.spy_sma50.current.value)
        roc20 = float(self.spy_roc20.current.value)
        return px >= sma200 or (px >= sma50 and roc20 > 0.04)

    def daily_trade_cycle(self) -> None:
        if self.is_warming_up:
            return

        held = [kvp.key for kvp in self.portfolio if kvp.key != self.spy and kvp.value.invested]

        # Step 1: Check exits on held positions first
        sold_any = False
        for sym in held:
            info = self.entry_info.setdefault(sym, {"entry_price": float(self.portfolio[sym].average_price), "days": 0})
            info["days"] += 1
            q = self.bars_window.get(sym)
            px = float(self.securities[sym].price)
            if px <= 0:
                continue

            hit_time = info["days"] >= 30
            hit_stop = info["entry_price"] > 0 and (px / info["entry_price"] - 1.0) <= -0.10
            hit_sma50 = False
            if info["days"] >= 5 and q is not None and len(q) >= 50:
                sma50 = float(np.mean([q[i][3] for i in range(-50, 0)]))
                hit_sma50 = q[-1][3] < sma50

            if hit_time or hit_stop or hit_sma50:
                self.liquidate(sym)
                self.entry_info.pop(sym, None)
                sold_any = True

        if sold_any or self.portfolio.unsettled_cash > 100:
            return

        # Step 2: Open new catalyst entries if macro allows and slots are open
        if not self._macro_allows_entries() or not self.daily_candidates:
            return

        held_set = set(held)
        open_slots = 10 - len(held_set)
        if open_slots <= 0:
            return

        total_val = float(self.portfolio.total_portfolio_value)
        if total_val <= 0:
            return
        avail_cash = max(0.0, float(self.portfolio.cash) - 0.055 * total_val)
        slot_dollars = min(0.094 * total_val, avail_cash / open_slots if open_slots > 0 else 0.0)
        if slot_dollars < 500:
            return

        bought = 0
        for sym, _ in self.daily_candidates:
            if bought >= open_slots:
                break
            if sym in held_set or sym not in self.securities:
                continue
            px = float(self.securities[sym].price)
            if px <= 0:
                continue
            qty = int(slot_dollars // px)
            if qty <= 0:
                continue
            self.market_order(sym, qty)
            self.entry_info[sym] = {"entry_price": px, "days": 0}
            bought += 1
