"""Naive Python baseline for the benchmark: the way most first Kalshi bots are written.

A new HTTPS connection per request (plain requests.post, no Session) and whichever key
you give it (RSA is the common default). Same create + cancel loop and CSV columns as
`kalshi-fast --bench`, so the two can be compared directly.

    KALSHI_KEY_ID=... KALSHI_KEY_PATH=key.pem python3 py_baseline.py TICKER N > py.csv
"""
import json
import sys
import time
import uuid

import requests

from kalshi_auth import API, base_url, env_name, signer_from_env

ORDERS = API + "/portfolio/events/orders"
WARMUP = 5


def main():
    if len(sys.argv) != 3:
        raise SystemExit("usage: py_baseline.py TICKER N")
    ticker, n = sys.argv[1], int(sys.argv[2])
    signer = signer_from_env()
    base = base_url()
    print(f"python baseline on {env_name()} with {signer.kind} key: {n} orders + {WARMUP} warmup", file=sys.stderr)
    print("i,op,warmup,http_status,sign_us,build_us,write_us,wait_us,total_us,exchange_ts_ms,local_ms")

    def row(i, op, status, sign_us, build_us, total_us, body):
        try:
            ts = int(json.loads(body).get("ts_ms", 0))
        except ValueError:
            ts = 0
        wait_us = total_us - sign_us - build_us  # connect + TLS + wire + Kalshi + parse
        print(f"{i},{op},{int(i < WARMUP)},{status},{sign_us:.1f},{build_us:.1f},0,{wait_us:.1f},{total_us:.1f},{ts},{int(time.time()*1000)}",
              flush=True)

    stuck = 0
    for i in range(n + WARMUP):
        start = time.perf_counter()
        t0 = time.perf_counter()
        body = json.dumps({
            "ticker": ticker, "side": "bid", "price": "0.0100", "count": "1.00",
            "time_in_force": "good_till_canceled", "self_trade_prevention_type": "taker_at_cross",
            "post_only": True, "client_order_id": f"py-{uuid.uuid4().hex[:16]}",
        })
        t1 = time.perf_counter()
        h = signer.headers("POST", ORDERS)
        t2 = time.perf_counter()
        h["Content-Type"] = "application/json"
        r = requests.post(base + ORDERS, data=body, headers=h, timeout=10)
        t3 = time.perf_counter()
        row(i, "create", r.status_code, (t2 - t1) * 1e6, (t1 - t0) * 1e6, (t3 - t0) * 1e6, r.text)
        if r.status_code == 429:
            time.sleep(1)
            continue
        if r.status_code != 201:
            print(f"create {i} failed: HTTP {r.status_code} {r.text}", file=sys.stderr)
            if r.status_code in (401, 403):
                sys.exit(1)
            continue
        oid = r.json()["order_id"]
        path = f"{ORDERS}/{oid}?market_ticker={ticker}"
        t0 = time.perf_counter()
        h = signer.headers("DELETE", path)
        t1 = time.perf_counter()
        c = requests.delete(base + path, headers=h, timeout=10)
        t2 = time.perf_counter()
        if c.status_code != 200:
            print(f"CANCEL FAILED for order {oid} (HTTP {c.status_code}): cancel it by hand", file=sys.stderr)
            stuck += 1
        else:
            row(i, "cancel", c.status_code, (t1 - t0) * 1e6, 0.0, (t2 - t0) * 1e6, c.text)
        if (i + 1) % 25 == 0:
            print(f"{i + 1}/{n + WARMUP}", file=sys.stderr)
        time.sleep(max(0.0, 0.25 - (time.perf_counter() - start)))
    if stuck:
        print(f"{stuck} order(s) may still be resting; check your open orders", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
