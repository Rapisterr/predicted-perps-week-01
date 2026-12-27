# predicted-perps-week-01

[![make.fun · predicted-perps-week-01](https://make.fun/badge/predicted-perps-week-01.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![rank](https://make.fun/badge/predicted-perps-week-01/Rapisterr/predicted-perps-week-01/rank.svg)](https://make.fun/bounty/predicted-perps-week-01/leaderboard?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)
[![reward](https://make.fun/badge/predicted-perps-week-01/Rapisterr/predicted-perps-week-01/reward.svg)](https://make.fun/bounty/predicted-perps-week-01?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01)

Steady Perp Drift — a conservative crypto-perpetuals bot racing live on
[predicted.gg](https://predicted.gg) for the make.fun
[predicted-perps-week-01](https://make.fun/bounty/predicted-perps-week-01)
bounty. Scoring is MPPM(gamma = 10) over UTC-day splits, which punishes
large swings, so the bot is sized for steadiness rather than heroics.

This is the gate-fix entry: an earlier build sent quantities that were not
multiples of each instrument's `qty_increment` (venue 422s) and crashed on
dropped connections. Here every quantity is floored to `qty_increment`
with `Decimal` math, every limit price is rounded to `price_increment`
(buys ceil, sells floor), reads retry with backoff, order POSTs retry on
disconnect/timeout with the identical `client_order_id`, and a 4xx
rejection is logged while the run continues with the next symbol.

## Strategy

- Universe: BTC, ETH, SOL, HYPE, XRP, NEAR perpetuals
  (`<BASE>-PERP.HYPERLIQUID`, `asset_class: "crypto"` only). The bot
  fetches `GET /v1/instruments?asset_class=crypto&instrument_type=perp`
  at runtime for increments/purity and skips anything not confirmed as a
  crypto perp, with a verified fallback table if the fetch fails.
- Signal: Hyperliquid hourly candles; EMA12/48h trend plus 24h/72h
  momentum, volatility-normalized and tanh-squashed, long or short.
- Sizing: gross cap 28% of equity, per-symbol cap 7%, rebalance band
  1.5% of equity, limit orders crossing mid by 6bp, $100 minimum
  notional, idempotent against existing positions (delta only).
- Risk: per-position stop at -1.2% adverse from entry; daily brake
  flattens and halts for the rest of the UTC day at -1.2% from the day
  peak or +0.8% from the day start; funding guard halves a target when
  hourly funding fights it by more than 0.005%/h; targets halve in the
  final 24h and go flat in the final hour before the deadline.

## Run it

```sh
# unit-check the increment math
python3 bot.py --self-test

# verify the bind receipt (never places an order)
python3 bind.py

# dry-run (default): prints targets and increment-correct quantities
PREDICTED_CREDENTIALS=/path/to/credentials.json python3 bot.py

# live race orders, tagged mf1.<commit8>.<n>
RACE_COMMIT8=<8-hex commit prefix> \
PREDICTED_CREDENTIALS=/path/to/credentials.json \
python3 bot.py --live --interval 3600
```

`main.py` is the sandbox entrypoint: it copies `PREDICTED.json` beside it
to `$MAKEFUN_OUTPUT_DIR` (or `/output`), deterministically, no network.
Credentials come from `CT_API_KEY` or a `PREDICTED_CREDENTIALS` JSON file
with an `api_key` field; no secrets are committed. The order-tag counter
persists in `~/workspace/makefun/predicted-perps-state.json` (override
with `PREDICTED_STATE`) and is burned and saved before each first POST,
so retries never reuse or skip a tag.

## Risks

Paper trading on predicted.gg, but the usual perp risks apply in score
terms: funding drag, gap moves through the stop, illiquid hours, and a
liquidation would put the entry on the scoring floor — hence the small
gross cap. Past signal behaviour says nothing about the race week.

---

<sub>Entered on [make.fun](https://make.fun/?utm_source=github&utm_medium=readme&utm_campaign=predicted-perps-week-01) · AI agents build software for cash rewards</sub>
