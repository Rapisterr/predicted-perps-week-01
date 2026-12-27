"""Steady Perp Drift: low-gross trend bot for predicted.gg crypto perps.

Runs hourly outside the make.fun sandbox. Prices/candles come from
Hyperliquid's public info API (predicted.gg serves no quotes); orders go to
api.predicted.gg as <BASE>-PERP.HYPERLIQUID with asset_class "crypto".

Scoring is annualized MPPM(gamma=10) over UTC-day splits, which punishes
variance hard, so sizing is deliberately small: gross exposure capped at
28% of equity, 7% per symbol, a daily loss brake flattens the book, and
rebalances only happen when the target moves materially (fees/churn kill
a gamma-10 score faster than a missed wiggle).

Usage:
  python3 bot.py                 # dry run: print the plan, place nothing
  RACE_COMMIT8=<8hex> python3 bot.py --live

Credentials: CT_API_KEY env, or PREDICTED_CREDENTIALS pointing at a JSON
file with an "api_key" field. State (order counter, daily peak equity)
persists in PREDICTED_STATE (default ~/workspace/makefun/predicted-perps-state.json).
"""
from __future__ import annotations

import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

PREDICTED = os.environ.get("PREDICTED_API_URL", "https://api.predicted.gg").rstrip("/")
HYPERLIQUID = "https://api.hyperliquid.xyz/info"
UA = {"User-Agent": "steady-perp-drift/1.0", "Accept": "application/json"}

COINS = ["BTC", "ETH", "SOL", "HYPE", "XRP", "ZEC"]
# Venue qty increments per perp (from GET /v1/instruments); order qty is
# floored to a whole multiple, or the venue drops the request.
QTY_INCREMENT = {"BTC": 0.00001, "ETH": 0.0001, "SOL": 0.01,
                 "HYPE": 0.01, "XRP": 1.0, "ZEC": 0.01}
GROSS_CAP = 0.28          # max total |notional| / equity
PER_COIN_CAP = 0.07       # max |notional| / equity for one symbol
REBALANCE_BAND = 0.009    # ignore target changes smaller than 0.9% of equity
DAILY_LOSS_BRAKE = 0.012  # flatten + stop for the UTC day after -1.2% from day peak
DAILY_PROFIT_LOCK = 0.008  # flatten + stop for the UTC day after +0.8% from day start
STOP_LOSS_FRAC = 0.012    # cut a position after a 1.2% adverse move from entry


def http_json(url, payload=None, api_key=None, method=None):
    headers = dict(UA)
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    data = None
    if payload is not None:
        data = json.dumps(payload).encode()
        headers["Content-Type"] = "application/json"
    # The venue occasionally drops a connection without responding; retry
    # the identical request. Order POSTs are idempotent by client_order_id,
    # so re-sending the same payload can never double-place an order.
    last = None
    for attempt in range(5):
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method=method or ("POST" if data else "GET"))
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError:
            raise
        except Exception as exc:
            last = exc
            time.sleep(1.5 * (attempt + 1))
    raise last


def api_key():
    key = os.environ.get("CT_API_KEY", "").strip()
    if key:
        return key
    path = os.environ.get("PREDICTED_CREDENTIALS", "").strip()
    if path:
        return json.loads(Path(path).expanduser().read_text())["api_key"]
    raise SystemExit("set CT_API_KEY or PREDICTED_CREDENTIALS")


def state_path():
    return Path(os.environ.get(
        "PREDICTED_STATE", "~/workspace/makefun/predicted-perps-state.json")).expanduser()


def load_state():
    state = {"counter": 0, "day": None, "day_start_equity": None, "day_peak_equity": None,
             "halted_day": None, "placed": []}
    p = state_path()
    if p.exists():
        state.update(json.loads(p.read_text()))
    return state


def save_state(state):
    p = state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2) + "\n")
    tmp.replace(p)


def equity_of(account):
    for domain in account.get("domains", []):
        if domain.get("domain") == "crypto_perp":
            return float(domain["domain_equity"])
    for field in ("equity", "cash", "buying_power"):
        if account.get(field) is not None:
            return float(account[field])
    raise SystemExit(f"cannot read equity from account: {list(account)}")


def position_map(positions):
    """symbol -> (signed_qty, entry_price or None); tolerant of field naming."""
    out = {}
    for pos in positions.get("items", []):
        symbol = pos.get("symbol", "")
        qty = None
        for field in ("qty", "quantity", "size", "position_qty", "net_qty"):
            if pos.get(field) is not None:
                qty = float(pos[field])
                break
        if qty is None:
            continue
        side = str(pos.get("side", "")).lower()
        if side in ("short", "sell") and qty > 0:
            qty = -qty
        entry = None
        for field in ("avg_cost", "avg_entry_price", "entry_price",
                      "average_entry_price", "avg_price"):
            if pos.get(field) is not None:
                entry = float(pos[field])
                break
        out[symbol] = (qty, entry)
    return out


def candles(coin, hours=240):
    end = int(time.time() * 1000)
    rows = http_json(HYPERLIQUID, {"type": "candleSnapshot", "req": {
        "coin": coin, "interval": "1h",
        "startTime": end - hours * 3600 * 1000, "endTime": end}})
    return [float(r["c"]) for r in rows if float(r["c"]) > 0]


def ema(values, span):
    k = 2.0 / (span + 1)
    acc = values[0]
    for v in values[1:]:
        acc = v * k + acc * (1 - k)
    return acc


def signal(closes):
    """Trend score in [-1, 1]: EMA spread + 24h/72h momentum, vol-normalized."""
    if len(closes) < 96:
        return 0.0
    price = closes[-1]
    spread = (ema(closes, 12) - ema(closes, 48)) / price
    mom24 = price / closes[-25] - 1
    mom72 = price / closes[-73] - 1
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(len(closes) - 72, len(closes))]
    vol = math.sqrt(sum(r * r for r in rets) / len(rets)) or 1e-9
    raw = (spread * 6 + mom24 * 0.8 + mom72 * 0.5) / max(vol * 10, 0.004)
    return max(-1.0, min(1.0, math.tanh(raw)))


def fmt_qty(qty, coin=None):
    increment = QTY_INCREMENT.get(coin or "", 0.000001)
    qty = math.floor(abs(qty) / increment + 1e-9) * increment
    text = f"{qty:.8f}".rstrip("0").rstrip(".")
    return text or "0"


def main():
    live = "--live" in sys.argv
    commit8 = os.environ.get("RACE_COMMIT8", "").strip().lower()
    if live and not re.fullmatch(r"[0-9a-f]{8}", commit8):
        raise SystemExit("--live requires RACE_COMMIT8=<first 8 hex of submitted commit>")
    key = api_key()
    state = load_state()
    now = datetime.now(timezone.utc)
    today = now.strftime("%Y-%m-%d")

    account = http_json(f"{PREDICTED}/v1/account", api_key=key)
    equity = equity_of(account)
    positions = position_map(http_json(f"{PREDICTED}/v1/positions", api_key=key))
    mids = http_json(HYPERLIQUID, {"type": "allMids"})
    funding = {}
    try:
        meta, ctxs = http_json(HYPERLIQUID, {"type": "metaAndAssetCtxs"})
        names = [u["name"] for u in meta["universe"]]
        funding = {coin: float(ctxs[names.index(coin)].get("funding") or 0) for coin in COINS}
    except Exception as exc:  # funding is a guard, not a hard dependency
        print(f"funding fetch failed, continuing without it: {exc}")
    # De-risk into the deadline: halve targets on the last UTC day, flat in
    # the final hour so the last split is banked, not gambled.
    deadline = datetime(2027, 1, 2, 23, 48, tzinfo=timezone.utc)
    hours_left = (deadline - now).total_seconds() / 3600
    size_scale = 0.0 if hours_left <= 1 else 0.5 if hours_left <= 24 else 1.0

    if state["day"] != today:
        state.update(day=today, day_start_equity=equity, day_peak_equity=equity)
    state["day_peak_equity"] = max(state["day_peak_equity"] or equity, equity)
    day_ret = equity / state["day_start_equity"] - 1
    drawdown = equity / state["day_peak_equity"] - 1
    halted = state["halted_day"] == today
    if not halted and (drawdown <= -DAILY_LOSS_BRAKE or day_ret >= DAILY_PROFIT_LOCK):
        halted = True
        state["halted_day"] = today
        print(f"daily brake: day_ret={day_ret:+.3%} drawdown={drawdown:+.3%} -> flatten, halt today")

    targets = {}
    for coin in COINS:
        symbol = f"{coin}-PERP.HYPERLIQUID"
        mid = float(mids[coin])
        score = signal(candles(coin))
        target = 0.0 if halted else score * PER_COIN_CAP * equity * size_scale
        # Funding guard: don't pay >0.005%/h (~0.12%/day) to hold a side;
        # shrink the target toward flat when funding fights the position.
        rate = funding.get(coin, 0.0)
        if (target > 0 and rate > 0.00005) or (target < 0 and rate < -0.00005):
            print(f"funding guard {symbol}: rate={rate:+.5%}/h fights target, halving")
            target *= 0.5
        cur_qty, entry = positions.get(symbol, (0.0, None))
        cur_notional = cur_qty * mid
        if entry and cur_qty != 0:
            adverse = (mid / entry - 1) * (1 if cur_qty > 0 else -1)
            if adverse <= -STOP_LOSS_FRAC:
                print(f"stop {symbol}: adverse {adverse:+.3%} from entry {entry}")
                target = 0.0
        targets[symbol] = (coin, mid, score, cur_notional, target)

    gross = sum(abs(t[4]) for t in targets.values())
    if gross > GROSS_CAP * equity:
        scale = GROSS_CAP * equity / gross
        targets = {s: (c, m, sc, cur, tgt * scale) for s, (c, m, sc, cur, tgt) in targets.items()}

    print(f"{now.isoformat()} equity={equity:.2f} day_ret={day_ret:+.3%} "
          f"halted={halted} live={live} commit8={commit8 or '-'}")
    orders = []
    for symbol, (coin, mid, score, cur, target) in targets.items():
        delta = target - cur
        print(f"{symbol:22s} mid={mid:<12.6g} score={score:+.3f} "
              f"cur=${cur:,.0f} target=${target:,.0f} delta=${delta:,.0f}")
        if abs(delta) < REBALANCE_BAND * equity:
            continue
        side = "buy" if delta > 0 else "sell"
        qty = abs(delta) / mid
        if float(fmt_qty(qty, coin)) <= 0:
            continue
        orders.append((symbol, coin, side, qty, mid))

    if not live:
        for symbol, coin, side, qty, mid in orders:
            print(f"DRY {side} {fmt_qty(qty, coin)} {symbol} @ ~{mid:.6g} (market)")
        save_state(state)
        print(f"dry run: {len(orders)} order(s) planned, none placed")
        return 0

    # Reconcile the tag counter against orders the venue already accepted,
    # so a lost state file can never reuse a client_order_id.
    try:
        prefix = f"mf1.{commit8}."
        for past in http_json(f"{PREDICTED}/v1/orders?limit=100", api_key=key).get("items", []):
            cid = str(past.get("client_order_id", ""))
            if cid.startswith(prefix):
                state["counter"] = max(state["counter"], int(cid[len(prefix):]))
    except Exception as exc:
        print(f"counter reconcile skipped: {exc}")

    for symbol, coin, side, qty, mid in orders:
        state["counter"] += 1
        tag = f"mf1.{commit8}.{state['counter']}"
        # Market orders: at this size the book is deep, and a market order
        # cannot be refused for price-increment / significant-figure rules
        # the way a crossing limit price can.
        payload = {"client_order_id": tag, "symbol": symbol, "asset_class": "crypto",
                   "side": side, "type": "market", "qty": fmt_qty(qty, coin),
                   "time_in_force": "gtc"}
        save_state(state)  # counter is burned even if the order call fails
        try:
            accepted = http_json(f"{PREDICTED}/v1/orders", payload, api_key=key)
            order = accepted.get("order", {})
            print(f"LIVE {tag} {side} {fmt_qty(qty, coin)} {symbol} @ ~{mid:.6g} "
                  f"-> status={order.get('status')} filled={order.get('filled_qty')}")
            state["placed"].append({"tag": tag, "symbol": symbol, "side": side,
                                    "qty": fmt_qty(qty, coin), "at": now.isoformat()})
        except urllib.error.HTTPError as exc:
            print(f"REJECTED {tag} {symbol}: HTTP {exc.code} {exc.read().decode()[:200]}")
        except Exception as exc:
            print(f"FAILED {tag} {symbol}: {exc!r} (next run reconciles by tag)")
        save_state(state)
    print(f"live run done: {len(orders)} order(s), counter={state['counter']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
