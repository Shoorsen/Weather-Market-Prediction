"""Benchmark the hot path against the local mock exchange (loopback).

Network time here is loopback + mock processing, so it shows YOUR overhead,
not Kalshi's. Run the same script against demo (with --demo) for real RTTs.

    python bench/bench.py                 # mock, all variants
    python bench/bench.py --n 2000
"""
from __future__ import annotations

import argparse
import asyncio
import gc
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    import uvloop  # Linux/macOS only
except ImportError:  # Windows: fall back to the default asyncio loop
    uvloop = None
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey  # noqa: E402

from kalshifast import Config, FastOrderEngine, OrderSpec, Signer  # noqa: E402
from kalshifast.templates import BodyTemplate, IdGen  # noqa: E402
from mock.mock_exchange import MockExchange, serve  # noqa: E402


def pct(xs, p):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(p / 100 * len(xs)))]


def micro(n=20000):
    """Pure CPU cost of each pre-send step, in µs."""
    ed = Signer("k", Ed25519PrivateKey.generate())
    rs = Signer("k", rsa.generate_private_key(public_exponent=65537, key_size=2048))
    from kalshifast.auth import PresignCache
    pc = PresignCache(ed, [("POST", "/p")])
    import orjson
    tpl = BodyTemplate([OrderSpec.buy_no("KXHIGHCHI-26DEC19-B47.5", 0.97, 50)], False)
    spec = tpl.specs[0]
    ids = IdGen()

    def t(fn, k=n):
        gc.disable()
        s = time.perf_counter_ns()
        for _ in range(k):
            fn()
        e = time.perf_counter_ns()
        gc.enable()
        return (e - s) / k / 1000

    print("\n== CPU cost per step (µs, mean) ==")
    print(f"  sign inline RSA-PSS 2048   {t(lambda: rs.headers('POST', '/p'), 500):8.2f}")
    print(f"  sign inline Ed25519        {t(lambda: ed.headers('POST', '/p')):8.2f}")
    print(f"  presigned header lookup    {t(lambda: pc.get('POST', '/p')):8.2f}")
    print(f"  dict + json.dumps body     {t(lambda: __import__('json').dumps(spec.to_dict(ids.next().decode())).encode()):8.2f}")
    print(f"  dict + orjson body         {t(lambda: orjson.dumps(spec.to_dict(ids.next().decode()))):8.2f}")
    print(f"  template byte patch        {t(lambda: tpl.render([ids.next()])):8.2f}")


async def loop_bench(n, presign: bool, hedged: bool, label: str, transport: str = "raw"):
    key = Ed25519PrivateKey.generate()
    mock = MockExchange(key.public_key(), refill_per_s=1e9, capacity=1e9,
                        book={"T": {"yes": {"0.0300": "1e12"}, "no": {}}})
    port = 18000 + hash(label) % 1000
    runner = await serve(mock, port)
    cfg = Config(rest_base=f"http://127.0.0.1:{port}", n_connections=2, hedged_send=hedged,
                 transport=transport,
                 write_refill_per_s=1e9, write_capacity=1e9,
                 max_total_cost_usd=1e12, max_contracts_per_market=1e12,
                 presign_max_age_ms=10_000 if presign else 0)
    e = FastOrderEngine(cfg, Signer("test-key", key))
    await e.start()
    e.arm("k", [OrderSpec.buy_no("T", 0.97, 1)])
    for _ in range(200):   # warm-up
        await e.fire("k")
    e.lat = type(e.lat)()
    for _ in range(n):
        r = await e.fire("k")
        assert r.ok, r
    s = e.lat.summary()
    print(f"  {label:34s} pre-send p50 {s['check_us']['p50'] + s['render_us']['p50']:6.1f}µs "
          f"| total p50 {s['total_us']['p50']:7.1f}µs  p99 {s['total_us']['p99']:7.1f}µs")
    await e.close()
    await runner.cleanup()
    return s


async def main(n):
    micro()
    print(f"\n== End-to-end vs local mock, {n} orders each (loopback) ==")
    await loop_bench(n, presign=True, hedged=False, label="httpx transport (baseline)", transport="httpx")
    await loop_bench(n, presign=False, hedged=False, label="raw + inline Ed25519 signing")
    await loop_bench(n, presign=True, hedged=False, label="raw + presigned headers")
    await loop_bench(n, presign=True, hedged=True, label="raw + presigned + hedged")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--n", type=int, default=1000)
    a = ap.parse_args()
    if uvloop:
        uvloop.install()
    asyncio.run(main(a.n))
