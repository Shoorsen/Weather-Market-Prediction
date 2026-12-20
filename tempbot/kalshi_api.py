"""Kalshi REST client for the bot: one kept-alive session, signed requests, rate limiting."""
from __future__ import annotations

import json
import time

import requests

from kalshi_auth import API, base_url

ORDERS = "/portfolio/events/orders"


class Bucket:
    """Token bucket matching Kalshi's: each request costs 10 tokens."""

    def __init__(self, per_s: float):
        self.rate, self.cap, self.tok, self.t = per_s, per_s, per_s, time.monotonic()

    def take(self, n: float = 10):
        while True:
            now = time.monotonic()
            self.tok = min(self.cap, self.tok + (now - self.t) * self.rate)
            self.t = now
            if self.tok >= n:
                self.tok -= n
                return
            time.sleep((n - self.tok) / self.rate)


class Kalshi:
    def __init__(self, signer, write_per_s: float = 100, read_per_s: float = 100):
        self.s = requests.Session()
        self.s.headers["User-Agent"] = "kalshi-fast-tempbot/1.0"
        self.signer = signer
        self.base = base_url()
        self.w, self.r = Bucket(write_per_s), Bucket(read_per_s)

    def _req(self, method, path, params=None, body=None, write=False):
        for attempt in range(2):
            (self.w if write else self.r).take()
            h = dict(self.signer.headers(method, API + path)) if self.signer else {}
            if body is not None:
                h["Content-Type"] = "application/json"
            r = self.s.request(method, self.base + API + path, params=params, headers=h, timeout=10,
                               data=json.dumps(body) if body is not None else None)
            if r.status_code != 429 or attempt:
                return r
            time.sleep(1.0)       # rate limited: wait for the exchange's bucket to refill, retry once

    def get(self, path, params=None):
        r = self._req("GET", path, params)
        r.raise_for_status()
        return r.json()

    def _paged(self, path, key, params):
        out, cursor = [], None
        for _ in range(20):
            q = dict(params)
            if cursor:
                q["cursor"] = cursor
            d = self.get(path, q)
            out += d.get(key) or []
            cursor = d.get("cursor")
            if not cursor:
                break
        return out

    # --- market data ---
    def weather_series(self):
        return self._paged("/series", "series", {"category": "Climate and Weather"})

    def open_events(self, series_ticker):
        return self.get("/events", {"series_ticker": series_ticker, "status": "open",
                                    "with_nested_markets": "true"}).get("events") or []

    def markets(self, event_ticker):
        return self.get("/markets", {"event_ticker": event_ticker, "limit": 100}).get("markets") or []

    # --- portfolio ---
    def resting_orders(self):
        return self._paged("/portfolio/orders", "orders", {"status": "resting", "limit": 1000})

    def positions(self):
        return self._paged("/portfolio/positions", "market_positions", {"count_filter": "position", "limit": 1000})

    def balance(self) -> float:
        """Available cash in dollars."""
        b = self.get("/portfolio/balance")
        if b.get("balance_dollars") is not None:
            return float(b["balance_dollars"])
        return float(b["balance"]) / 100

    def place(self, ticker, side, price, count, tif, post_only, client_order_id):
        body = {"ticker": ticker, "side": side, "price": f"{price:.4f}", "count": f"{int(count)}.00",
                "time_in_force": tif, "self_trade_prevention_type": "taker_at_cross",
                "client_order_id": client_order_id}
        if post_only:
            body["post_only"] = True
        r = self._req("POST", ORDERS, body=body, write=True)
        return r.status_code, _json(r)

    def cancel(self, order_id, ticker):
        r = self._req("DELETE", f"{ORDERS}/{order_id}", params={"market_ticker": ticker}, write=True)
        return r.status_code, _json(r)


def _json(r):
    try:
        return r.json()
    except ValueError:
        return {"text": r.text[:300]}
