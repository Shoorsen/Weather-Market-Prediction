"""Measure TCP connect, TLS handshake and warm request RTT to Kalshi hosts.

Run this from each candidate cloud region and keep the fastest.

    python tools/rtt_probe.py            # prod + demo hosts, 50 samples
"""
from __future__ import annotations

import asyncio
import socket
import ssl
import statistics
import time

HOSTS = ["external-api.kalshi.com", "api.elections.kalshi.com",
         "external-api.demo.kalshi.co"]
PATH = "/trade-api/v2/exchange/status"


async def probe(host: str, n: int = 50):
    t0 = time.perf_counter()
    info = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
    dns = (time.perf_counter() - t0) * 1000
    ip = info[0][4][0]
    t1 = time.perf_counter()
    r, w = await asyncio.open_connection(ip, 443)
    tcp = (time.perf_counter() - t1) * 1000
    w.close()
    t2 = time.perf_counter()
    r, w = await asyncio.open_connection(host, 443, ssl=ssl.create_default_context())
    tls = (time.perf_counter() - t2) * 1000
    sock = w.get_extra_info("socket")
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    req = f"GET {PATH} HTTP/1.1\r\nHost: {host}\r\nConnection: keep-alive\r\n\r\n".encode()
    xs = []
    for _ in range(n):
        s = time.perf_counter()
        w.write(req)
        head = await r.readuntil(b"\r\n\r\n")
        cl = 0
        for ln in head.split(b"\r\n"):
            if ln.lower().startswith(b"content-length:"):
                cl = int(ln.split(b":")[1])
        await r.readexactly(cl)
        xs.append((time.perf_counter() - s) * 1000)
    w.close()
    xs.sort()
    print(f"{host:32s} ip={ip:15s} dns={dns:6.1f}ms tcp={tcp:6.1f}ms tls={tls:6.1f}ms "
          f"warm p50={xs[len(xs)//2]:6.2f}ms p99={xs[int(len(xs)*.99)]:6.2f}ms "
          f"mean={statistics.fmean(xs):6.2f}ms")


async def main():
    for h in HOSTS:
        try:
            await probe(h)
        except Exception as e:  # noqa: BLE001
            print(f"{h}: {e!r}")


if __name__ == "__main__":
    asyncio.run(main())
