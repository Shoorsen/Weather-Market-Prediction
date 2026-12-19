"""Check the undocumented / unverified assumptions against Kalshi DEMO.

Every order this script places is a post-only YES bid at $0.01 (far from the
market, so it should never fill) and is canceled at the end.

    export KALSHI_KEY_ID=... KALSHI_KEY_PATH=demo-key.pem
    python tools/verify_demo.py <OPEN_TICKER>

Prints raw responses so you can fix field names / paths if anything differs.
"""
from __future__ import annotations

import asyncio
import base64
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import orjson  # noqa: E402

from kalshifast import Config, FastOrderEngine, OrderSpec, Signer, load_private_key  # noqa: E402
from kalshifast.config import API_PREFIX, ORDER_PATH  # noqa: E402
from kalshifast.templates import BodyTemplate  # noqa: E402
from kalshifast.ws import MarketDataClient  # noqa: E402

RESULTS: list[tuple[str, str, str]] = []


def report(name, ok, detail=""):
    tag = {True: "PASS", False: "FAIL", None: "INFO"}[ok]
    RESULTS.append((tag, name, detail))
    print(f"[{tag}] {name}  {detail}")


def headers_at(signer: Signer, ts_ms: int, method: str, path: str):
    ts = str(ts_ms)
    return [("KALSHI-ACCESS-KEY", signer.key_id), ("KALSHI-ACCESS-TIMESTAMP", ts),
            ("KALSHI-ACCESS-SIGNATURE", signer.sign(ts, method, path)),
            ("Content-Type", "application/json")]


async def main(ticker: str):
    cfg = Config.from_env()
    if cfg.env != "demo":
        sys.exit("verify_demo.py only runs against demo (unset KALSHI_ENV).")
    signer = Signer(cfg.key_id, load_private_key(cfg.key_path))
    print(f"key type: {'Ed25519' if signer.is_ed25519 else 'RSA'}")
    eng = FastOrderEngine(cfg, signer)
    await eng.start()
    conn = eng.pool.ranked()[0]
    created: list[str] = []

    # 1. connectivity + warm RTTs
    report("connect + warm", all(c.errors == 0 for c in eng.pool.conns),
           str({c.id: f"{c.rtt_us/1000:.1f}ms" for c in eng.pool.conns}))

    # 2. limits / balance shapes
    for name, fn in (("limits", eng.sync_limits), ("balance", eng.sync_balance)):
        try:
            d = await fn()
            report(f"{name} endpoint", True, str(d)[:300])
        except Exception as e:  # noqa: BLE001
            report(f"{name} endpoint", False, repr(e))
    report("bucket mirror", None, f"rate={eng.bucket.rate}/s capacity={eng.bucket.capacity}")

    # 3. timestamp tolerance (decides presign_max_age_ms). Uses a cheap GET.
    probe_path = API_PREFIX + "/portfolio/orders"
    ok_ages = []
    for age_ms in (0, 500, 1000, 2000, 5000, 10000, 30000):
        h = headers_at(signer, time.time_ns() // 1_000_000 - age_ms, "GET", probe_path)
        st, body = await conn.request("GET", probe_path + "?limit=1", h, None)
        print(f"   signature age {age_ms:>6} ms -> {st}")
        if st == 200:
            ok_ages.append(age_ms)
        await asyncio.sleep(0.05)
    report("timestamp tolerance", bool(ok_ages),
           f"accepted ages: {ok_ages} -> set presign_max_age_ms below the largest")

    # 4. same signature reused twice
    h = headers_at(signer, time.time_ns() // 1_000_000, "GET", probe_path)
    s1, _ = await conn.request("GET", probe_path + "?limit=1", h, None)
    s2, _ = await conn.request("GET", probe_path + "?limit=1", h, None)
    report("signature reuse", s1 == 200 and s2 == 200, f"{s1}, {s2} (presigning needs both 200)")

    # 5. create order: response shape
    spec = OrderSpec.buy_yes(ticker, 0.01, 1, time_in_force="good_till_canceled",
                             post_only=True)
    tpl = BodyTemplate([spec], batch=False)
    cid = eng.ids.next()
    body = tpl.render([cid])
    st, content = await conn.request("POST", ORDER_PATH, signer.headers("POST", ORDER_PATH), body)
    print("   create response:", st, content[:400])
    oid = None
    try:
        d = orjson.loads(content)
        oid = (d.get("order") or d).get("order_id")
    except Exception:  # noqa: BLE001
        pass
    if oid:
        created.append(oid)
    report("create order (v2 path + body)", st in (200, 201) and bool(oid), f"status {st}")

    # 6. duplicate client_order_id (critical for hedged_send)
    st2, content2 = await conn.request("POST", ORDER_PATH, signer.headers("POST", ORDER_PATH), body)
    print("   duplicate response:", st2, content2[:400])
    dup_rejected = st2 not in (200, 201)
    if not dup_rejected:
        try:
            created.append((orjson.loads(content2).get("order") or orjson.loads(content2))["order_id"])
        except Exception:  # noqa: BLE001
            pass
    report("duplicate client_order_id rejected", dup_rejected,
           "hedged_send is SAFE" if dup_rejected else "DO NOT enable hedged_send")

    # 7. concurrent same-ID on two connections (the actual hedge race)
    if dup_rejected and len(eng.pool.conns) >= 2:
        cid2 = eng.ids.next()
        b2 = tpl.render([cid2])
        h2 = signer.headers("POST", ORDER_PATH)
        a, b = eng.pool.conns[:2]
        r = await asyncio.gather(a.request("POST", ORDER_PATH, h2, b2),
                                 b.request("POST", ORDER_PATH, h2, b2))
        succ = [x for x in r if x[0] in (200, 201)]
        for stx, cx in succ:
            try:
                created.append((orjson.loads(cx).get("order") or orjson.loads(cx))["order_id"])
            except Exception:  # noqa: BLE001
                pass
        report("concurrent hedge race -> exactly one order", len(succ) == 1,
               f"statuses {[x[0] for x in r]}")

    # 8. WebSocket snapshot + fills subscription
    md = MarketDataClient(cfg.ws_base, signer, [ticker])
    md.start()
    try:
        await asyncio.wait_for(md.connected.wait(), 5)
        await asyncio.sleep(2)
        bk = md.books.books.get(ticker)
        report("websocket orderbook snapshot", bk is not None,
               f"best YES bid {bk.best_yes_bid() if bk else None}, "
               f"best NO bid {bk.best_no_bid() if bk else None}")
    except asyncio.TimeoutError:
        report("websocket connect", False, "timeout")
    await md.stop()

    # 9. cancel everything we created (also verifies the cancel path)
    for oid in created:
        st, c = await eng.cancel(oid)
        if st not in (200, 204):
            legacy = f"{API_PREFIX}/portfolio/orders/{oid}"
            st_l, c_l = await conn.request("DELETE", legacy, signer.headers("DELETE", legacy), None)
            report(f"cancel {oid[:8]}", st_l in (200, 204),
                   f"v2 path {st}, legacy path {st_l}: {c_l[:150]!r}")
        else:
            report(f"cancel {oid[:8]}", True, f"v2 path {st}")

    # 10. latency of a real fire() (post-only resting bid, then canceled)
    eng.arm("lat", [OrderSpec.buy_yes(ticker, 0.01, 1, time_in_force="good_till_canceled",
                                      post_only=True)])
    lat = []
    for _ in range(5):
        r = await eng.fire("lat")
        lat.append(r.network_us / 1000)
        for o in r.orders:
            if o.order_id:
                await eng.cancel(o.order_id)
        await asyncio.sleep(0.3)
    report("fire() round trip to demo", None, "ms: " + ", ".join(f"{x:.1f}" for x in lat))

    await eng.close()
    print("\n==== SUMMARY ====")
    for tag, name, detail in RESULTS:
        print(f"{tag:4s}  {name}")
    print("\nIf any order is still resting, cancel it in the demo web UI.")


if __name__ == "__main__":
    if len(sys.argv) != 2:
        sys.exit("usage: python tools/verify_demo.py <OPEN_TICKER>")
    asyncio.run(main(sys.argv[1]))
