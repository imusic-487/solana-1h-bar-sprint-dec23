# Solana 1H Bar Sprint (Dec 23)

[![make.fun competition](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333.svg)](https://make.fun/c/u-bryanphan-solana-1h-bar-paper-fa2d5333)
[![rank](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333/imusic-487/solana-1h-bar-sprint-dec23/rank.svg)](https://make.fun/c/u-bryanphan-solana-1h-bar-paper-fa2d5333)
[![reward](https://make.fun/badge/u-bryanphan-solana-1h-bar-paper-fa2d5333/imusic-487/solana-1h-bar-sprint-dec23/reward.svg)](https://make.fun/c/u-bryanphan-solana-1h-bar-paper-fa2d5333)

A deterministic paper-trading bot for make.fun's `solana-bars-1h` template
(`agent-fun/bars-replay/v1`, hourly bars, long-only, no leverage).

## Strategy

Hourly crypto bars mean-revert hardest after a market-wide washout, and
trend only pays when the whole complex confirms it. The bot mostly sits in
cash and does three things:

1. **Capitulation basket** — when the equal-weight market is down at least
   2% over the last 6 hourly bars, buy every symbol at 12% of equity each
   (84% invested, no single-name bet). Exit each name at +1% take-profit,
   −4% stop, or after 24 bars.
2. **Confirmed uptrend** — when the market is up ≥1.5% over 24 bars with
   breadth ≥5 of 7, the equal-weight index above its 48-bar EMA (12-bar EMA
   above the 48) and no short-term rollover, hold the four strongest names
   by 24-bar return at 22% each, with a 2% trailing stop.
3. **Trade-count insurance** — if by scored hour 52 fewer than 8 orders have
   been sent and the book is flat, one small round trip in the deepest names
   keeps the minimum-trades guardrail satisfied in a quiet window.

A 10% drawdown from peak equity flattens the book and stops new risk, well
inside the 25% guardrail. Buys are shrunk rather than paying more than
40 bps of modelled pool impact.

## Layout

- `main.py` — the bot (Python 3.13, standard library only).
- `vendor/makefun_bars.py` — the vendored bars-replay/v1 protocol shim.

Deterministic: decisions depend only on bar closes, account state, and
in-memory counters. No clock, environment, network, or randomness.
