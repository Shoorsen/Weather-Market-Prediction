"""Fire ONE small order on Kalshi's DEMO exchange and print the latency breakdown.

    export KALSHI_KEY_ID=...            # demo API key id
    export KALSHI_KEY_PATH=demo-key.pem # Ed25519 recommended
    python examples/demo_fire.py KXHIGHCHI-26DEC20-B33.5 --no-price 0.50 --count 1

Demo uses play money. Production is blocked unless you set
KALSHI_ENV=prod AND KALSHI_ALLOW_LIVE=yes-really.
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

try:
    import uvloop  # Linux/macOS only
except ImportError:  # Windows: fall back to the default asyncio loop
    uvloop = None

from kalshifast import Config, FastOrderEngine, OrderSpec, Signer, load_private_key  # noqa: E402
from kalshifast.ws import MarketDataClient  # noqa: E402


async def main(a):
    cfg = Config.from_env()
    cfg.max_total_cost_usd = a.max_cost
    signer = Signer(cfg.key_id, load_private_key(cfg.key_path))
    eng = FastOrderEngine(cfg, signer)
    await eng.start()
    print("connection RTTs (µs):", {c.id: round(c.rtt_us) for c in eng.pool.conns})

    try:
        print("limits:", await eng.sync_limits())
    except Exception as e:  # noqa: BLE001
        print("limits sync failed (check field names):", e)
    try:
        print("balance $:", await eng.sync_balance())
    except Exception as e:  # noqa: BLE001
        print("balance sync failed:", e)

    md = MarketDataClient(cfg.ws_base, signer, [a.ticker], on_fill=eng.on_fill, risk=eng.risk)
    md.start()
    try:
        await asyncio.wait_for(md.connected.wait(), 5)
        await asyncio.sleep(1)
        b = md.books.books.get(a.ticker)
        if b:
            print(f"book {a.ticker}: best YES bid {b.best_yes_bid()}  best NO bid {b.best_no_bid()}")
    except asyncio.TimeoutError:
        print("websocket did not connect (continuing without book)")

    spec = OrderSpec.buy_no(a.ticker, a.no_price, a.count)
    eng.arm("demo", [spec])
    r = await eng.fire("demo")
    print(r)
    print("latency summary:", eng.lat.summary())

    await md.stop()
    await eng.close()


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("ticker")
    ap.add_argument("--no-price", type=float, required=True, help="max NO price, e.g. 0.50")
    ap.add_argument("--count", type=float, default=1)
    ap.add_argument("--max-cost", type=float, default=5.0)
    if uvloop:
        uvloop.install()
    asyncio.run(main(ap.parse_args()))
