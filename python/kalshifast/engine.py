"""FastOrderEngine — the hot path.

    arm(key, specs)   # slow, once: validate, JSON-encode, compute cost/tokens
    fire(key)         # fast: O(1) checks -> patch ID bytes -> cached headers -> send

Everything that can be done before the signal is done in arm()/start().
"""
from __future__ import annotations

import asyncio
import gc
import logging
import time
from dataclasses import dataclass, field

import orjson

from .auth import PresignCache, Signer
from .config import BATCH_PATH, EXCHANGE_STATUS_PATH, ORDER_PATH, Config
from .latency import LatencyRecorder
from .risk import RiskGate, TokenBucket
from .templates import BodyTemplate, IdGen, OrderSpec
from .transport import ConnectionPool

log = logging.getLogger("kalshifast.engine")


@dataclass
class Armed:
    key: str
    template: BodyTemplate
    path: str
    tokens: int
    specs: list[OrderSpec]
    required_sources: tuple = ()
    pre: tuple = ()          # (per-ticker contract adds, max cost) computed at arm time


@dataclass
class OrderResult:
    client_order_id: str
    order_id: str | None = None
    fill_count: float = 0.0
    remaining_count: float = 0.0
    avg_price: str | None = None
    avg_fee: str | None = None
    exch_ts_ms: int | None = None
    error: dict | None = None


@dataclass
class FireResult:
    key: str
    ok: bool
    reason: str = ""
    status: int = 0
    conn_id: int = -1
    total_us: float = 0.0
    network_us: float = 0.0
    orders: list[OrderResult] = field(default_factory=list)


class FastOrderEngine:
    def __init__(self, cfg: Config, signer: Signer):
        self.cfg = cfg.resolve()
        self.signer = signer
        self.pool = ConnectionPool(cfg.rest_base, n=cfg.n_connections,
                                   transport=cfg.transport, http2=cfg.http2,
                                   timeout_s=cfg.request_timeout_s,
                                   warm_path=EXCHANGE_STATUS_PATH,
                                   warm_interval_s=cfg.warm_interval_s)
        self.presign = PresignCache(signer, [("POST", ORDER_PATH), ("POST", BATCH_PATH)],
                                    cfg.presign_refresh_ms, cfg.presign_max_age_ms)
        self.bucket = TokenBucket(cfg.write_refill_per_s, cfg.write_capacity)
        self.risk = RiskGate(cfg.max_contracts_per_market, cfg.max_total_cost_usd,
                             cfg.max_state_age_s)
        self.ids = IdGen()
        self.lat = LatencyRecorder()
        self.armed: dict[str, Armed] = {}
        self.background: set[asyncio.Task] = set()

    # ------------------------------------------------------------ lifecycle
    async def start(self) -> None:
        await self.pool.warm()
        self.pool.start()
        self.presign.start()
        gc.collect()
        gc.freeze()   # move startup objects out of GC tracking -> shorter pauses

    async def close(self) -> None:
        await self.presign.stop()
        for t in list(self.background):
            t.cancel()
        await self.pool.close()

    # ------------------------------------------------------------ arming
    def arm(self, key: str, specs: list[OrderSpec], batch: bool | None = None,
            required_sources: tuple = ()) -> Armed:
        """Pre-build a body. One spec -> single endpoint; several -> batch
        (one signature, one round trip). Pass batch=False with one spec only."""
        if batch is None:
            batch = len(specs) > 1
        tpl = BodyTemplate(specs, batch=batch)
        tokens = self.cfg.order_cost * tpl.n_orders
        if tokens > self.bucket.capacity:
            raise ValueError(f"{key}: needs {tokens} tokens > bucket capacity "
                             f"{self.bucket.capacity}; split it")
        a = Armed(key, tpl, BATCH_PATH if batch else ORDER_PATH, tokens, specs,
                  required_sources, RiskGate.precompute(specs))
        self.armed[key] = a
        return a

    def disarm(self, key: str) -> None:
        self.armed.pop(key, None)

    # ------------------------------------------------------------ hot path
    async def fire(self, key: str) -> FireResult:
        t0 = time.perf_counter_ns()
        a = self.armed.get(key)
        if a is None:
            return FireResult(key, False, "not armed")

        reason = self.risk.check(a.specs, a.required_sources, a.pre)
        if reason is None and not self.bucket.try_spend(a.tokens):
            reason = "rate limit (local mirror)"
        if reason:
            return FireResult(key, False, reason)
        self.risk.commit(a.specs, a.pre)
        t1 = time.perf_counter_ns()

        ids = [self.ids.next() for _ in range(a.template.n_orders)]
        body = a.template.render(ids)
        headers = self.presign.get("POST", a.path)
        t2 = time.perf_counter_ns()

        if self.cfg.hedged_send and len(self.pool.conns) >= 2:
            (status, content, cid, t_sent, t_ack), loser = \
                await self.pool.post_hedged(a.path, body, headers)
            if not (200 <= status < 300):
                # first answer may be the duplicate-rejection of the copy that
                # actually landed first; wait for the other one.
                status2, content2, cid2, t_sent2, t_ack2 = await loser
                if 200 <= status2 < 300:
                    status, content, cid, t_ack = status2, content2, cid2, t_ack2
            else:
                self._bg(self._log_loser(loser))
        else:
            conn = self.pool.ranked()[0]
            status, content, cid, t_sent, t_ack = await self.pool.post(conn, a.path, body, headers)

        res = self._parse(key, a, ids, status, content)
        res.conn_id = cid
        res.total_us = (t_ack - t0) / 1000
        res.network_us = (t_ack - t_sent) / 1000
        exch = res.orders[0].exch_ts_ms if res.orders else None
        self.lat.record(t0, t1, t2, t_sent, t_ack, cid, status, exch)
        return res

    # ------------------------------------------------------------ helpers
    def _parse(self, key, a: Armed, ids, status, content) -> FireResult:
        cids = [i.decode() for i in ids]
        if status == 429:
            self.bucket.penalize()
        try:
            data = orjson.loads(content) if content else {}
        except orjson.JSONDecodeError:
            data = {"error": {"message": content[:200].decode(errors="replace")}}

        ok = 200 <= status < 300
        items = data.get("orders") if a.template.batch else [data.get("order", data)]
        results: list[OrderResult] = []
        for i, spec in enumerate(a.specs):
            it = (items[i] if items and i < len(items) else {}) if ok else {}
            err = it.get("error") if ok else (data.get("error") or {"status": status})
            fill = float(it.get("fill_count") or 0)
            r = OrderResult(cids[i], it.get("order_id"), fill,
                            float(it.get("remaining_count") or 0),
                            it.get("average_fill_price"), it.get("average_fee_paid"),
                            it.get("ts_ms"), err)
            results.append(r)
            # IOC/FOK remainder is dead -> release reserved exposure/cash.
            if spec.time_in_force != "good_till_canceled" or err:
                self.risk.release_unfilled(spec, float(spec.count) - fill)
        if not ok:
            reason = f"http {status}"
        elif any(r.error for r in results):
            reason = "partial errors"
        else:
            reason = ""
        return FireResult(key, ok and not reason, reason, status, orders=results)

    def _bg(self, coro):
        t = asyncio.ensure_future(coro)
        self.background.add(t)
        t.add_done_callback(self.background.discard)

    async def _log_loser(self, fut):
        try:
            status, content, cid, *_ = await fut
            log.debug("hedge loser conn=%s status=%s body=%s", cid, status, content[:120])
        except Exception as e:  # noqa: BLE001
            log.debug("hedge loser error %r", e)

    # ------------------------------------------------------------ startup syncs (off hot path)
    async def _get(self, path: str) -> dict:
        conn = self.pool.ranked()[0]
        status, content = await conn.request("GET", path, self.signer.headers("GET", path), None)
        if status != 200:
            raise RuntimeError(f"GET {path} -> {status}: {content[:200]!r}")
        return orjson.loads(content)

    async def sync_limits(self) -> dict:
        """Point the local token-bucket mirror at your real tier.
        Field names parsed defensively — print the response once and adjust."""
        from .config import LIMITS_PATH
        d = await self._get(LIMITS_PATH)
        w = d.get("write") or d.get("write_limits") or {}
        rate = w.get("refill_rate") or w.get("tokens_per_second") or d.get("write_refill_rate")
        cap = w.get("capacity") or w.get("bucket_capacity") or d.get("write_capacity")
        if rate:
            self.bucket.rate = float(rate)
        if cap:
            self.bucket.capacity = self.bucket.tokens = float(cap)
        return d

    async def sync_balance(self) -> float:
        """Available cash for the insufficient-balance pre-check (own 1/s bucket)."""
        from .config import BALANCE_PATH
        d = await self._get(BALANCE_PATH)
        usd = float(d["balance_dollars"]) if "balance_dollars" in d else d.get("balance", 0) / 100
        self.risk.set_balance(usd)
        return usd

    # ------------------------------------------------------------ fills & control
    def on_fill(self, msg: dict) -> None:
        """Wire to MarketDataClient(on_fill=...). Fills already counted as
        committed exposure at fire time; nothing to do on the hot path."""
        log.debug("fill %s", msg)

    def kill(self, reason: str = "manual") -> None:
        self.risk.kill(reason)
        self.armed.clear()

    async def cancel(self, order_id: str):
        """Cancel one resting order. Path is per-order, so it is signed inline
        (Ed25519: tens of µs). Verify the V2 cancel path in Kalshi's docs."""
        path = f"{ORDER_PATH}/{order_id}"
        conn = self.pool.ranked()[0]
        h = self.signer.headers("DELETE", path)
        return await conn.request("DELETE", path, h, None)
