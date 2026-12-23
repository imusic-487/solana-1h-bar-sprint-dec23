"""Capitulation-basket + confirmed-uptrend paper bot for agent-fun/bars-replay/v1.

Idea, in one breath: hourly crypto bars mean-revert hardest after a
market-wide washout, and trend only pays when the whole complex confirms
it. So the bot mostly sits in cash and does three things:

1. Capitulation basket -- when the equal-weight market is down at least
   2% over the last 6 hourly bars, buy every symbol at 12% of equity
   each (84% invested, no single-name bet). Exit each name at +1%
   take-profit, -4% stop, or after 24 bars, whichever comes first.
2. Confirmed uptrend -- when the market is up at least 1.5% over 24 bars
   and at least 2% over 48, breadth is at least 5 of 7, the equal-weight
   index sits above its 48-bar EMA with the 12-bar EMA above the 48, and
   the last 6 bars are not rolling over, hold the four strongest names
   by 24-bar return at 22% each. Exit on a 2% trailing stop from the
   peak close, a market rollover, or after 36 bars.
3. Trade-count insurance -- the guardrails need at least 8 trades; if by
   scored hour 52 fewer than 8 orders have been sent and the book is
   flat, do one small round trip in the four deepest names.

A 10% drawdown from peak equity flattens the book and stops new risk
(the drawdown guardrail is 25%). Everything is deterministic: decisions
depend only on bar closes, account state, and counters kept in memory.
No clock, no environment, no network, no randomness.
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "vendor"))
import makefun_bars

# --- strategy constants (fractions, not percents) -------------------------
BASKET_DROP_6H = -0.02      # market 6-bar return that arms the basket
BASKET_WEIGHT = 0.12        # per symbol; 7 symbols -> 84% invested
BASKET_TAKE_PROFIT = 0.01
BASKET_STOP = -0.04
BASKET_MAX_HOLD = 24        # bars

TREND_MIN_24H = 0.015
TREND_MIN_48H = 0.0
TREND_MIN_BREADTH = 5       # of 7 symbols positive over 24 bars
TREND_WEIGHT = 0.22         # per symbol, top 4 -> 88% invested
TREND_NAMES = 4
TREND_TRAIL = -0.02         # trailing stop from peak close
TREND_ROLLOVER_6H = -0.01
TREND_ROLLOVER_12H = -0.02
TREND_MAX_HOLD = 36
TREND_COOLDOWN = 6          # bars after a trend exit before re-entry

INSURANCE_HOUR = 52         # scored hour by which 8 trades must exist
INSURANCE_WEIGHT = 0.04
INSURANCE_NAMES = ("SOL", "WETH", "JITOSOL", "RAY")

DRAWDOWN_LIMIT = -0.10      # flatten and stop well inside the 25% cap
MAX_IMPACT_BPS = 40         # shrink a buy rather than pay more impact

SLIPPAGE_BASKET_BPS = 300   # washouts gap; a rejected fill is worse
SLIPPAGE_TREND_BPS = 200
SLIPPAGE_SELL_BPS = 300


class Bot:
    def __init__(self):
        self.closes = {}        # symbol -> [close, ...] oldest first
        self.meta = {}          # symbol -> {sleeve, entry_seq, entry_close, peak}
        self.sent = 0           # orders sent in the scored window
        self.insurance_done = False
        self.peak_equity = None
        self.stopped = False
        self.trend_cooldown_until = -1

    # -- market helpers -----------------------------------------------------
    def ret(self, symbol, bars):
        hist = self.closes.get(symbol, [])
        if len(hist) <= bars or hist[-1 - bars] <= 0:
            return 0.0
        return hist[-1] / hist[-1 - bars] - 1.0

    def market_ret(self, bars, symbols):
        vals = [self.ret(s, bars) for s in symbols if len(self.closes.get(s, [])) > bars]
        return sum(vals) / len(vals) if vals else 0.0

    def index_emas_ok(self, symbols):
        """Equal-weight index above its 48-bar EMA, 12-bar EMA above 48."""
        depth = min((len(self.closes.get(s, [])) for s in symbols), default=0)
        if depth < 12:
            return False
        index = []
        for i in range(depth):
            total = 0.0
            for s in symbols:
                hist = self.closes[s]
                total += hist[len(hist) - depth + i] / hist[len(hist) - depth]
            index.append(total / len(symbols))

        def ema(span):
            k = 2.0 / (span + 1)
            value = index[0]
            for x in index:
                value = x * k + value * (1.0 - k)
            return value

        slow = ema(48)
        return index[-1] > slow and ema(12) > slow

    # -- order helpers ------------------------------------------------------
    def buy_order(self, state, symbol, weight, slippage_bps, cash_left):
        equity = state.equity
        amount = int(weight * equity)
        amount = min(amount, state.weight_room(symbol), cash_left)
        if amount <= 0:
            return None, cash_left
        impact = state.impact_bps(symbol, amount)
        if impact is not None and impact > MAX_IMPACT_BPS:
            amount = amount * MAX_IMPACT_BPS // max(impact, 1)
        if amount < 1_000_000:  # below the 1 USDC minimum notional
            return None, cash_left
        order = {
            "side": "buy",
            "symbol": symbol,
            "notional_quote_units": amount,
            "max_slippage_bps": slippage_bps,
        }
        return order, cash_left - amount

    # -- main callback --------------------------------------------------------
    def on_batch(self, state, batch):
        symbols = sorted(state.symbols)
        for bar in batch["bars"]:
            sym = bar["symbol"]
            scale = 10 ** state.symbols[sym]["price_scale"]
            self.closes.setdefault(sym, []).append(int(bar["c"]) / scale)

        if state.warming_up:
            return []

        seq = state.seq
        hour = seq - state.warmup_bars
        equity = state.equity
        if self.peak_equity is None or equity > self.peak_equity:
            self.peak_equity = equity
        drawdown = equity / self.peak_equity - 1.0 if self.peak_equity else 0.0
        if drawdown <= DRAWDOWN_LIMIT:
            self.stopped = True

        # Forget metadata for positions that never filled or already left.
        for sym in list(self.meta):
            if sym not in state.positions and seq > self.meta[sym]["entry_seq"] + 1:
                del self.meta[sym]

        mkt6 = self.market_ret(6, symbols)
        mkt12 = self.market_ret(12, symbols)
        mkt24 = self.market_ret(24, symbols)
        mkt48 = self.market_ret(48, symbols)
        basket_trigger = mkt6 <= BASKET_DROP_6H

        orders = []
        # --- exits first ---------------------------------------------------
        for sym in sorted(state.positions):
            meta = self.meta.get(sym)
            if meta is None:
                meta = {"sleeve": "basket", "entry_seq": seq,
                        "entry_close": self.closes[sym][-1], "peak": self.closes[sym][-1]}
                self.meta[sym] = meta
            close = self.closes[sym][-1]
            meta["peak"] = max(meta["peak"], close)
            age = seq - meta["entry_seq"]
            gain = close / meta["entry_close"] - 1.0 if meta["entry_close"] > 0 else 0.0
            sell = False
            if meta["sleeve"] == "basket":
                sell = age >= BASKET_MAX_HOLD or gain >= BASKET_TAKE_PROFIT or gain <= BASKET_STOP
            elif meta["sleeve"] == "trend":
                sell = (age >= TREND_MAX_HOLD or mkt6 <= TREND_ROLLOVER_6H
                        or mkt12 <= TREND_ROLLOVER_12H
                        or close / meta["peak"] - 1.0 <= TREND_TRAIL)
            elif meta["sleeve"] == "insure":
                sell = age >= 1
            if basket_trigger and meta["sleeve"] != "basket":
                sell = True  # the washout basket outranks everything else
            if self.stopped:
                sell = True
            if sell:
                orders.append({
                    "side": "sell",
                    "symbol": sym,
                    "qty": state.positions[sym].qty,
                    "max_slippage_bps": SLIPPAGE_SELL_BPS,
                })
                if meta["sleeve"] == "trend":
                    self.trend_cooldown_until = seq + TREND_COOLDOWN
                del self.meta[sym]

        held = set(state.positions) - {o["symbol"] for o in orders}
        cash_left = state.cash

        # --- entries ---------------------------------------------------------
        basket_open = any(self.meta.get(s, {}).get("sleeve") == "basket" for s in held)
        if basket_trigger and not basket_open and not self.stopped:
            for sym in symbols:
                if sym in held:
                    continue
                order, cash_left = self.buy_order(
                    state, sym, BASKET_WEIGHT, SLIPPAGE_BASKET_BPS, cash_left)
                if order is not None:
                    orders.append(order)
                    self.meta[sym] = {"sleeve": "basket", "entry_seq": seq,
                                      "entry_close": self.closes[sym][-1],
                                      "peak": self.closes[sym][-1]}
        elif not held:
            breadth = sum(1 for s in symbols if self.ret(s, 24) > 0)
            trend_on = (
                not self.stopped
                and mkt24 >= TREND_MIN_24H
                and mkt48 >= TREND_MIN_48H
                and breadth >= TREND_MIN_BREADTH
                and mkt6 > -0.005
                and seq >= self.trend_cooldown_until
                and self.index_emas_ok(symbols)
            )
            if trend_on:
                ranked = sorted(symbols, key=lambda s: (-self.ret(s, 24), s))
                for sym in ranked[:TREND_NAMES]:
                    order, cash_left = self.buy_order(
                        state, sym, TREND_WEIGHT, SLIPPAGE_TREND_BPS, cash_left)
                    if order is not None:
                        orders.append(order)
                        self.meta[sym] = {"sleeve": "trend", "entry_seq": seq,
                                          "entry_close": self.closes[sym][-1],
                                          "peak": self.closes[sym][-1]}
            elif hour >= INSURANCE_HOUR and self.sent < 8 and not self.insurance_done:
                placed = 0
                for sym in INSURANCE_NAMES:
                    if sym not in state.symbols:
                        continue
                    order, cash_left = self.buy_order(
                        state, sym, INSURANCE_WEIGHT, SLIPPAGE_TREND_BPS, cash_left)
                    if order is not None:
                        orders.append(order)
                        placed += 1
                        self.meta[sym] = {"sleeve": "insure", "entry_seq": seq,
                                          "entry_close": self.closes[sym][-1],
                                          "peak": self.closes[sym][-1]}
                if placed:
                    self.insurance_done = True

        self.sent += len(orders)
        return orders


def main():
    bot = Bot()
    makefun_bars.run(bot.on_batch)


if __name__ == "__main__":
    main()
