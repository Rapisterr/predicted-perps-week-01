#!/usr/bin/env python3
"""Steady Perp Drift: conservative crypto-perp bot for predicted.gg.

Gate-fix entry: every order quantity is floored to the instrument's
qty_increment (Decimal) and every limit price is rounded to its
price_increment, so the venue never sees an off-increment quantity.
HTTP reads retry with backoff; order POSTs retry on disconnect/timeout
with the exact same client_order_id; a 4xx rejection is logged and the
run continues with the next symbol instead of crashing.

Scoring is MPPM(gamma=10) over UTC-day splits, so the strategy is sized
for steadiness, not heroics: small gross cap, per-symbol cap, a wide
rebalance band, a per-position stop, and a daily brake that flattens
and halts for the rest of the UTC day.

Default is dry-run (no orders). Live trading needs --live plus a valid
8-hex RACE_COMMIT8; every live order is tagged mf1.<commit8>.<n> with a
persistent counter that is burned and saved before the first POST.
Stdlib only.
"""
import argparse
import http.client
import json
import math
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR
from pathlib import Path

API = "https://api.predicted.gg"
HL_INFO = "https://api.hyperliquid.xyz/info"
DEADLINE = datetime(2027, 1, 2, 23, 48, tzinfo=timezone.utc)
DEFAULT_STATE = Path.home() / "workspace/makefun/predicted-perps-state.json"

# Verified listed crypto perps on predicted.gg (fallback if the live
# instruments fetch fails after retries): symbol -> (qty_inc, price_inc)
FALLBACK = {
    "BTC-PERP.HYPERLIQUID": (Decimal("0.00001"), Decimal("0.1")),
    "ETH-PERP.HYPERLIQUID": (Decimal("0.0001"), Decimal("0.01")),
    "SOL-PERP.HYPERLIQUID": (Decimal("0.01"), Decimal("0.0001")),
    "HYPE-PERP.HYPERLIQUID": (Decimal("0.01"), Decimal("0.0001")),
    "XRP-PERP.HYPERLIQUID": (Decimal("1"), Decimal("0.000001")),
    "NEAR-PERP.HYPERLIQUID": (Decimal("0.1"), Decimal("0.00001")),
    "ZEC-PERP.HYPERLIQUID": (Decimal("0.01"), Decimal("0.0001")),
}
UNIVERSE = ["BTC", "ETH", "SOL", "HYPE", "XRP", "NEAR"]

GROSS_CAP = 0.28          # max sum |target notional| / equity
PER_SYMBOL_CAP = 0.07     # max |target notional| / equity per symbol
BAND = 0.015              # rebalance only if |delta| > 1.5% of equity
CROSS_BP = 6              # limit crosses mid by 6bp
STOP_PCT = 0.012          # per-position adverse stop from entry
DAY_DD = 0.012            # daily brake: -1.2% from day peak
DAY_LOCK = 0.008          # daily brake: +0.8% from day start
MIN_NOTIONAL = Decimal("100")


class OrderRejected(Exception):
    def __init__(self, status, body):
        super().__init__(f"HTTP {status}: {body[:200]}")
        self.status = status


# ---------- increment math (the gate fix) ----------

def floor_qty(qty: Decimal, inc: Decimal) -> Decimal:
    """Floor a quantity to a whole multiple of qty_increment."""
    if inc <= 0:
        return qty
    steps = (qty / inc).to_integral_value(rounding=ROUND_FLOOR)
    return steps * inc


def round_tick(price: Decimal, tick: Decimal, side: str) -> Decimal:
    """Round a limit price to price_increment: buys ceil, sells floor."""
    if tick <= 0:
        return price
    rounding = ROUND_CEILING if side == "buy" else ROUND_FLOOR
    steps = (price / tick).to_integral_value(rounding=rounding)
    return steps * tick


def fmt_dec(d: Decimal) -> str:
    s = format(d.normalize(), "f")
    return s if s else "0"


# ---------- HTTP with retry ----------

RETRYABLE = (urllib.error.URLError, http.client.RemoteDisconnected,
             http.client.IncompleteRead, ConnectionError, TimeoutError, OSError)


def http_json(method, url, body=None, api_key=None, retries=5):
    data = json.dumps(body).encode() if body is not None else None
    last = None
    for attempt in range(retries):
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Content-Type", "application/json")
        # api.predicted.gg drops connections from the default urllib UA
        req.add_header("User-Agent",
                       "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36")
        req.add_header("Accept-Encoding", "identity")
        if api_key:
            req.add_header("Authorization", f"Bearer {api_key}")
        try:
            with urllib.request.urlopen(req, timeout=20) as resp:
                raw = resp.read().decode()
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as e:
            text = e.read().decode(errors="replace") if e.fp else ""
            if 400 <= e.code < 500:
                raise OrderRejected(e.code, text) from None
            last = e
        except RETRYABLE as e:
            last = e
        if attempt < retries - 1:
            time.sleep(min(2 ** attempt, 8))
    raise RuntimeError(f"{method} {url} failed after {retries} tries: {last}")


def post_order(api_key, payload):
    """POST an order; retries reuse the identical payload/client_order_id."""
    return http_json("POST", f"{API}/v1/orders", payload, api_key, retries=3)


# ---------- credentials / state ----------

def load_api_key():
    if os.environ.get("CT_API_KEY"):
        return os.environ["CT_API_KEY"]
    cred_path = os.environ.get("PREDICTED_CREDENTIALS")
    if cred_path and Path(cred_path).exists():
        return json.loads(Path(cred_path).read_text()).get("api_key")
    return None


def load_state(path):
    if path.exists():
        try:
            return json.loads(path.read_text())
        except json.JSONDecodeError:
            pass
    return {"counter": 0, "day": None, "day_start_equity": None,
            "day_peak_equity": None, "halted_day": None, "cooldowns": {}}


def save_state(path, state):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=2))
    tmp.replace(path)


# ---------- predicted.gg reads ----------

def fetch_instruments(api_key):
    """Return {symbol: (qty_inc, price_inc, min_qty)} for confirmed perps."""
    try:
        data = http_json(
            "GET",
            f"{API}/v1/instruments?asset_class=crypto&instrument_type=perp",
            api_key=api_key, retries=5)
    except Exception as e:
        print(f"instruments fetch failed ({e}); using verified fallback table")
        return {s: (q, p, q) for s, (q, p) in FALLBACK.items()}
    rows = data if isinstance(data, list) else (
        data.get("instruments") or data.get("data") or data.get("items") or [])
    out = {}
    for r in rows:
        sym = r.get("symbol") or r.get("instrument") or r.get("name")
        if not sym:
            continue
        ac = str(r.get("asset_class") or "crypto").lower()
        it = str(r.get("instrument_type") or r.get("type") or "perp").lower()
        if ac != "crypto" or "perp" not in it:
            continue
        q = r.get("qty_increment") or r.get("min_qty_increment") or r.get("qty_step")
        p = r.get("price_increment") or r.get("tick_size") or r.get("price_step")
        mq = r.get("min_qty") or q
        if q is None or p is None:
            continue
        out[sym] = (Decimal(str(q)), Decimal(str(p)), Decimal(str(mq)))
    if not out:
        print("instruments fetch returned no usable perps; using fallback table")
        return {s: (q, p, q) for s, (q, p) in FALLBACK.items()}
    return out


def _find_equity(obj):
    if isinstance(obj, dict):
        for k in ("equity", "total_equity", "nav", "balance", "account_value"):
            if isinstance(obj.get(k), (int, float)):
                return float(obj[k])
        for v in obj.values():
            got = _find_equity(v)
            if got is not None:
                return got
    elif isinstance(obj, list):
        for v in obj:
            got = _find_equity(v)
            if got is not None:
                return got
    return None


def fetch_account(api_key):
    """(equity, positions) where positions maps symbol -> (signed_qty, entry)."""
    equity = None
    try:
        acct = http_json("GET", f"{API}/v1/account", api_key=api_key, retries=5)
        for dom in acct.get("domains") or []:
            if isinstance(dom, dict) and dom.get("domain") == "crypto_perp":
                equity = float(dom["domain_equity"])
        if equity is None:
            equity = _find_equity(acct)
    except Exception as e:
        print(f"account fetch failed: {e}")
    positions = {}
    try:
        data = http_json("GET", f"{API}/v1/positions", api_key=api_key, retries=5)
        rows = data if isinstance(data, list) else (
            data.get("items") or data.get("positions") or data.get("data") or [])
        for r in rows:
            sym = r.get("symbol") or r.get("instrument")
            qty = r.get("qty", r.get("size", r.get("szi", 0)))
            qty = float(qty or 0)
            if str(r.get("side", "")).lower() in ("short", "sell") and qty > 0:
                qty = -qty
            entry = (r.get("avg_cost") or r.get("entry_price")
                     or r.get("avg_entry_price") or r.get("entryPx"))
            if sym and qty != 0:
                positions[sym] = (qty, float(entry) if entry else None)
    except Exception as e:
        print(f"positions fetch failed: {e}")
    return equity, positions


# ---------- Hyperliquid market data ----------

def fetch_closes(base, hours=120):
    now_ms = int(time.time() * 1000)
    body = {"type": "candleSnapshot",
            "req": {"coin": base, "interval": "1h",
                    "startTime": now_ms - hours * 3600 * 1000, "endTime": now_ms}}
    rows = http_json("POST", HL_INFO, body, retries=5)
    closes = [float(r["c"]) for r in rows if r.get("c")]
    return closes


def fetch_funding():
    """Hourly funding per base from Hyperliquid metaAndAssetCtxs (best effort)."""
    try:
        meta, ctxs = http_json("POST", HL_INFO,
                               {"type": "metaAndAssetCtxs"}, retries=5)
        out = {}
        for asset, ctx in zip(meta.get("universe", []), ctxs):
            if ctx.get("funding") is not None:
                out[asset["name"]] = float(ctx["funding"])
        return out
    except Exception as e:
        print(f"funding fetch failed ({e}); guard disabled this run")
        return {}


def ema(values, span):
    k = 2.0 / (span + 1)
    out = values[0]
    for v in values[1:]:
        out = v * k + out * (1 - k)
    return out


def signal_for(closes):
    """EMA12/48h trend + 24h/72h momentum, vol-normalized, tanh-squashed."""
    if len(closes) < 73:
        return 0.0, closes[-1] if closes else 0.0
    fast, slow = ema(closes, 12), ema(closes, 48)
    mom24 = closes[-1] / closes[-25] - 1
    mom72 = closes[-1] / closes[-73] - 1
    rets = [math.log(closes[i] / closes[i - 1]) for i in range(1, len(closes))]
    mean = sum(rets) / len(rets)
    var = sum((r - mean) ** 2 for r in rets) / max(len(rets) - 1, 1)
    vol_day = max(math.sqrt(var) * math.sqrt(24), 0.01)
    trend_z = ((fast - slow) / slow) / vol_day
    mom_z = 0.5 * mom24 / vol_day + 0.5 * mom72 / (vol_day * math.sqrt(3))
    return math.tanh((trend_z + mom_z) / 2), closes[-1]


# ---------- main run ----------

def run_once(live, commit8, state_path):
    api_key = load_api_key()
    if live and not api_key:
        print("live mode needs CT_API_KEY or PREDICTED_CREDENTIALS")
        return 2
    state = load_state(state_path)
    instruments = fetch_instruments(api_key)
    equity, positions = (fetch_account(api_key) if api_key else (None, {}))
    if equity is None:
        equity = 100000.0
        print("equity unavailable; assuming 100000 for sizing")
    now = datetime.now(timezone.utc)
    today = now.date().isoformat()
    if state.get("day") != today:
        state.update(day=today, day_start_equity=equity, day_peak_equity=equity)
    state["day_peak_equity"] = max(state.get("day_peak_equity") or equity, equity)
    print(f"equity={equity:.2f} positions={ {k: v[0] for k, v in positions.items()} }")

    hours_left = (DEADLINE - now).total_seconds() / 3600
    scale = 1.0
    if hours_left <= 1:
        scale = 0.0
        print("final hour before deadline: target flat")
    elif hours_left <= 24:
        scale = 0.5
        print("final 24h: targets halved")

    halted = state.get("halted_day") == today
    start_eq = state.get("day_start_equity") or equity
    peak_eq = state.get("day_peak_equity") or equity
    if not halted and (equity <= peak_eq * (1 - DAY_DD) or equity >= start_eq * (1 + DAY_LOCK)):
        halted = True
        state["halted_day"] = today
        print(f"daily brake hit (start={start_eq:.2f} peak={peak_eq:.2f} now={equity:.2f}): flatten + halt")
    if halted:
        scale = 0.0

    funding = fetch_funding()
    # targets per symbol (signed notional fraction of equity)
    targets, mids = {}, {}
    for base in UNIVERSE:
        sym = f"{base}-PERP.HYPERLIQUID"
        if sym not in instruments:
            print(f"{sym}: not confirmed crypto perp, skipped")
            continue
        try:
            closes = fetch_closes(base)
        except Exception as e:
            print(f"{sym}: candle fetch failed ({e}), skipped")
            continue
        sig, mid = signal_for(closes)
        mids[sym] = mid
        targets[sym] = sig * PER_SYMBOL_CAP * scale
        # funding guard: halve target when hourly funding fights the position
        f = funding.get(base, 0.0)
        if (targets[sym] > 0 and f > 0.00005) or (targets[sym] < 0 and f < -0.00005):
            targets[sym] *= 0.5
            print(f"{sym}: funding {f*100:+.4f}%/h against target, halved")
        print(f"{sym}: mid={mid:g} signal={sig:+.3f} funding={f*100:+.4f}%/h "
              f"target={targets[sym]*100:+.2f}% equity")
    gross = sum(abs(v) for v in targets.values())
    if gross > GROSS_CAP:
        for sym in targets:
            targets[sym] *= GROSS_CAP / gross
        print(f"gross cap applied: {gross*100:.1f}% -> {GROSS_CAP*100:.0f}%")

    dry_n = int(state.get("counter", 0))
    for sym, frac in targets.items():
        qty_inc, price_inc, min_qty = instruments[sym]
        mid = mids[sym]
        cur_qty, entry = positions.get(sym, (0.0, None))
        cur_notional = cur_qty * mid
        # per-position stop: adverse move from entry flattens the symbol
        if cur_qty != 0 and entry:
            adverse = (mid / entry - 1) * (1 if cur_qty > 0 else -1)
            if adverse <= -STOP_PCT:
                print(f"{sym}: stop hit (adverse {adverse*100:.2f}%), flattening")
                frac = 0.0
        delta = frac * equity - cur_notional
        if abs(delta) <= BAND * equity and not (frac == 0.0 and cur_qty != 0):
            print(f"{sym}: delta ${delta:+.2f} inside band, hold")
            continue
        side = "buy" if delta > 0 else "sell"
        raw_qty = Decimal(str(abs(delta) / mid))
        qty = floor_qty(raw_qty, qty_inc)
        if qty < min_qty or qty * Decimal(str(mid)) < MIN_NOTIONAL:
            print(f"{sym}: qty {fmt_dec(qty)} below min/notional floor, skipped")
            continue
        raw_price = Decimal(str(mid * (1 + CROSS_BP / 10000 if side == "buy"
                                        else 1 - CROSS_BP / 10000)))
        price = round_tick(raw_price, price_inc, side)
        print(f"{sym}: {side} qty={fmt_dec(qty)} (inc {fmt_dec(qty_inc)}) "
              f"limit={fmt_dec(price)} (tick {fmt_dec(price_inc)}) "
              f"notional=${float(qty) * mid:.2f}")
        if not live:
            dry_n += 1
            print(f"  dry-run: would tag mf1.{commit8 or 'dryrun00'}.{dry_n}")
            continue
        state["counter"] = int(state.get("counter", 0)) + 1
        n = state["counter"]
        save_state(state_path, state)  # burn + persist before first POST
        payload = {
            "symbol": sym, "asset_class": "crypto", "side": side,
            "type": "limit", "qty": fmt_dec(qty), "limit_price": fmt_dec(price),
            "time_in_force": "gtc",
            "client_order_id": f"mf1.{commit8}.{n}",
        }
        try:
            resp = post_order(api_key, payload)
            print(f"  placed mf1.{commit8}.{n}: {json.dumps(resp)[:200]}")
        except OrderRejected as e:
            print(f"  REJECTED mf1.{commit8}.{n}: {e}; continuing")
        except Exception as e:
            print(f"  order mf1.{commit8}.{n} failed after retries: {e}; continuing")
    save_state(state_path, state)
    return 0


def self_test():
    cases = [
        # (raw qty, qty_inc, expected floored qty)
        (Decimal("0.0384399"), Decimal("0.00001"), Decimal("0.03843")),   # BTC
        (Decimal("1.27249"), Decimal("0.0001"), Decimal("1.2724")),       # ETH
        (Decimal("899.9"), Decimal("1"), Decimal("899")),                 # XRP
        (Decimal("0.000009"), Decimal("0.00001"), Decimal("0")),          # below min
    ]
    for raw, inc, want in cases:
        got = floor_qty(raw, inc)
        assert got == want, f"floor_qty({raw},{inc})={got} != {want}"
        print(f"floor_qty({raw}, {inc}) = {fmt_dec(got)} ok")
    tick_cases = [
        (Decimal("49328.64"), Decimal("0.1"), "buy", Decimal("49328.7")),
        (Decimal("49328.64"), Decimal("0.1"), "sell", Decimal("49328.6")),
        (Decimal("1580.851"), Decimal("0.01"), "buy", Decimal("1580.86")),
        (Decimal("0.8025199"), Decimal("0.000001"), "sell", Decimal("0.802519")),
    ]
    for raw, tick, side, want in tick_cases:
        got = round_tick(raw, tick, side)
        assert got == want, f"round_tick({raw},{tick},{side})={got} != {want}"
        print(f"round_tick({raw}, {tick}, {side}) = {fmt_dec(got)} ok")
    print("SELF-TEST OK")
    return 0


def main():
    ap = argparse.ArgumentParser(description="Steady Perp Drift bot (dry-run default).")
    ap.add_argument("--live", action="store_true", help="place real race orders")
    ap.add_argument("--self-test", action="store_true",
                    help="unit-check qty floor / tick rounding and exit")
    ap.add_argument("--interval", type=int, default=0,
                    help="repeat every N seconds (0 = once)")
    ap.add_argument("--state", default=os.environ.get("PREDICTED_STATE", str(DEFAULT_STATE)))
    args = ap.parse_args()
    if args.self_test:
        return self_test()
    commit8 = os.environ.get("RACE_COMMIT8", "")
    if args.live and not re.fullmatch(r"[0-9a-f]{8}", commit8):
        print("refusing --live: RACE_COMMIT8 must be 8 lowercase hex chars")
        return 2
    while True:
        rc = run_once(args.live, commit8, Path(args.state))
        if not args.interval:
            return rc
        time.sleep(args.interval)


if __name__ == "__main__":
    sys.exit(main())
