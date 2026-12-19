import base64
import time

import orjson
import pytest

from kalshifast import Config, OrderSpec, PresignCache
from kalshifast.book import BookManager
from kalshifast.config import ORDER_PATH
from kalshifast.risk import RiskGate, TokenBucket
from kalshifast.templates import BodyTemplate, IdGen


def test_signature_verifies(signer, key):
    h = dict(signer.headers("POST", ORDER_PATH))
    msg = (h["KALSHI-ACCESS-TIMESTAMP"] + "POST" + ORDER_PATH).encode()
    key.public_key().verify(base64.b64decode(h["KALSHI-ACCESS-SIGNATURE"]), msg)


def test_presign_cache_hit_and_stale_fallback(signer):
    pc = PresignCache(signer, [("POST", ORDER_PATH)], refresh_ms=100, max_age_ms=50)
    a = pc.get("POST", ORDER_PATH)
    assert pc.inline_fallbacks == 0
    assert pc.get("POST", ORDER_PATH) is a          # same cached object, no signing
    time.sleep(0.06)
    pc.get("POST", ORDER_PATH)
    assert pc.inline_fallbacks == 1                 # stale -> signed inline
    pc.get("POST", "/other")
    assert pc.inline_fallbacks == 2                 # unknown route -> inline


def test_buy_no_maps_to_yes_ask():
    s = OrderSpec.buy_no("T", 0.97, 5)
    assert (s.side, s.yes_price, s.count) == ("ask", "0.0300", "5.00")
    assert s.max_cost_usd == pytest.approx(0.97 * 5)
    b = OrderSpec.buy_yes("T", 0.6, 1)
    assert (b.side, b.yes_price) == ("bid", "0.6000")
    assert OrderSpec.sell_no("T", 0.4, 1).side == "bid"


def test_template_patches_unique_ids():
    ids = IdGen()
    t = BodyTemplate([OrderSpec.buy_no("A", 0.97, 1), OrderSpec.buy_no("B", 0.97, 2)], batch=True)
    i1, i2 = ids.next(), ids.next()
    body = orjson.loads(t.render([i1, i2]))
    assert [o["client_order_id"] for o in body["orders"]] == [i1.decode(), i2.decode()]
    assert len(i1) == 32 and i1 != i2
    single = orjson.loads(BodyTemplate([OrderSpec.buy_yes("A", 0.5, 1)], False).render([i1]))
    assert single["ticker"] == "A" and single["time_in_force"] == "immediate_or_cancel"


def test_ioc_with_expiration_rejected():
    with pytest.raises(ValueError):
        BodyTemplate([OrderSpec.buy_yes("A", 0.5, 1, expiration_time=123)], False)


def test_token_bucket():
    b = TokenBucket(100, 100)
    assert b.try_spend(100)
    assert not b.try_spend(10)
    time.sleep(0.12)
    assert b.try_spend(10)
    b.penalize()
    assert b.available() < 5


def test_risk_gate():
    r = RiskGate(10, 5.0, max_state_age_s=0.05)
    s = [OrderSpec.buy_no("A", 0.9, 4)]
    assert r.check(s) is None
    r.commit(s)
    assert r.check([OrderSpec.buy_no("A", 0.9, 7)]) == "per-market limit A"
    assert r.check([OrderSpec.buy_no("B", 0.9, 2)]) == "total cost limit"
    r.release_unfilled(s[0], 4)
    assert r.check([OrderSpec.buy_no("B", 0.9, 2)]) is None
    assert r.check(s, ["book:A"]) == "stale state: book:A"
    r.touch("book:A")
    assert r.check(s, ["book:A"]) is None
    r.kill("test")
    assert r.check(s).startswith("killed")


def test_book_gap_detection():
    gaps = []
    bm = BookManager(on_gap=lambda sid, tk: gaps.append((sid, tk)))
    bm.handle({"type": "orderbook_snapshot", "sid": 1, "seq": 1, "msg": {
        "market_ticker": "A", "clock": 1, "yes_dollars_fp": [["0.0500", "10.00"]],
        "no_dollars_fp": [["0.9000", "3.00"]]}})
    b = bm.books["A"]
    assert str(b.best_yes_ask()) == "0.1000" and str(b.best_no_ask()) == "0.9500"
    bm.handle({"type": "orderbook_delta", "sid": 1, "seq": 2, "msg": {
        "market_ticker": "A", "clock": 2, "price_dollars": "0.0500", "delta_fp": "-10.00",
        "side": "yes"}})
    assert b.best_yes_bid() is None and not gaps
    bm.handle({"type": "orderbook_delta", "sid": 1, "seq": 4, "msg": {
        "market_ticker": "A", "clock": 3, "price_dollars": "0.0600", "delta_fp": "1.00",
        "side": "yes"}})
    assert gaps == [(1, "A")]


def test_prod_guard():
    with pytest.raises(RuntimeError):
        Config(env="prod").resolve()
    assert Config(env="prod", allow_live=True).resolve().rest_base.startswith("https://external-api.kalshi.com")
