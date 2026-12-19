"""Local order books maintained from the WebSocket stream.

Kalshi books are bids-only: YES bids and NO bids. A NO bid at p is a YES ask
at 1-p. Keeping the book locally means fire() never has to fetch it.
"""
from __future__ import annotations

import time
from decimal import Decimal


class Book:
    __slots__ = ("ticker", "yes", "no", "clock", "updated")

    def __init__(self, ticker: str):
        self.ticker = ticker
        self.yes: dict[Decimal, Decimal] = {}
        self.no: dict[Decimal, Decimal] = {}
        self.clock = -1
        self.updated = 0.0

    def load(self, yes_levels, no_levels, clock: int) -> None:
        self.yes = {Decimal(p): Decimal(q) for p, q in (yes_levels or [])}
        self.no = {Decimal(p): Decimal(q) for p, q in (no_levels or [])}
        self.clock = clock
        self.updated = time.monotonic()

    def apply(self, side: str, price: str, delta: str, clock: int) -> None:
        levels = self.yes if side == "yes" else self.no
        p = Decimal(price)
        q = levels.get(p, Decimal(0)) + Decimal(delta)
        if q <= 0:
            levels.pop(p, None)
        else:
            levels[p] = q
        self.clock = clock
        self.updated = time.monotonic()

    # ---- views ----
    def best_yes_bid(self):
        return max(self.yes) if self.yes else None

    def best_no_bid(self):
        return max(self.no) if self.no else None

    def best_yes_ask(self):
        b = self.best_no_bid()
        return (Decimal(1) - b) if b is not None else None

    def best_no_ask(self):
        b = self.best_yes_bid()
        return (Decimal(1) - b) if b is not None else None

    def yes_bid_depth_at_or_above(self, yes_price: Decimal) -> Decimal:
        """Contracts you could sell YES into (== buy NO from) at >= yes_price."""
        return sum((q for p, q in self.yes.items() if p >= yes_price), Decimal(0))


class BookManager:
    def __init__(self, on_gap=None):
        self.books: dict[str, Book] = {}
        self.last_seq: dict[int, int] = {}   # sid -> seq
        self.on_gap = on_gap
        self.gaps = 0

    def book(self, ticker: str) -> Book:
        b = self.books.get(ticker)
        if b is None:
            b = self.books[ticker] = Book(ticker)
        return b

    def _check_seq(self, sid, seq) -> bool:
        if sid is None or seq is None:
            return True
        prev = self.last_seq.get(sid)
        self.last_seq[sid] = seq
        if prev is not None and seq != prev + 1:
            self.gaps += 1
            return False
        return True

    def handle(self, m: dict) -> str | None:
        """Apply one WS message. Returns ticker touched (or None)."""
        t = m.get("type")
        msg = m.get("msg") or {}
        if t == "orderbook_snapshot":
            self._check_seq(m.get("sid"), m.get("seq"))
            b = self.book(msg["market_ticker"])
            b.load(msg.get("yes_dollars_fp"), msg.get("no_dollars_fp"), msg.get("clock", 0))
            return b.ticker
        if t == "orderbook_delta":
            ok = self._check_seq(m.get("sid"), m.get("seq"))
            tk = msg["market_ticker"]
            if not ok and self.on_gap:
                self.on_gap(m.get("sid"), tk)   # resync; book is suspect until snapshot
            self.book(tk).apply(msg["side"], msg["price_dollars"], msg["delta_fp"],
                                msg.get("clock", 0))
            return tk
        return None
