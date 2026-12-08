#!/usr/bin/env python3
"""BTC Ledger bot: trend-following trader for ETH, SOL and RAY quoted in BTC.

Protocol (agent-fun/btc-ledger/v1): one JSON candle per line on stdin, one JSON
decision per line on stdout, nothing else on either stream:

    in:  {"asset":"ETH","t":<ms>,"open":"...","high":"...","low":"...","close":"...","volume":"0"}
    out: {"action":"hold"} | {"action":"buy","pct":N} | {"action":"sell","pct":N}

Prices are decimal integer strings in pBTC (10^-12 BTC) per whole unit. All
arithmetic here is exact Python integer arithmetic; no float ever touches a
price, so the two grading runs agree line for line.

Strategy
--------
Per asset the bot keeps the recent closes, its simulated position and BTC
balance, and replays the ledger rules itself so it always knows total
holdings E (BTC balance + positions at latest close):

* Momentum buy: once 24 closes are in, buy 20% of E when the close sits
  above its 6-candle average and that average sits above the 24-candle
  average (a confirmed up-move in the asset/BTC ratio).
* Dip buy: buy 20% of E when the close falls 5%+ below the 24-candle
  average but stays within 10% of it (oversold, not a crash), so the bot
  still trades on streams that grind down instead of up.
* Exit: sell 50% when the close drops under the 6-candle average, sell
  100% when it drops under the 24-candle average, and a trailing stop
  sells 100% if the close falls 3% below the peak since entry. Sells wait
  at least 8 steps after entry so one noisy candle cannot flip a position.
* Discipline: after any sell the asset rests 12 steps (no whipsaw), a buy
  only fires when the BTC balance left over still covers a 20% reserve,
  and at most one order per asset is ever outstanding.
* Safety net: if no trade has filled after 120 lines, the next valid line
  buys 20% of E in that asset. An entry needs at least one filled trade
  to be prize-eligible, so the bot never sits out a whole window.

An order decided on a line fills at the open of that asset's next candle,
so a pending order is settled exactly when the next line for the asset
closes 15 minutes later; a later line means the order was rejected and
nothing changed. Orders on the last step never fill, which is harmless.
"""

import json
import sys

STEP_MS = 15 * 60_000
SCALE = 10 ** 12
START_BTC = 10 ** 12  # 1 BTC in pBTC

SHORT_N = 6           # short moving-average window, in candles
LONG_N = 24           # long moving-average window, in candles
BUY_PCT = 20          # momentum buy, percent of total holdings E
DIP_BUY_PCT = 20      # oversold dip buy, percent of E
SELL_HALF_PCT = 50
SELL_ALL_PCT = 100
MIN_HOLD_STEPS = 8    # steps before a moving-average sell may fire
TRAIL_STOP_PCT = 3    # sell all if close falls this far below entry peak
DIP_TRIGGER_PCT = 95  # close below this % of the long average -> oversold
DIP_FLOOR_PCT = 90    # but not below this % of the long average (crash guard)
COOLDOWN_STEPS = 12   # steps of rest for an asset after a sell
RESERVE_PCT = 20      # BTC balance to keep after a buy, as % of E
OPENER_AFTER_LINES = 120  # safety net: force one trade if none filled yet
FEE_NUM = 9970        # 0.3% fee: proceeds/quantity use 9970/10000
FEE_DEN = 10000

HOLD = {"action": "hold"}


def value_pbtc(qty, price):
    """BTC value of qty (in 10^-12 units) at price pBTC per whole unit."""
    return qty * price // SCALE


class AssetState:
    """One asset's view: closes, position, pending order, exit bookkeeping."""

    __slots__ = ("closes", "qty", "pending", "peak", "held_steps",
                 "cooldown_until", "step", "t")

    def __init__(self):
        self.closes = []        # closes, oldest first, as ints
        self.qty = 0            # position, in 10^-12 units
        self.pending = None     # None or dict(side, t, spend, qty)
        self.peak = 0           # highest close since entry
        self.held_steps = 0     # steps held since the last fill
        self.cooldown_until = 0  # step index before which no new buy
        self.step = 0           # lines seen for this asset


class Bot:
    def __init__(self):
        self.btc = START_BTC
        self.assets = {}
        self.lines_seen = 0
        self.filled_trades = 0

    def total_holdings(self):
        """E: BTC balance plus every position at its latest close."""
        total = self.btc
        for st in self.assets.values():
            if st.qty and st.closes:
                total += value_pbtc(st.qty, st.closes[-1])
        return total

    def pending_buy_spend(self):
        return sum(st.pending["spend"] for st in self.assets.values()
                   if st.pending is not None and st.pending["side"] == "buy")

    def settle_pending(self, st, t, open_):
        """Settle the asset's pending order if this candle is the next step.

        A buy fills at this candle's open (quantity floored, 0.3% fee);
        a sell fills the same way and the proceeds land in BTC. A line
        later than t + 15 minutes means the order was rejected: nothing
        changed, the pending order simply clears.
        """
        pending = st.pending
        if pending is None:
            return
        st.pending = None
        if t != pending["t"] + STEP_MS:
            return  # rejected (no candle at the next step): no-op
        if pending["side"] == "buy":
            spend = pending["spend"]
            qty = spend * FEE_NUM // FEE_DEN * SCALE // open_
            if qty > 0:
                self.btc -= spend
                st.qty += qty
                st.held_steps = 0
                st.peak = 0
                self.filled_trades += 1
        else:
            qty = pending["qty"]
            if qty > 0:
                self.btc += value_pbtc(qty, open_) * FEE_NUM // FEE_DEN
                st.qty -= qty
                self.filled_trades += 1
                if st.qty == 0:
                    st.cooldown_until = st.step + COOLDOWN_STEPS
                    st.held_steps = 0
                    st.peak = 0

    def try_buy(self, st, pct):
        """Buy pct of E if the BTC balance allows it with reserve kept.

        Falls back to the 20% minimum when a bigger buy would eat the
        reserve; returns the decision dict or None.
        """
        sizes = [pct] if pct == DIP_BUY_PCT else [pct, DIP_BUY_PCT]
        for size in sizes:
            e = self.total_holdings()
            spend = e * size // 100
            if spend <= 0:
                continue
            available = self.btc - self.pending_buy_spend()
            if spend <= available and self.btc - spend >= e * RESERVE_PCT // 100:
                st.pending = {"side": "buy", "t": st.t, "spend": spend,
                              "qty": 0}
                return {"action": "buy", "pct": size}
        return None

    def try_sell(self, st, pct):
        """Sell pct of E worth of the position (whole position if smaller)."""
        e = self.total_holdings()
        close = st.closes[-1]
        qty = e * pct // 100 * SCALE // close
        if qty <= 0 or st.qty <= 0:
            return None
        if qty > st.qty:
            qty = st.qty
        st.pending = {"side": "sell", "t": st.t, "spend": 0, "qty": qty}
        return {"action": "sell", "pct": pct}

    def decide(self, line):
        """The decision for one candle line."""
        try:
            c = json.loads(line)
        except (ValueError, RecursionError):
            return HOLD
        if not isinstance(c, dict):
            return HOLD
        asset, t = c.get("asset"), c.get("t")
        open_, close = c.get("open"), c.get("close")
        if not isinstance(asset, str) or type(t) is not int:
            return HOLD
        if not (isinstance(open_, str) and open_.isascii() and open_.isdigit()
                and isinstance(close, str) and close.isascii()
                and close.isdigit()):
            return HOLD
        # A U64 price has at most 20 digits; longer strings compare nonsense.
        if len(open_) > 20 or len(close) > 20:
            return HOLD
        o, k = int(open_), int(close)
        if o <= 0 or k <= 0:
            return HOLD

        st = self.assets.setdefault(asset, AssetState())
        st.step += 1
        self.lines_seen += 1
        st.t = t
        self.settle_pending(st, t, o)
        st.closes.append(k)

        if st.qty:
            st.held_steps += 1
            if k > st.peak:
                st.peak = k

        # Nothing to decide on until the long average exists, and never
        # while an order for this asset is still waiting to fill.
        if len(st.closes) < LONG_N or st.pending is not None:
            return HOLD

        closes = st.closes
        sma_short = sum(closes[-SHORT_N:]) // SHORT_N
        sma_long = sum(closes[-LONG_N:]) // LONG_N

        if st.qty:
            # Exit: trailing stop first, then the averages.
            if st.held_steps >= 2 and k * 100 < st.peak * (100 - TRAIL_STOP_PCT):
                return self.try_sell(st, SELL_ALL_PCT) or HOLD
            if st.held_steps >= MIN_HOLD_STEPS:
                if k < sma_long:
                    return self.try_sell(st, SELL_ALL_PCT) or HOLD
                if k < sma_short:
                    return self.try_sell(st, SELL_HALF_PCT) or HOLD
            return HOLD

        if st.step < st.cooldown_until:
            return HOLD

        # Entry: momentum buy, oversold dip buy, then the safety net.
        if k > sma_short and sma_short > sma_long:
            return self.try_buy(st, BUY_PCT) or HOLD
        if (k * 100 < sma_long * DIP_TRIGGER_PCT
                and k * 100 >= sma_long * DIP_FLOOR_PCT):
            return self.try_buy(st, DIP_BUY_PCT) or HOLD
        if self.filled_trades == 0 and self.lines_seen >= OPENER_AFTER_LINES:
            return self.try_buy(st, DIP_BUY_PCT) or HOLD
        return HOLD


def main():
    """Answer every line on stdin with one decision line on stdout, flushed
    at once, until end of input; then exit."""
    bot = Bot()
    src = sys.stdin.buffer
    out = sys.stdout
    while True:
        raw = src.readline()
        if not raw:
            return
        line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
        out.write(json.dumps(bot.decide(line), separators=(",", ":")) + "\n")
        out.flush()


if __name__ == "__main__":
    main()
