# kalshifast — a low-latency order path for Kalshi

A Python order engine for Kalshi's v2 REST API, built to keep the time between your signal and the bytes leaving the machine as short as possible. Everything that can happen before the signal (encoding, signing, connecting, risk math) happens in `arm()`/`start()`. `fire()` only patches bytes and writes to a warm socket.

**Demo by default.** Production is blocked unless you set both `KALSHI_ENV=prod` and `KALSHI_ALLOW_LIVE=yes-really`.

## Measured results (local mock exchange over loopback, 1,000 orders)

| Variant | Pre-send p50 | Total p50 | Total p99 |
|---|---|---|---|
| httpx transport (baseline) | 11.4 µs | 1059 µs | 1890 µs |
| raw HTTP/1.1 + inline Ed25519 signing | 47.6 µs | 306 µs | 373 µs |
| **raw HTTP/1.1 + presigned headers (default)** | **6.6 µs** | **257 µs** | **377 µs** |
| raw + presigned + hedged (2 connections) | 7.9 µs | 500 µs | 697 µs |

Per-step CPU cost: RSA-PSS signing 394 µs, Ed25519 signing 38 µs, **presigned lookup 0.2 µs**, json.dumps 3.2 µs, orjson 1.0 µs, template byte patch 0.8 µs.

Most of the "total" column is the Python mock server's own processing. Against Kalshi, network RTT dominates. Run `tools/rtt_probe.py` and `examples/demo_fire.py` to get real numbers. Hedging looks slower on loopback because both copies compete for the same CPU. Its value is cutting tail latency on a real, jittery network.

## What it does (mapped to the optimization list)

| # | Optimization | Where |
|---|---|---|
| 4 | **Pre-signed headers.** The signature covers `ts + METHOD + path`, not the body, so a background task keeps fresh signatures and `fire()` just reads one. Falls back to signing inline if the cached one is older than `presign_max_age_ms`. | `auth.PresignCache` |
| — | **Ed25519 keys** (Kalshi's recommendation), about 10× faster to sign than RSA | `auth.Signer` |
| 24 | **Pre-serialized bodies.** JSON is encoded once at arm time, and each fire overwrites a fixed-width `client_order_id` slot | `templates.BodyTemplate` |
| — | **Raw HTTP/1.1 keep-alive transport** with TCP_NODELAY and request heads pre-built per path. About 13× less client overhead than httpx (measured) | `transport.RawConn` |
| 14 | **N warm connections**, RTT tracked per connection (EWMA), fastest idle one chosen; keep-alive pings use a public endpoint, so they spend no write tokens | `transport.ConnectionPool` |
| 5 | **Hedged send:** the same bytes (same `client_order_id`) on two connections, first answer wins. **Off by default**, see warnings | `Config.hedged_send` |
| 15 | **Batch endpoint:** several orders, one signature, one round trip (chosen automatically when you arm several specs) | `engine.arm` |
| 8 | **Never get rejected:** local mirror of the write token bucket (a 429 drains it), balance and exposure pre-checks, state-freshness checks, all O(1) with no I/O | `risk.TokenBucket`, `risk.RiskGate` |
| 6 | **Sweep the book in one order:** IOC at your worst acceptable price; the matching engine fills the best levels first | `OrderSpec` + mock test |
| 16 | **Reads over the WebSocket, not REST:** local books (snapshot + deltas with seq-gap detection and resync) and fills | `ws.MarketDataClient`, `book.py` |
| 23 | **GC control:** `gc.freeze()` after startup; per-step risk math done at arm time | `engine.start`, `RiskGate.precompute` |
| 30 | **Per-stage ns timestamps** in a ring buffer; p50/p99/max summary | `latency.LatencyRecorder` |
| 2/3 | Expiry, order groups, post-only, reduce-only, cancel-on-pause, self-trade prevention are all exposed on `OrderSpec` | `templates.OrderSpec` |

**V2 order schema note:** orders are expressed on the YES leg only. `side="bid"` means buy YES and `side="ask"` means sell YES (which is the same as buying NO), with `price` as a YES dollar string. `OrderSpec.buy_no("T", 0.97, 10)` emits `side="ask", price="0.0300"`. The helpers do this conversion so you can think in YES/NO.

## Quick start

```bash
pip install -r requirements.txt
python -m pytest -q                 # 21 tests vs a local mock exchange
python bench/bench.py --n 1000      # reproduce the table above
```

Kalshi demo (play money):

```bash
openssl genpkey -algorithm ed25519 -out demo-key.pem   # upload the public key on demo.kalshi.co
export KALSHI_KEY_ID=<demo key id>
export KALSHI_KEY_PATH=demo-key.pem
python tools/rtt_probe.py                               # run from each candidate cloud region
python examples/demo_fire.py <TICKER> --no-price 0.50 --count 1
```

Using it in your own code:

```python
eng = FastOrderEngine(Config.from_env(), Signer(key_id, load_private_key(path)))
await eng.start()                     # connect, warm, start presigner
await eng.sync_limits(); await eng.sync_balance()
eng.arm("floor_49", [OrderSpec.buy_no("KXHIGHCHI-26DEC20-B47.5", 0.97, 50),
                     OrderSpec.buy_no("KXHIGHCHI-26DEC20-B45.5", 0.98, 50)],
        required_sources=("book:KXHIGHCHI-26DEC20-B47.5",))
...
result = await eng.fire("floor_49")   # when your signal triggers
```

## Verify on demo before trusting (I could not reach Kalshi from where this was built)

These were taken from Kalshi's docs but haven't been exercised against the real API:

1. **Duplicate `client_order_id` handling.** Kalshi's docs don't say whether a reused ID is rejected. The mock assumes it is (409). **Don't turn on `hedged_send` until you've confirmed on demo that the second copy is rejected**; otherwise hedging doubles your position.
2. **Timestamp tolerance for presigned headers.** Not documented. The default reuses a signature for up to 1 s and refreshes every 100 ms. If demo returns 401s, lower `presign_max_age_ms`.
3. **Response shapes:** create/batch response wrapping, `/account/limits` and `/portfolio/balance` field names (parsed defensively), the V2 cancel path, and the WebSocket `subscribe` / `update_subscription` command shapes.
4. **Valid price levels** depend on each market's price-level structure. Prices are emitted with 4 decimals.
5. **HTTP/1.1 keep-alive on Kalshi's hosts.** The raw transport assumes standard behavior. If you see resets, set `transport="httpx"`.

## Safety behavior

- Writes are **never auto-retried** (the order may already be at the matching engine). A dead keep-alive socket is detected and reconnected *before* writing.
- An IOC/FOK remainder, or an errored order, releases its reserved exposure and cash. GTC remainders stay reserved.
- `engine.kill(reason)` blocks all firing and disarms everything.
- Risk limits (`max_contracts_per_market`, `max_total_cost_usd`) are checked before every send.

## Next steps, in order of payoff

1. Deploy on a cloud server in the region `rtt_probe.py` shows is fastest, with the data ingester on the same machine.
2. Confirm items 1–3 above on demo, then consider enabling hedging.
3. Pin the process to a core (`taskset`), and put `uvloop` + `gc.disable()` inside armed windows if p99 shows GC spikes.
4. FIX (Premier tier, or by request to Kalshi): signs once at logon, binary SBE encoding, cancel-on-disconnect, mass cancel. A Rust/C++ FIX client is the next big jump.

## Layout

```
kalshifast/   auth.py  templates.py  transport.py  risk.py  book.py  ws.py  engine.py  latency.py  config.py
mock/         mock_exchange.py   (signature checks, 429s, dup IDs, matching, WS)
tests/        21 tests
bench/        bench.py, results_mock.txt
examples/     demo_fire.py
tools/        rtt_probe.py
```
