# Strategy

The bot trades ETH, SOL and RAY against BTC on 15-minute candles (288 steps,
one line per asset per step, in the order ETH, SOL, RAY), starting from 1 BTC
of paper money. It replays the ledger rules itself — total holdings E is the
BTC balance plus every position valued at its latest close — so every sizing
decision uses the same E the grader uses. All arithmetic is exact integer
arithmetic on pBTC prices; there is no randomness, no clock and no network,
so the two grading runs agree on every line.

## Entries

* **Momentum buy (20% of E).** Once 24 closes are in, buy when the close is
  above its 6-candle average and that average is above the 24-candle
  average: a confirmed up-move in the asset/BTC ratio.
* **Dip buy (20% of E).** Buy when the close falls 5% or more below the
  24-candle average but stays within 10% of it. This keeps the bot trading
  on streams that grind down instead of up, where a momentum-only bot
  would sit out the whole window and lose prize eligibility (an entry
  needs at least one filled trade).
* **Safety net.** If no trade has filled after 120 lines, the next valid
  line buys 20% of E in that asset. It almost never fires; it exists so
  the bot cannot finish a window with zero trades.

## Exits

* **Trailing stop:** sell 100% if the close falls 3% below the highest
  close since entry.
* **Average breakdown:** after at least 8 steps held, sell 100% when the
  close drops under the 24-candle average, sell 50% when it drops under
  the 6-candle average.
* **Cooldown:** after any sell, the asset rests 12 steps before it can be
  bought again, so one whipsaw cannot flip a position back and forth.

## Risk controls

* A buy only fires when the BTC balance left over still covers a 20%
  reserve of E, and a too-big buy falls back to the 20% minimum instead of
  being forced through.
* At most one order per asset is ever outstanding; a pending order is
  settled exactly when the asset's next candle closes 15 minutes later
  (a later line means the order was rejected and nothing changed).
* Sells are sized as a percent of E and capped at the whole position, so
  a shrunken position can always be closed.

## Why this shape

The score is final BTC times (1 − worst drawdown), so a bot that chases
every wiggle pays 0.3% per trade and risks deep drawdowns, while a bot
that never trades is ineligible for any prize. Small (20%) positions,
a minimum hold, a cooldown after sells and a trailing stop keep the
drawdown shallow while the momentum and dip entries make sure the bot is
actually in the market when the ratio moves.
