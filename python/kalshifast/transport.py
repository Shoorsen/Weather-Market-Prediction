"""Warm connection pool with RTT tracking and optional hedged sends.

Two transports, same interface:
  * "raw"   (default) — hand-rolled HTTP/1.1 keep-alive over asyncio TLS
                         streams, TCP_NODELAY, request head pre-built per path.
                         Measured ~13x less client overhead than httpx on loopback.
  * "httpx"           — HTTP/2 via httpx; simpler, slower.

- N independent connections (separate TCP/TLS sessions): one lost packet
  can't stall every order; each conn's RTT is tracked and fire() uses the best.
- Keep-alive warming uses a PUBLIC endpoint, so it spends no write tokens.
"""
from __future__ import annotations

import asyncio
import os
import socket
import ssl
import time
from urllib.parse import urlsplit

import httpx


class _Base:
    def __init__(self, cid: int):
        self.id = cid
        self.rtt_us = 50_000.0     # pessimistic until measured
        self.errors = 0
        self.inflight = 0

    def observe(self, rtt_us: float) -> None:
        self.rtt_us = 0.8 * self.rtt_us + 0.2 * rtt_us


class RawConn(_Base):
    """One persistent HTTP/1.1 connection. One request at a time (lock)."""

    def __init__(self, cid: int, base_url: str, timeout_s: float):
        super().__init__(cid)
        u = urlsplit(base_url)
        self.host = u.hostname
        self.tls = u.scheme == "https"
        self.port = u.port or (443 if self.tls else 80)
        self.host_hdr = self.host if u.port is None else f"{self.host}:{u.port}"
        self.timeout = timeout_s
        self.reader: asyncio.StreamReader | None = None
        self.writer: asyncio.StreamWriter | None = None
        self.lock = asyncio.Lock()
        self._heads: dict[tuple[str, str], bytes] = {}
        self._ssl = None
        if self.tls:
            self._ssl = ssl.create_default_context(cafile=os.getenv("KALSHI_CA_FILE") or None)

    async def connect(self) -> None:
        self.reader, self.writer = await asyncio.wait_for(
            asyncio.open_connection(self.host, self.port, ssl=self._ssl,
                                    server_hostname=self.host if self.tls else None),
            self.timeout)
        sock = self.writer.get_extra_info("socket")
        if sock is not None:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)

    def _close(self) -> None:
        if self.writer is not None:
            self.writer.close()
        self.reader = self.writer = None

    async def aclose(self) -> None:
        self._close()

    def _head(self, method: str, path: str) -> bytes:
        k = (method, path)
        h = self._heads.get(k)
        if h is None:
            h = self._heads[k] = (f"{method} {path} HTTP/1.1\r\nHost: {self.host_hdr}\r\n"
                                  "Connection: keep-alive\r\nAccept: application/json\r\n"
                                  ).encode()
        return h

    async def _read_response(self) -> tuple[int, bytes, bool]:
        r = self.reader
        head = await r.readuntil(b"\r\n\r\n")
        lines = head.split(b"\r\n")
        status = int(lines[0].split(b" ", 2)[1])
        length, chunked, close = None, False, False
        for ln in lines[1:]:
            if not ln:
                continue
            k, _, v = ln.partition(b":")
            k = k.strip().lower()
            v = v.strip()
            if k == b"content-length":
                length = int(v)
            elif k == b"transfer-encoding" and b"chunked" in v.lower():
                chunked = True
            elif k == b"connection" and v.lower() == b"close":
                close = True
        if chunked:
            parts = []
            while True:
                size = int((await r.readuntil(b"\r\n")).split(b";")[0], 16)
                if size == 0:
                    await r.readuntil(b"\r\n")
                    break
                parts.append(await r.readexactly(size))
                await r.readexactly(2)
            body = b"".join(parts)
        elif length is not None:
            body = await r.readexactly(length) if length else b""
        else:
            body, close = await r.read(), True
        return status, body, close

    async def request(self, method: str, path: str, headers, body: bytes | None):
        async with self.lock:
            retries = (0, 1) if method == "GET" else (1,)   # never auto-retry writes
            for attempt in retries:
                # server closed an idle keep-alive socket? reconnect BEFORE writing
                if self.writer is None or self.reader.at_eof() or self.writer.is_closing():
                    self._close()
                    await self.connect()
                hdr = [self._head(method, path)]
                for k, v in headers:
                    hdr.append(f"{k}: {v}\r\n".encode())
                if body is not None:
                    hdr.append(b"Content-Length: %d\r\n\r\n" % len(body))
                    self.writer.write(b"".join(hdr) + body)
                else:
                    hdr.append(b"\r\n")
                    self.writer.write(b"".join(hdr))
                try:
                    status, content, close = await asyncio.wait_for(
                        self._read_response(), self.timeout)
                    if close:
                        self._close()
                    return status, content
                except (ConnectionError, asyncio.IncompleteReadError):
                    # GETs are retried once on a fresh socket. Writes are NOT:
                    # the order may already have reached the matching engine.
                    self._close()
                    if attempt == 1:
                        raise
                except BaseException:
                    self._close()
                    raise


class HttpxConn(_Base):
    def __init__(self, cid: int, base_url: str, timeout_s: float, http2: bool):
        super().__init__(cid)
        self.client = httpx.AsyncClient(
            base_url=base_url, http2=http2 and base_url.startswith("https"),
            timeout=timeout_s,
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=1,
                                keepalive_expiry=None))

    async def connect(self) -> None:
        pass

    async def aclose(self) -> None:
        await self.client.aclose()

    async def request(self, method, path, headers, body):
        r = await self.client.request(method, path, content=body, headers=headers)
        return r.status_code, r.content


class ConnectionPool:
    def __init__(self, base_url: str, n: int = 3, transport: str = "raw",
                 http2: bool = True, timeout_s: float = 2.0, warm_path: str = "/",
                 warm_interval_s: float = 15.0):
        self.base_url = base_url
        self.warm_path = warm_path
        self.warm_interval_s = warm_interval_s
        if transport == "raw":
            self.conns = [RawConn(i, base_url, timeout_s) for i in range(n)]
        elif transport == "httpx":
            self.conns = [HttpxConn(i, base_url, timeout_s, http2) for i in range(n)]
        else:
            raise ValueError(transport)
        self._warm_task: asyncio.Task | None = None

    async def warm(self) -> None:
        """Open every connection (DNS + TCP + TLS) and measure RTT."""
        async def one(c):
            if c.inflight:
                return
            t0 = time.perf_counter_ns()
            try:
                await c.request("GET", self.warm_path, (), None)
                c.observe((time.perf_counter_ns() - t0) / 1000)
            except (OSError, asyncio.TimeoutError, httpx.HTTPError, ValueError):
                c.errors += 1
        await asyncio.gather(*(one(c) for c in self.conns))

    async def _warm_loop(self) -> None:
        while True:
            await asyncio.sleep(self.warm_interval_s)
            await self.warm()

    def start(self) -> None:
        if self._warm_task is None:
            self._warm_task = asyncio.get_running_loop().create_task(self._warm_loop())

    async def close(self) -> None:
        if self._warm_task:
            self._warm_task.cancel()
        await asyncio.gather(*(c.aclose() for c in self.conns), return_exceptions=True)

    def ranked(self):
        return sorted(self.conns, key=lambda c: (c.inflight > 0, c.rtt_us + c.errors * 10_000))

    async def post(self, conn, path: str, body: bytes, headers):
        conn.inflight += 1
        t_sent = time.perf_counter_ns()
        try:
            status, content = await conn.request("POST", path, headers, body)
            t_ack = time.perf_counter_ns()
            conn.observe((t_ack - t_sent) / 1000)
            return status, content, conn.id, t_sent, t_ack
        except (OSError, asyncio.TimeoutError, httpx.HTTPError, ValueError) as e:
            conn.errors += 1
            return -1, repr(e).encode(), conn.id, t_sent, time.perf_counter_ns()
        finally:
            conn.inflight -= 1

    async def post_hedged(self, path: str, body: bytes, headers):
        """Same bytes (same client_order_id) on the two best connections.
        Returns the first response and the loser's future.

        WARNING: only safe if the exchange rejects duplicate client_order_ids.
        """
        a, b = self.ranked()[:2]
        ta = asyncio.ensure_future(self.post(a, path, body, headers))
        tb = asyncio.ensure_future(self.post(b, path, body, headers))
        done, pending = await asyncio.wait({ta, tb}, return_when=asyncio.FIRST_COMPLETED)
        first = done.pop()
        loser = pending.pop() if pending else done.pop()
        return first.result(), loser
