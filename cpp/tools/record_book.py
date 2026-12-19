"""Records a real Kalshi order book for the replay, by polling Get Market Orderbook.

    python3 record_book.py TICKER SECONDS > book.jsonl

One JSON line per snapshot: {"t": local ms, "yes": [[price, size], ...], "no": [[price, size], ...]}
Prices are dollar strings, sizes are contract-count strings, exactly as Kalshi returns them.
Polls 5 times a second (10 tokens each, well inside the Basic read budget of 200/s).
Pick a liquid market so the top of the book actually moves.
"""
import json
import sys
import time

import requests

from kalshi_auth import API, base_url, env_name, signer_from_env

HZ = 5


def main():
    if len(sys.argv) != 3:
        raise SystemExit("usage: record_book.py TICKER SECONDS")
    ticker, secs = sys.argv[1], float(sys.argv[2])
    signer = signer_from_env(required=False)  # orderbook may be public; sign if a key is set
    path = f"{API}/markets/{ticker}/orderbook?depth=8"
    s = requests.Session()
    print(f"recording {ticker} on {env_name()} for {secs:.0f} s", file=sys.stderr)
    end, n = time.time() + secs, 0
    while time.time() < end:
        start = time.time()
        h = signer.headers("GET", path) if signer else {}
        r = s.get(base_url() + path, headers=h, timeout=5)
        if r.status_code == 429:
            time.sleep(1)
            continue
        if r.status_code != 200:
            raise SystemExit(f"HTTP {r.status_code}: {r.text}")
        ob = r.json().get("orderbook_fp", {})
        print(json.dumps({"t": int(start * 1000), "yes": ob.get("yes_dollars") or [], "no": ob.get("no_dollars") or []}),
              flush=True)
        n += 1
        time.sleep(max(0.0, 1 / HZ - (time.time() - start)))
    print(f"{n} snapshots", file=sys.stderr)


if __name__ == "__main__":
    main()
