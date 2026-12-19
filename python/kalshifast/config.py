"""Environment and tuning configuration.

Demo is the default. Production requires BOTH env=prod and allow_live=True,
so a typo can never send real orders.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field

API_PREFIX = "/trade-api/v2"
WS_PATH = "/trade-api/ws/v2"

HOSTS = {
    # Dedicated Trade API hosts Kalshi recommends for API traders.
    "demo": {
        "rest": "https://external-api.demo.kalshi.co",
        "ws": "wss://external-api-ws.demo.kalshi.co",
    },
    "prod": {
        "rest": "https://external-api.kalshi.com",
        "ws": "wss://external-api-ws.kalshi.com",
    },
}

# V2 order endpoints (YES-leg bid/ask schema, dollar-string prices)
ORDER_PATH = API_PREFIX + "/portfolio/events/orders"
BATCH_PATH = API_PREFIX + "/portfolio/events/orders/batched"
EXCHANGE_STATUS_PATH = API_PREFIX + "/exchange/status"
BALANCE_PATH = API_PREFIX + "/portfolio/balance"
LIMITS_PATH = API_PREFIX + "/account/limits"


@dataclass
class Config:
    env: str = "demo"
    allow_live: bool = False
    key_id: str = ""
    key_path: str = ""
    rest_base: str | None = None      # override (e.g. mock server)
    ws_base: str | None = None

    # transport
    n_connections: int = 3            # warm connections; best-RTT one is used
    transport: str = "raw"            # "raw" HTTP/1.1 keep-alive (fast) | "httpx" (HTTP/2)
    http2: bool = True                # httpx transport only
    request_timeout_s: float = 2.0
    warm_interval_s: float = 15.0     # keep-alive pings (public endpoint, no write tokens)

    # pre-signing (signature covers ts+method+path, not the body)
    presign_refresh_ms: int = 100
    presign_max_age_ms: int = 1000    # older than this -> sign inline

    # hedged send: same client_order_id on 2 connections. EXPERIMENTAL —
    # duplicate-ID handling is not documented by Kalshi; verify on demo first.
    hedged_send: bool = False

    # rate limit mirror (Basic tier write: 100 tok/s, 1s burst). Update from
    # GET /account/limits at startup.
    write_refill_per_s: float = 100.0
    write_capacity: float = 100.0
    order_cost: int = 10

    # risk
    max_contracts_per_market: float = 100.0
    max_total_cost_usd: float = 50.0
    max_state_age_s: float = 5.0      # refuse to fire on stale book/balance

    extra: dict = field(default_factory=dict)

    @classmethod
    def from_env(cls) -> "Config":
        return cls(
            env=os.getenv("KALSHI_ENV", "demo"),
            allow_live=os.getenv("KALSHI_ALLOW_LIVE", "") == "yes-really",
            key_id=os.getenv("KALSHI_KEY_ID", ""),
            key_path=os.getenv("KALSHI_KEY_PATH", ""),
            rest_base=os.getenv("KALSHI_REST_BASE") or None,
            ws_base=os.getenv("KALSHI_WS_BASE") or None,
        )

    def resolve(self) -> "Config":
        if self.env not in HOSTS:
            raise ValueError(f"unknown env {self.env!r}")
        if self.env == "prod" and not self.allow_live:
            raise RuntimeError(
                "Refusing to use production: set allow_live=True "
                "(KALSHI_ALLOW_LIVE=yes-really) deliberately."
            )
        self.rest_base = self.rest_base or HOSTS[self.env]["rest"]
        self.ws_base = self.ws_base or HOSTS[self.env]["ws"]
        return self
