"""Authenticated WebSocket client: order books + fills, auto-reconnect, gap resync.

Reads go over the WebSocket so they never spend REST tokens — the write
bucket is kept entirely for orders.

NOTE: subscribe / update_subscription command shapes follow Kalshi's
documented pattern (cmd/id/params); confirm against the current WebSocket
docs on demo before relying on resync.
"""
from __future__ import annotations

import asyncio
import itertools
import logging

import orjson
import websockets

from .auth import Signer
from .book import BookManager
from .config import WS_PATH

log = logging.getLogger("kalshifast.ws")


class MarketDataClient:
    def __init__(self, ws_base: str, signer: Signer, tickers: list[str],
                 on_fill=None, on_book=None, risk=None):
        self.url = ws_base + WS_PATH
        self.signer = signer
        self.tickers = list(tickers)
        self.on_fill = on_fill
        self.on_book = on_book
        self.risk = risk
        self.books = BookManager(on_gap=self._gap)
        self._ids = itertools.count(1)
        self._ws = None
        self._task: asyncio.Task | None = None
        self._resync: set[tuple[int, str]] = set()
        self.connected = asyncio.Event()

    def _gap(self, sid, ticker):
        self._resync.add((sid, ticker))

    async def _send(self, cmd: str, params: dict):
        # text frame (str), not binary
        await self._ws.send(orjson.dumps({"id": next(self._ids), "cmd": cmd,
                                          "params": params}).decode())

    async def _run_once(self):
        headers = self.signer.headers("GET", WS_PATH)[:3]
        async with websockets.connect(self.url, additional_headers=headers,
                                      ping_interval=10, max_queue=None,
                                      compression=None) as ws:
            self._ws = ws
            self.books.last_seq.clear()
            await self._send("subscribe", {"channels": ["orderbook_delta"],
                                           "market_tickers": self.tickers})
            await self._send("subscribe", {"channels": ["fill"]})
            self.connected.set()
            async for raw in ws:
                m = orjson.loads(raw)
                t = m.get("type")
                if t == "fill":
                    if self.on_fill:
                        self.on_fill(m["msg"])
                    continue
                tk = self.books.handle(m)
                if tk is not None:
                    if self.risk is not None:
                        self.risk.touch("book:" + tk)
                    if self.on_book:
                        self.on_book(self.books.books[tk])
                if self._resync:
                    pending, self._resync = self._resync, set()
                    for sid, ticker in pending:
                        await self._send("update_subscription", {
                            "sids": [sid], "market_tickers": [ticker],
                            "action": "get_snapshot"})
                if t == "error":
                    log.warning("ws error: %s", m)

    async def _loop(self):
        backoff = 0.25
        while True:
            try:
                await self._run_once()
                backoff = 0.25
            except asyncio.CancelledError:
                raise
            except Exception as e:  # reconnect on anything
                log.warning("ws disconnected: %r; reconnecting in %.2fs", e, backoff)
            self.connected.clear()
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 5.0)

    def start(self):
        self._task = asyncio.get_running_loop().create_task(self._loop())

    async def stop(self):
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
