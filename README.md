# kalshi-fast

Low-latency order client for the Kalshi exchange, with tools to measure it and a showcase page.

| Folder | What it is |
| --- | --- |
| `cpp/` | C++17 + OpenSSL client: raw HTTP/1.1 on one warm TLS socket, Ed25519 signing, `--bench` and `--gateway` modes |
| `cpp/kalshi_fix.cpp` | FIX order client (sign once at logon, then short tag=value messages); same `--bench` and `--gateway` modes. See `cpp/FIX.md` |
| `cpp/tools/` | Python baseline, order-book recorder, and `build_data.py` that makes `data.json` |
| `rust/` | Rust client (reqwest + rustls, Ed25519) for comparison |
| `tempbot/` | Temperature market bot: forecasts today's high/low from METARs + the NWS hourly forecast, then quotes, re-quotes and trades every range continuously. See `tempbot/README.md` |
| `weather/` | Weather signal engine: METARs → lower bound on the official high → trades on decided ranges via the C++ gateway |
| `showcase/` | Static showcase page; put `data.json` next to `index.html` to show real measurements |

Everything defaults to Kalshi's **demo** exchange. Set `KALSHI_ENV=prod` to trade real money.

## Build

```
# C++
g++ -O3 -march=native -flto -std=c++17 cpp/kalshi_fast.cpp -o kalshi-fast -lssl -lcrypto
g++ -O3 -march=native -flto -std=c++17 cpp/kalshi_fix.cpp -o kalshi-fix -lssl -lcrypto   # FIX (Premier tier+)

# Rust
cd rust && cargo build --release
```

## Place one order

```
export KALSHI_KEY_ID=<key id> KALSHI_KEY_PATH=<Ed25519 key .pem>
./kalshi-fast <TICKER> <bid|ask> <PRICE e.g. 0.5600> <COUNT e.g. 1.00> [time_in_force]
```

## Live demo

`python3 demo.py` runs the whole demo on Kalshi's demo exchange: finds a temperature market, benchmarks both clients, compares them, and writes the showcase data. Add `--with-weather` to include the weather engine. Press Enter between steps, or add `--no-pause`.

## Temperature bot

See `tempbot/README.md`. Start with `python3 tempbot/bot.py` (paper mode), then `--live` on demo.

## Weather engine

See `weather/README.md`. Start with `python3 trader.py` (dry run).

## Measure and fill the showcase page

See `cpp/RUN.md`. In short: run `--bench`, `py_baseline.py` and `record_book.py`, then
`build_data.py`, and load the resulting `data.json` on the page.
