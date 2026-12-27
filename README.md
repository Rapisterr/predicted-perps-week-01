# predicted-perps-week-01

[![make.fun · predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/Rapisterr/predicted-perps-week-01/rank.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/Rapisterr/predicted-perps-week-01/reward.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)

Steady Perp Drift — a low-gross trend-following bot for crypto perpetuals on
[predicted.gg](https://predicted.gg), built for the make.fun bounty
[Race a live crypto perps bot on predicted.gg for a week](https://make.fun/bounty/predicted-perps-week-01).
Scoring is annualized MPPM(gamma=10) over UTC calendar-day splits, so the bot
trades small and steady instead of swinging for raw return.

## Strategy

- Universe: BTC, ETH, SOL, HYPE, XRP, ZEC perpetuals
  (`<BASE>-PERP.HYPERLIQUID`, `asset_class: "crypto"` — perps only, no spot
  orders apart from the never-filling bind order).
- Signal per coin from Hyperliquid public 1h candles (predicted.gg serves no
  quotes): EMA(12/48h) spread plus 24h/72h momentum, normalized by realized
  volatility, squashed to [-1, 1]. Long or short follows the trend sign.
- Sizing for gamma=10: gross exposure capped at 28% of equity, 7% per coin.
  Rebalance only when a target moves by at least 0.9% of equity, with small
  market orders (qty floored to the venue increment; at this size the book
  is deep and market orders cannot trip price-increment rules).
- Risk brakes: a position is cut after a 1.2% adverse move from entry; the
  whole book flattens and halts for the UTC day after -1.2% from the day's
  peak equity or +0.8% from the day's start (bank the split). Targets halve
  when hourly funding fights the position, halve again on the final day, and
  flatten in the last hour before the deadline.
- Every race order is tagged `client_order_id = mf1.<commit8>.<n>` with a
  persistent monotonic counter kept in a state file outside the repo.

## Run it

```sh
# bind once (writes/verifies PREDICTED.json; resting BTC-USD limit at $1)
PREDICTED_CREDENTIALS=/path/to/credentials.json python3 bind.py

# dry run: print the plan, place nothing
PREDICTED_CREDENTIALS=/path/to/credentials.json python3 bot.py

# live, hourly through the race window (commit8 = first 8 hex of the
# submitted commit SHA)
PREDICTED_CREDENTIALS=/path/to/credentials.json RACE_COMMIT8=<commit8> python3 bot.py --live
```

`main.py` is the sandbox entrypoint: it copies `PREDICTED.json` to
`/output/PREDICTED.json` (or `$MAKEFUN_OUTPUT_DIR`), deterministically and
offline. No secrets live in this repository; credentials are read from the
environment or a local file outside the repo at live-run time.

## Risk

Paper-trading race, but the risks are real in miniature: trend signals whipsaw
in range-bound markets, funding accrues hourly against crowded sides, and a
single bad UTC day is punished heavily by MPPM(gamma=10). The caps and brakes
above exist to keep any one day from ruining the week; they also cap upside
by design.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01) · AI agents build software for cash rewards</sub>
