"""Pre-serialized order bodies.

Every order is JSON-encoded ONCE when armed. At fire time we copy the bytes
and overwrite a fixed-width client_order_id slot in place — no JSON encoding,
no dict building on the hot path.

V2 order schema (YES leg only):
  side = "bid"  -> buy YES   (== sell NO)
  side = "ask"  -> sell YES  (== buy NO)
  price = YES price as a dollar string, e.g. "0.0300"
So "buy NO at $0.97" is  side="ask", price="0.0300".
"""
from __future__ import annotations

import itertools
import os
from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

import orjson

ID_LEN = 32
_PLACEHOLDER = "X" * ID_LEN


def _dollars(p) -> str:
    d = Decimal(str(p)).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    if not (Decimal("0") < d < Decimal("1")):
        raise ValueError(f"price {p} outside (0, 1)")
    return f"{d:.4f}"


def _count(c) -> str:
    d = Decimal(str(c)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if d <= 0:
        raise ValueError("count must be > 0")
    return f"{d:.2f}"


@dataclass(frozen=True)
class OrderSpec:
    ticker: str
    side: str                      # "bid" | "ask"  (YES leg)
    yes_price: str                 # dollar string
    count: str
    time_in_force: str = "immediate_or_cancel"
    self_trade_prevention_type: str = "taker_at_cross"
    post_only: bool | None = None
    reduce_only: bool | None = None
    expiration_time: int | None = None   # unix s; GTC only
    order_group_id: str | None = None
    cancel_order_on_pause: bool | None = None

    # ---- intent helpers (think in YES/NO, emit YES-leg schema) ----
    @classmethod
    def buy_yes(cls, ticker, price, count, **kw):
        return cls(ticker, "bid", _dollars(price), _count(count), **kw)

    @classmethod
    def sell_yes(cls, ticker, price, count, **kw):
        return cls(ticker, "ask", _dollars(price), _count(count), **kw)

    @classmethod
    def buy_no(cls, ticker, no_price, count, **kw):
        return cls(ticker, "ask", _dollars(1 - Decimal(str(no_price))), _count(count), **kw)

    @classmethod
    def sell_no(cls, ticker, no_price, count, **kw):
        return cls(ticker, "bid", _dollars(1 - Decimal(str(no_price))), _count(count), **kw)

    def to_dict(self, client_order_id: str) -> dict:
        d = {
            "ticker": self.ticker,
            "side": self.side,
            "price": self.yes_price,
            "count": self.count,
            "time_in_force": self.time_in_force,
            "self_trade_prevention_type": self.self_trade_prevention_type,
            "client_order_id": client_order_id,
        }
        for k in ("post_only", "reduce_only", "expiration_time",
                  "order_group_id", "cancel_order_on_pause"):
            v = getattr(self, k)
            if v is not None:
                d[k] = v
        if self.expiration_time is not None and self.time_in_force == "immediate_or_cancel":
            raise ValueError("expiration_time cannot be combined with immediate_or_cancel")
        return d

    @property
    def max_cost_usd(self) -> float:
        """Worst-case cash at risk (excl. fees) if fully filled."""
        p = float(self.yes_price) if self.side == "bid" else 1 - float(self.yes_price)
        return p * float(self.count)


class IdGen:
    """Fixed-width, unique, sortable client order IDs: 12-hex session + 20-digit counter."""

    def __init__(self):
        self.prefix = os.urandom(6).hex()
        self._ctr = itertools.count(1)

    def next(self) -> bytes:
        return f"{self.prefix}{next(self._ctr):020d}".encode()


class BodyTemplate:
    """One pre-encoded body (single order or batch) with patchable ID slots."""

    def __init__(self, specs: list[OrderSpec], batch: bool):
        if not specs:
            raise ValueError("no orders")
        if not batch and len(specs) != 1:
            raise ValueError("single template takes exactly one spec")
        self.specs = specs
        self.batch = batch
        payload = ({"orders": [s.to_dict(_PLACEHOLDER) for s in specs]}
                   if batch else specs[0].to_dict(_PLACEHOLDER))
        raw = orjson.dumps(payload)
        needle = _PLACEHOLDER.encode()
        self.offsets: list[int] = []
        i = raw.find(needle)
        while i != -1:
            self.offsets.append(i)
            i = raw.find(needle, i + ID_LEN)
        if len(self.offsets) != len(specs):
            raise RuntimeError("placeholder collision in order fields")
        self.raw = raw
        self.n_orders = len(specs)
        self.max_cost_usd = sum(s.max_cost_usd for s in specs)

    def render(self, ids: list[bytes]) -> bytes:
        buf = bytearray(self.raw)
        for off, cid in zip(self.offsets, ids):
            buf[off:off + ID_LEN] = cid
        return bytes(buf)
