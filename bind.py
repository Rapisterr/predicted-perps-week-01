#!/usr/bin/env python3
"""Verify-only bind check for predicted-perps-week-01.

Never places an order. Checks PREDICTED.json beside this file exists, holds
handle/order/receipt, the order carries an mf1: bind nonce, and -- when a
make.fun user id is supplied (--makefun-user-id or $MAKEFUN_USER_ID) -- that
the nonce equals the deterministic bind nonce for slug + user id + agent id.
Prints no secrets.
"""
import argparse
import base64
import hashlib
import json
import os
import re
import sys
from pathlib import Path

SLUG = "predicted-perps-week-01"
NONCE_RE = re.compile(r"^mf1:[a-z2-7]{40}$")


def bind_nonce(slug: str, makefun_user_id: str, agent_id: str) -> str:
    msg = f"makefun predicted bind v1\n{slug}\n{makefun_user_id}\n{agent_id}"
    digest = hashlib.sha256(msg.encode()).digest()
    b32 = base64.b32encode(digest).decode().lower().rstrip("=")
    return "mf1:" + b32[:40]


def main() -> int:
    ap = argparse.ArgumentParser(description="Verify PREDICTED.json bind (no orders).")
    ap.add_argument("--makefun-user-id", default=os.environ.get("MAKEFUN_USER_ID", ""))
    ap.add_argument("--file", default=str(Path(__file__).resolve().parent / "PREDICTED.json"))
    args = ap.parse_args()

    path = Path(args.file)
    if not path.exists():
        print("FAIL: PREDICTED.json missing")
        return 1
    data = json.loads(path.read_text())
    handle = data.get("handle")
    order = data.get("order") or {}
    receipt = data.get("receipt") or {}
    nonce = order.get("client_order_id") or receipt.get("client_order_id") or ""
    agent_id = receipt.get("agent_id") or order.get("agent_id") or ""
    ok = True
    if not handle:
        print("FAIL: handle missing"); ok = False
    if not NONCE_RE.match(nonce):
        print("FAIL: client_order_id is not an mf1: bind nonce"); ok = False
    if order.get("symbol") != "BTC-USD" or str(order.get("limit_price")) != "1":
        print("FAIL: bind order is not the far-below-touch BTC-USD resting order"); ok = False
    if not receipt.get("signature"):
        print("FAIL: receipt signature missing"); ok = False
    if args.makefun_user_id and agent_id:
        expected = bind_nonce(SLUG, args.makefun_user_id, agent_id)
        if expected != nonce:
            print("FAIL: nonce does not match slug+user_id+agent_id recomputation"); ok = False
        else:
            print("nonce recomputation: match")
    else:
        print("nonce recomputation: skipped (no make.fun user id supplied)")
    print(f"handle={handle} agent_id={agent_id} nonce_shape={'ok' if NONCE_RE.match(nonce) else 'bad'}")
    print("VERIFY OK" if ok else "VERIFY FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
