"""Kalshi temperature ranges, fees, and the trade decision."""
from __future__ import annotations

import math
import re
from dataclasses import dataclass

_RANGE = re.compile(r"(-?\d+)\s*°?\s*(?:to|-|–)\s*(-?\d+)\s*°")
_BELOW = re.compile(r"(-?\d+)\s*°?\s*or\s+(?:below|lower|less)", re.I)
_ABOVE = re.compile(r"(-?\d+)\s*°?\s*or\s+(?:above|higher|more)", re.I)


def from_strikes(m: dict):
    """Inclusive integer range (lo, hi) where YES wins; None means unbounded."""
    st, f, c = m.get("strike_type"), m.get("floor_strike"), m.get("cap_strike")
    try:
        if st == "between" and f is not None and c is not None:
            return math.ceil(f), math.floor(c)
        if st == "greater" and f is not None:
            return math.floor(f) + 1, None
        if st == "greater_or_equal" and f is not None:
            return math.ceil(f), None
        if st == "less" and c is not None:
            return None, math.ceil(c) - 1
        if st == "less_or_equal" and c is not None:
            return None, math.floor(c)
    except (TypeError, ValueError):
        pass
    return None


def from_text(m: dict):
    for key in ("yes_sub_title", "subtitle", "title"):
        t = m.get(key) or ""
        if (r := _RANGE.search(t)):
            return int(r.group(1)), int(r.group(2))
        if (r := _BELOW.search(t)):
            return None, int(r.group(1))
        if (r := _ABOVE.search(t)):
            return int(r.group(1)), None
    return None


def yes_range(m: dict):
    """Range from the strike fields, cross-checked against the label. Disagreement -> None (skip)."""
    a, b = from_strikes(m), from_text(m)
    if a and b and a != b:
        return None
    return a or b


def taker_fee(price: float, count: int, multiplier: float = 1.0) -> float:
    """Kalshi general taker fee, rounded up to the cent per order. Check your series' multiplier."""
    return math.ceil(round(0.07 * multiplier * count * price * (1 - price) * 100, 6)) / 100


def _f(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


@dataclass
class Intent:
    ticker: str
    side: str            # "ask" = sell YES (same as buying NO), "bid" = buy YES
    price: float         # YES price we trade at
    count: int
    cost: float          # money at risk
    edge: float          # profit if the outcome is as the data says, after fees
    reason: str


def evaluate(market: dict, bound_f: int, cfg: dict, exposure_left: float) -> tuple[Intent | None, str]:
    """Decide on one market given the lower bound on today's official high."""
    rng = yes_range(market)
    if rng is None:
        return None, "range unclear (strike fields and label disagree or missing)"
    lo, hi = rng
    margin = cfg["margin_f"]
    cap = cfg["max_contracts_per_order"]
    mult = cfg.get("fee_multiplier", 1.0)

    if hi is not None and bound_f - margin > hi:
        # YES needs the high <= hi, but the high is already at least bound_f: YES cannot win.
        p = _f(market.get("yes_bid_dollars"))
        if not p or p <= 0:
            return None, f"range dead (high >= {bound_f}F > {hi}F) but no YES bid to sell into"
        size = _f(market.get("yes_bid_size_fp")) or cap
        per_cost = 1 - p
        n = int(min(cap, size, exposure_left // per_cost if per_cost > 0 else cap))
        if n < 1:
            return None, "exposure limit reached"
        fee = taker_fee(p, n, mult)
        edge = n * p - fee
        if edge / n < cfg["min_edge_per_contract"]:
            return None, f"dead range but edge {edge / n:.4f}/contract after fees is below minimum"
        return Intent(market["ticker"], "ask", p, n, n * per_cost, edge,
                      f"high >= {bound_f}F, range tops out at {hi}F: buy NO at {1 - p:.4f}"), "trade"

    if hi is None and lo is not None and bound_f - margin >= lo:
        # "lo or above": the high has already reached it, so YES has won.
        a = _f(market.get("yes_ask_dollars"))
        if not a or a >= 1:
            return None, f"YES locked in (high >= {bound_f}F) but no YES offer"
        if a > cfg["max_price"]:
            return None, f"YES locked in but offer {a:.4f} is above max_price"
        size = _f(market.get("yes_ask_size_fp")) or cap
        n = int(min(cap, size, exposure_left // a))
        if n < 1:
            return None, "exposure limit reached"
        fee = taker_fee(a, n, mult)
        edge = n * (1 - a) - fee
        if edge / n < cfg["min_edge_per_contract"]:
            return None, f"locked-in YES but edge {edge / n:.4f}/contract after fees is below minimum"
        return Intent(market["ticker"], "bid", a, n, n * a, edge,
                      f"high >= {bound_f}F, range starts at {lo}F: buy YES at {a:.4f}"), "trade"

    return None, "still possible"
