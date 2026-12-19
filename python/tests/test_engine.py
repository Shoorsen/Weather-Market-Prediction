import asyncio

import pytest

from kalshifast import Config, FastOrderEngine, OrderSpec, Signer
from kalshifast.ws import MarketDataClient

pytestmark = pytest.mark.asyncio


async def test_single_ioc_partial_fill_releases_risk(engine, exchange):
    # Buy NO @ up to 0.97 == sell YES @ >= 0.03; book has 40@0.05 + 100@0.03
    engine.arm("k", [OrderSpec.buy_no("KXTEST-A", 0.97, 150)])
    r = await engine.fire("k")
    assert r.ok, r
    o = r.orders[0]
    assert o.fill_count == 140 and o.order_id
    assert o.avg_price == f"{(40*0.05 + 100*0.03)/140:.4f}"   # got the better 0.05 first
    # 10 unfilled IOC contracts released from exposure
    assert engine.risk.exposure["KXTEST-A"] == pytest.approx(140)


async def test_batch_one_round_trip(engine, exchange):
    engine.arm("b", [OrderSpec.buy_no("KXTEST-A", 0.97, 10),
                     OrderSpec.buy_no("KXTEST-B", 0.97, 10)])
    r = await engine.fire("b")
    assert r.ok and [o.fill_count for o in r.orders] == [10, 10]
    assert len(exchange.orders) == 2


async def test_unique_ids_across_fires(engine, exchange):
    engine.arm("k", [OrderSpec.buy_no("KXTEST-A", 0.97, 1)])
    for _ in range(5):
        assert (await engine.fire("k")).ok
    assert exchange.stats["409"] == 0 and len(exchange.seen_ids) == 5


async def test_local_bucket_blocks_before_server_429(engine, exchange):
    engine.arm("k", [OrderSpec.buy_no("KXTEST-A", 0.97, 1)])
    results = [await engine.fire("k") for _ in range(12)]
    blocked = [r for r in results if r.reason == "rate limit (local mirror)"]
    assert blocked and exchange.stats["429"] == 0   # never wasted a round trip


async def test_server_429_drains_mirror(signer, exchange):
    cfg = Config(rest_base=exchange.base, write_refill_per_s=1000, write_capacity=1000,
                 max_total_cost_usd=1e6, max_contracts_per_market=1e6)
    e = FastOrderEngine(cfg, signer)
    await e.start()
    e.arm("k", [OrderSpec.buy_no("KXTEST-A", 0.97, 1)])
    rs = [await e.fire("k") for _ in range(15)]
    assert any(r.status == 429 for r in rs)
    assert e.bucket.available() < 50
    await e.close()


async def test_bad_key_401(exchange, key):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    e = FastOrderEngine(Config(rest_base=exchange.base), Signer("test-key", Ed25519PrivateKey.generate()))
    await e.start()
    e.arm("k", [OrderSpec.buy_no("KXTEST-A", 0.97, 1)])
    r = await e.fire("k")
    assert r.status == 401 and not r.ok
    assert e.risk.total_cost == pytest.approx(0)    # reservation released on error
    await e.close()


async def test_hedged_send_fills_once(signer, exchange):
    cfg = Config(rest_base=exchange.base, n_connections=2, hedged_send=True,
                 max_total_cost_usd=1e6, max_contracts_per_market=1e6)
    e = FastOrderEngine(cfg, signer)
    await e.start()
    e.arm("k", [OrderSpec.buy_no("KXTEST-A", 0.97, 5)])
    r = await e.fire("k")
    await asyncio.sleep(0.05)
    assert r.ok and r.orders[0].fill_count == 5
    assert len(exchange.orders) == 1 and exchange.stats["409"] == 1  # dup rejected
    await e.close()


async def test_kill_switch(engine):
    engine.arm("k", [OrderSpec.buy_no("KXTEST-A", 0.97, 1)])
    engine.kill("test")
    r = await engine.fire("k")
    assert not r.ok


async def test_ws_book_gap_resync_and_fills(signer, key):
    from conftest import default_book, free_port
    from mock.mock_exchange import MockExchange, serve
    m = MockExchange(key.public_key(), book=default_book(), inject_gap=True)
    port = free_port()
    runner = await serve(m, port)
    fills = []
    md = MarketDataClient(f"ws://127.0.0.1:{port}", signer, ["KXTEST-A"],
                          on_fill=fills.append)
    md.start()
    await asyncio.wait_for(md.connected.wait(), 2)
    await asyncio.sleep(0.2)
    assert m.resync_requests == 1 and md.books.gaps == 1
    # an order on REST shows up as a fill on WS
    e = FastOrderEngine(Config(rest_base=f"http://127.0.0.1:{port}",
                               max_total_cost_usd=1e6, max_contracts_per_market=1e6), signer)
    await e.start()
    e.arm("k", [OrderSpec.buy_no("KXTEST-A", 0.97, 3)])
    await e.fire("k")
    await asyncio.sleep(0.1)
    assert fills and fills[0]["market_ticker"] == "KXTEST-A"
    await e.close()
    await md.stop()
    await runner.cleanup()


@pytest.mark.parametrize("transport", ["raw", "httpx"])
async def test_both_transports(signer, exchange, transport):
    e = FastOrderEngine(Config(rest_base=exchange.base, transport=transport,
                               max_total_cost_usd=1e6, max_contracts_per_market=1e6), signer)
    await e.start()
    e.arm("k", [OrderSpec.buy_no("KXTEST-A", 0.97, 2)])
    r = await e.fire("k")
    assert r.ok and r.orders[0].fill_count == 2
    await e.close()


async def test_raw_reconnects_dead_socket_before_write(engine, exchange):
    engine.arm("k", [OrderSpec.buy_no("KXTEST-A", 0.97, 1)])
    assert (await engine.fire("k")).ok
    for c in engine.pool.conns:          # simulate server dropping idle keep-alives
        c.writer.close()
        await asyncio.sleep(0)
    r = await engine.fire("k")
    assert r.ok and len(exchange.orders) == 2
