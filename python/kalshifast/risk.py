"""Local mirrors that let us skip round trips and avoid rejections.

TokenBucket  — mirrors Kalshi's write bucket so a burst is never sent when it
               would be 429'd (a rejected batch costs a full round trip and
               fills nothing).
RiskGate     — O(1) pre-trade checks: kill switch, per-market and total
               exposure, available balance, state freshness.
"""
from __future__ import annotations

import time
from collections import defaultdict


class TokenBucket:
    def __init__(self, refill_per_s: float, capacity: float):
        self.rate = refill_per_s
        self.capacity = capacity
        self.tokens = capacity
        self._t = time.monotonic()

    def _refill(self) -> None:
        now = time.monotonic()
        self.tokens = min(self.capacity, self.tokens + (now - self._t) * self.rate)
        self._t = now

    def available(self) -> float:
        self._refill()
        return self.tokens

    def try_spend(self, n: float) -> bool:
        self._refill()
        if self.tokens >= n:
            self.tokens -= n
            return True
        return False

    def penalize(self) -> None:
        """Server said 429: our mirror was optimistic. Drain it."""
        self.tokens = 0.0
        self._t = time.monotonic()


class RiskGate:
    def __init__(self, max_contracts_per_market: float, max_total_cost_usd: float,
                 max_state_age_s: float):
        self.max_per_mkt = max_contracts_per_market
        self.max_total = max_total_cost_usd
        self.max_age = max_state_age_s
        self.killed = False
        self.kill_reason = ""
        self.exposure = defaultdict(float)   # ticker -> contracts (pending + filled)
        self.total_cost = 0.0                # USD committed (pending + filled)
        self.available_usd: float | None = None
        self.state_ts: dict[str, float] = {}  # source -> monotonic last update

    def kill(self, reason: str) -> None:
        self.killed = True
        self.kill_reason = reason

    def touch(self, source: str) -> None:
        self.state_ts[source] = time.monotonic()

    def set_balance(self, usd: float) -> None:
        self.available_usd = usd
        self.touch("balance")

    @staticmethod
    def precompute(specs) -> tuple[dict, float]:
        """Do the per-order arithmetic at arm time, not fire time."""
        add = defaultdict(float)
        cost = 0.0
        for s in specs:
            add[s.ticker] += float(s.count)
            cost += s.max_cost_usd
        return dict(add), cost

    def check(self, specs, required_sources=(), pre: tuple | None = None) -> str | None:
        """Return None if OK, else a reason string. No I/O."""
        if self.killed:
            return f"killed: {self.kill_reason}"
        if required_sources:
            now = time.monotonic()
            for src in required_sources:
                ts = self.state_ts.get(src)
                if ts is None or now - ts > self.max_age:
                    return f"stale state: {src}"
        add, cost = pre if pre is not None else self.precompute(specs)
        for t, n in add.items():
            if self.exposure[t] + n > self.max_per_mkt:
                return f"per-market limit {t}"
        if self.total_cost + cost > self.max_total:
            return "total cost limit"
        if self.available_usd is not None and cost > self.available_usd:
            return "insufficient balance"
        return None

    def commit(self, specs, pre: tuple | None = None) -> None:
        add, cost = pre if pre is not None else self.precompute(specs)
        for t, n in add.items():
            self.exposure[t] += n
        self.total_cost += cost
        if self.available_usd is not None:
            self.available_usd -= cost

    def release_unfilled(self, spec, unfilled: float) -> None:
        """IOC remainder canceled -> give back reserved exposure/cash."""
        if unfilled <= 0:
            return
        frac = unfilled / float(spec.count)
        self.exposure[spec.ticker] -= unfilled
        self.total_cost -= spec.max_cost_usd * frac
        if self.available_usd is not None:
            self.available_usd += spec.max_cost_usd * frac
