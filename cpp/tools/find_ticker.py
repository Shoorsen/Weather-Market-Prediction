"""Picks an open daily-high temperature market where a 1-cent bid will rest, not trade.

    python3 find_ticker.py            # prints one ticker on stdout, details on stderr

Rules: market open, closes at least 2 hours from now (so it can't close mid-demo), and
its best YES offer is above 2 cents (so the benchmark's 1-cent post-only bids rest).
Among those it prefers the highest YES offer (fewest sellers), then the market that
closes soonest. Uses the public market list; no API key needed.
"""
import os
import sys
from datetime import datetime, timedelta, timezone

import requests

SERIES = ["KXHIGHMIA", "KXHIGHNY", "KXHIGHCHI", "KXHIGHAUS", "KXHIGHDEN", "KXHIGHPHIL", "KXHIGHLAX"]
BASE = os.environ.get("KALSHI_TEST_BASE", "https://external-api.demo.kalshi.co").rstrip("/")
if os.environ.get("KALSHI_ENV") == "prod" and "KALSHI_TEST_BASE" not in os.environ:
    BASE = "https://external-api.kalshi.com"


def f(v, default):
    try:
        return float(v)
    except (TypeError, ValueError):
        return default


def main():
    now = datetime.now(timezone.utc)
    picks = []
    for s in SERIES:
        try:
            r = requests.get(f"{BASE}/trade-api/v2/markets", params={"series_ticker": s, "status": "open", "limit": 200},
                             timeout=10)
            r.raise_for_status()
        except requests.RequestException as e:
            print(f"  {s}: skipped ({e.__class__.__name__})", file=sys.stderr)
            continue
        for m in r.json().get("markets", []):
            close = m.get("close_time")
            if not close or datetime.fromisoformat(close.replace("Z", "+00:00")) < now + timedelta(hours=2):
                continue
            ask = f(m.get("yes_ask_dollars"), 1.0) or 1.0   # no offer at all counts as $1
            if ask <= 0.02:
                continue
            picks.append((-ask, close, m["ticker"], m.get("yes_sub_title") or "", ask))
        if picks:
            break   # first city with a usable market is enough
    if not picks:
        print("No open temperature market found where a 1-cent bid would rest. Set TICKER by hand.", file=sys.stderr)
        sys.exit(1)
    picks.sort()
    _, close, ticker, label, ask = picks[0]
    print(f"  picked {ticker} ({label}), YES offer ${ask:.2f}, closes {close}", file=sys.stderr)
    print(ticker)


if __name__ == "__main__":
    main()
