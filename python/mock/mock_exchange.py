"""Local mock of the Kalshi endpoints kalshifast uses — for tests and benchmarks.

It enforces the things that matter for correctness:
  * signature verification (timestamp + METHOD + path, Ed25519 or RSA-PSS)
  * timestamp freshness window
  * write token bucket -> 429 {"error": "too many requests"}
  * duplicate client_order_id -> 409  (ASSUMED behaviour; verify on demo!)
  * simple matching against a configurable resting book
  * WebSocket: orderbook snapshot/deltas (with an optional injected seq gap) + fills

Run standalone:  python -m mock.mock_exchange --pub key.pub --port 8765
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import time
import uuid

import orjson
from aiohttp import WSMsgType, web
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

_PSS = padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH)


class MockExchange:
    def __init__(self, pubkey, key_id="test-key", ts_window_ms=5000,
                 refill_per_s=100.0, capacity=100.0, latency_ms=0.0,
                 book: dict | None = None, inject_gap=False):
        self.pub = pubkey
        self.key_id = key_id
        self.ts_window_ms = ts_window_ms
        self.rate, self.cap = refill_per_s, capacity
        self.tokens, self._t = capacity, time.monotonic()
        self.latency_s = latency_ms / 1000
        # ticker -> {"yes": {price: qty}, "no": {...}}  (strings, dollars)
        self.book = book or {}
        self.seen_ids: set[str] = set()
        self.orders: list[dict] = []
        self.inject_gap = inject_gap
        self.ws_clients: list[web.WebSocketResponse] = []
        self.resync_requests = 0
        self.stats = {"ok": 0, "401": 0, "409": 0, "429": 0}

    # ---------------------------------------------------------- auth
    def _verify(self, request) -> bool:
        h = request.headers
        if h.get("KALSHI-ACCESS-KEY") != self.key_id:
            return False
        ts = h.get("KALSHI-ACCESS-TIMESTAMP", "")
        if not ts.isdigit() or abs(time.time() * 1000 - int(ts)) > self.ts_window_ms:
            return False
        msg = (ts + request.method + request.path).encode()
        try:
            sig = base64.b64decode(h.get("KALSHI-ACCESS-SIGNATURE", ""))
            if isinstance(self.pub, Ed25519PublicKey):
                self.pub.verify(sig, msg)
            else:
                self.pub.verify(sig, msg, _PSS, hashes.SHA256())
            return True
        except Exception:  # noqa: BLE001
            return False

    def _spend(self, n) -> bool:
        now = time.monotonic()
        self.tokens = min(self.cap, self.tokens + (now - self._t) * self.rate)
        self._t = now
        if self.tokens >= n:
            self.tokens -= n
            return True
        return False

    # ---------------------------------------------------------- matching
    def _match(self, o: dict) -> dict:
        cid = o.get("client_order_id")
        if cid and cid in self.seen_ids:
            self.stats["409"] += 1
            return {"client_order_id": cid,
                    "error": {"code": "duplicate_client_order_id", "message": "duplicate"}}
        if cid:
            self.seen_ids.add(cid)
        price, count = float(o["price"]), float(o["count"])
        bk = self.book.setdefault(o["ticker"], {"yes": {}, "no": {}})
        filled = 0.0
        notional = 0.0
        if o["side"] == "bid":          # buy YES: cross NO bids where yes+no >= 1
            levels, cross = bk["no"], lambda p: price + p >= 1 - 1e-9
            fill_px = lambda p: 1 - p
        else:                           # sell YES (buy NO): cross YES bids >= price
            levels, cross = bk["yes"], lambda p: p >= price - 1e-9
            fill_px = lambda p: p
        for p_str in sorted(levels, key=float, reverse=True):
            p = float(p_str)
            if filled >= count or not cross(p):
                break
            take = min(count - filled, float(levels[p_str]))
            filled += take
            notional += take * fill_px(p)
            left = float(levels[p_str]) - take
            if left <= 0:
                del levels[p_str]
            else:
                levels[p_str] = f"{left:.2f}"
        oid = str(uuid.uuid4())
        rec = {"order_id": oid, "client_order_id": cid, "fill_count": f"{filled:.2f}",
               "remaining_count": f"{(count - filled if o['time_in_force'] == 'good_till_canceled' else 0):.2f}",
               "ts_ms": int(time.time() * 1000)}
        if filled:
            px = notional / filled
            rec["average_fill_price"] = f"{px:.4f}"
            fee = 0.07 * px * (1 - px)
            rec["average_fee_paid"] = f"{fee:.6f}"
            self._broadcast_fill(o, rec, px, filled)
        self.orders.append({**o, **rec})
        self.stats["ok"] += 1
        return rec

    # ---------------------------------------------------------- REST handlers
    async def status(self, request):
        return web.json_response({"exchange_active": True, "trading_active": True})

    async def create(self, request):
        if self.latency_s:
            await asyncio.sleep(self.latency_s)
        if not self._verify(request):
            self.stats["401"] += 1
            return web.json_response({"error": {"code": "unauthorized"}}, status=401)
        body = orjson.loads(await request.read())
        batch = "orders" in body
        orders = body["orders"] if batch else [body]
        if not self._spend(10 * len(orders)):
            self.stats["429"] += 1
            return web.json_response({"error": "too many requests"}, status=429)
        results = [self._match(o) for o in orders]
        if batch:
            return web.json_response({"orders": results}, status=201)
        r = results[0]
        if r.get("error"):
            return web.json_response({"error": r["error"]}, status=409)
        return web.json_response(r, status=201)

    # ---------------------------------------------------------- WebSocket
    def _broadcast_fill(self, o, rec, px, filled):
        side_yes = o["side"] == "bid"
        yes_px = px if side_yes else px
        msg = {"type": "fill", "sid": 99, "msg": {
            "trade_id": str(uuid.uuid4()), "order_id": rec["order_id"],
            "client_order_id": rec["client_order_id"], "market_ticker": o["ticker"],
            "book_side": o["side"], "yes_price_dollars": f"{yes_px:.4f}",
            "count_fp": f"{filled:.2f}", "ts_ms": rec["ts_ms"], "is_taker": True}}
        data = orjson.dumps(msg).decode()
        for ws in list(self.ws_clients):
            asyncio.ensure_future(ws.send_str(data))

    async def ws(self, request):
        if not self._verify(request):
            return web.Response(status=401)
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.ws_clients.append(ws)
        seq = {"n": 0}

        async def send(sid, typ, msg, bump=1):
            seq["n"] += bump
            await ws.send_str(orjson.dumps({"type": typ, "sid": sid, "seq": seq["n"],
                                            "msg": msg}).decode())
        try:
            async for m in ws:
                if m.type != WSMsgType.TEXT:
                    continue
                cmd = orjson.loads(m.data)
                p = cmd.get("params", {})
                if cmd.get("cmd") == "subscribe" and "orderbook_delta" in p.get("channels", []):
                    for tk in p.get("market_tickers", []):
                        bk = self.book.get(tk, {"yes": {}, "no": {}})
                        await send(1, "orderbook_snapshot", {
                            "market_ticker": tk, "clock": 1,
                            "yes_dollars_fp": [[k, v] for k, v in bk["yes"].items()],
                            "no_dollars_fp": [[k, v] for k, v in bk["no"].items()]})
                        await send(1, "orderbook_delta", {
                            "market_ticker": tk, "clock": 2, "price_dollars": "0.0500",
                            "delta_fp": "10.00", "side": "yes"})
                        # optional gap: skip a seq number
                        await send(1, "orderbook_delta", {
                            "market_ticker": tk, "clock": 3, "price_dollars": "0.0500",
                            "delta_fp": "5.00", "side": "yes"},
                            bump=2 if self.inject_gap else 1)
                elif cmd.get("cmd") == "update_subscription" and p.get("action") == "get_snapshot":
                    self.resync_requests += 1
                    for tk in p.get("market_tickers", []):
                        bk = self.book.get(tk, {"yes": {}, "no": {}})
                        await send(1, "orderbook_snapshot", {
                            "market_ticker": tk, "clock": 10,
                            "yes_dollars_fp": [[k, v] for k, v in bk["yes"].items()],
                            "no_dollars_fp": [[k, v] for k, v in bk["no"].items()]})
        finally:
            self.ws_clients.remove(ws)
        return ws

    def app(self) -> web.Application:
        app = web.Application()
        app.router.add_get("/trade-api/v2/exchange/status", self.status)
        app.router.add_post("/trade-api/v2/portfolio/events/orders", self.create)
        app.router.add_post("/trade-api/v2/portfolio/events/orders/batched", self.create)
        app.router.add_get("/trade-api/ws/v2", self.ws)
        return app


async def serve(mock: MockExchange, port: int):
    runner = web.AppRunner(mock.app(), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", port)
    await site.start()
    return runner


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--pub", required=True)
    ap.add_argument("--port", type=int, default=8765)
    a = ap.parse_args()
    with open(a.pub, "rb") as f:
        pub = serialization.load_pem_public_key(f.read())
    m = MockExchange(pub)

    async def main():
        await serve(m, a.port)
        print(f"mock exchange on http://127.0.0.1:{a.port}")
        await asyncio.Event().wait()
    asyncio.run(main())
