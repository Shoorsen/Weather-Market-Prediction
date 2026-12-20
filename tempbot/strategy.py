"""Turns a probability for one range into orders: quotes around it, takes clear mispricings.

Prices are YES prices. "bid" buys YES, "ask" sells YES (which closes a YES position or
opens NO). The bot rests a bid below its fair value and an ask above it, each with an
edge buffer plus Kalshi's maker fee, leans both toward reducing any position it holds,
and only crosses the spread when the market is off by more than take_edge plus the
taker fee.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass

_RANGE = re.compile(r"(-?\d+)\s*°?\s*(?:to|-|–)\s*(-?\d+)\s*°")
_BELOW = re.compile(r"(-?\d+)\s*°?\s*or\s+(?:below|lower|less)", re.I)
_ABOVE = re.compile(r"(-?\d+)\s*°?\s*or\s+(?:above|higher|more)", re.I)


def yes_range(m: dict):
    """Inclusive whole-degree range (lo, hi) where YES wins; None = unbounded. Skip (None) if unclear."""
    st, f, c = m.get("strike_type"), m.get("floor_strike"), m.get("cap_strike")
    a = None
    try:
        if st == "between" and f is not None and c is not None:
            a = (math.ceil(f), math.floor(c))
        elif st == "greater" and f is not None:
            a = (math.floor(f) + 1, None)
        elif st == "greater_or_equal" and f is not None:
            a = (math.ceil(f), None)
        elif st == "less" and c is not None:
            a = (None, math.ceil(c) - 1)
        elif st == "less_or_equal" and c is not None:
            a = (None, math.floor(c))
    except (TypeError, ValueError):
        a = None
    b = None
    t = m.get("yes_sub_title") or m.get("subtitle") or ""
    if (r := _RANGE.search(t)):
        b = (int(r.group(1)), int(r.group(2)))
    elif (r := _BELOW.search(t)):
        b = (None, int(r.group(1)))
    elif (r := _ABOVE.search(t)):
        b = (int(r.group(1)), None)
    if a and b and a != b:
        return None
    return a or b


def fee(p: float, rate: float) -> float:
    return rate * p * (1 - p)


def _f(v):
    try:
        x = float(v)
        return x if x > 0 else None
    except (TypeError, ValueError):
        return None


def cents_down(x):
    return math.floor(round(x * 100, 6)) / 100


def cents_up(x):
    return math.ceil(round(x * 100, 6)) / 100


@dataclass
class Plan:
    bid: tuple[float, int] | None = None     # resting buy YES (price, size)
    ask: tuple[float, int] | None = None     # resting sell YES
    take: tuple[str, float, int] | None = None  # immediate: ("bid"|"ask", price, size)
    fair: float = 0.0
    note: str = ""


def plan(m: dict, p: float, pos: int, cfg: dict, reduce_only: bool = False) -> Plan:
    mult = cfg.get("fee_multiplier", 1.0)
    maker, taker = 0.0175 * mult, 0.07 * mult
    max_pos, size = cfg["max_position"], cfg["quote_size"]
    fair = min(0.999, max(0.001, p - cfg["inventory_skew"] * pos / max_pos))
    out = Plan(fair=fair)
    best_bid, best_ask = _f(m.get("yes_bid_dollars")), _f(m.get("yes_ask_dollars"))
    if best_ask is not None and best_ask >= 1:
        best_ask = None
    bid_sz, ask_sz = _f(m.get("yes_bid_size_fp")) or 0, _f(m.get("yes_ask_size_fp")) or 0

    can_buy = pos < max_pos and (not reduce_only or pos < 0)
    can_sell = pos > -max_pos and (not reduce_only or pos > 0)
    room_buy = max_pos - pos if not reduce_only else -pos
    room_sell = max_pos + pos if not reduce_only else pos

    # take clear mispricings first
    if can_buy and best_ask is not None and best_ask <= fair - cfg["take_edge"] - fee(best_ask, taker):
        n = int(min(size, room_buy, ask_sz or size))
        if n >= 1:
            out.take = ("bid", best_ask, n)
            out.note = f"buy: ask {best_ask:.2f} vs fair {fair:.3f}"
    elif can_sell and best_bid is not None and best_bid >= fair + cfg["take_edge"] + fee(best_bid, taker):
        n = int(min(size, room_sell, bid_sz or size))
        if n >= 1:
            out.take = ("ask", best_bid, n)
            out.note = f"sell: bid {best_bid:.2f} vs fair {fair:.3f}"

    # resting quotes, never crossing the book
    if can_buy:
        px = cents_down(fair - cfg["edge"] - fee(fair, maker))
        if best_ask is not None:
            px = min(px, round(best_ask - 0.01, 2))
        if px >= 0.01 and room_buy >= 1:
            out.bid = (px, int(min(size, room_buy)))
    if can_sell:
        px = cents_up(fair + cfg["edge"] + fee(fair, maker))
        if best_bid is not None:
            px = max(px, round(best_bid + 0.01, 2))
        if px <= 0.99 and room_sell >= 1:
            out.ask = (px, int(min(size, room_sell)))
    return out


def exit_check(m: dict, pos: int, avg_cost: float | None, cfg: dict, own_price: float | None = None):
    """Sell what we hold at today's price when it locks in enough profit (take_profit) or caps a
    loss (stop_loss), whatever the model thinks. Both are dollars per contract after the taker
    fee; 0 turns a rule off. own_price is our own best resting order on the side we would trade
    into (our bid when holding YES, our ask when holding NO): unless someone else offers a better
    price, the trade could hit our own order and Kalshi would cancel it as a self-trade, so we wait.
    Returns ("bid"|"ask", price, size, reason) or None."""
    tp, sl = cfg.get("take_profit", 0) or 0, cfg.get("stop_loss", 0) or 0
    if not pos or avg_cost is None or not (tp or sl):
        return None
    rate = 0.07 * cfg.get("fee_multiplier", 1.0)
    if pos > 0:                                   # hold YES: sell into the best YES bid
        px, size = _f(m.get("yes_bid_dollars")), _f(m.get("yes_bid_size_fp"))
        if px is None or (own_price is not None and px <= own_price + 1e-9):
            return None
        gain = px - avg_cost - fee(px, rate)
        side = "ask"
    else:                                         # hold NO: buy YES at the best ask to close
        px, size = _f(m.get("yes_ask_dollars")), _f(m.get("yes_ask_size_fp"))
        if px is None or (own_price is not None and px >= own_price - 1e-9):
            return None
        gain = (1 - px) - avg_cost - fee(px, rate)
        side = "bid"
    n = min(abs(pos), int(size or abs(pos)))
    if n < 1:
        return None
    if tp and gain >= tp:
        return side, px, n, f"take profit: {gain:+.2f}/contract vs cost {avg_cost:.2f}"
    if sl and gain <= -sl:
        return side, px, n, f"stop loss: {gain:+.2f}/contract vs cost {avg_cost:.2f}"
    return None
