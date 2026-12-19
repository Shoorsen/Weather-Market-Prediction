# Getting real numbers for the showcase page

Run these from wherever you want to measure (ideally an AWS EC2 instance in us-east-2).
Write down that location; the page prints it next to every number.

## 1. Setup

```
sudo apt install g++ libssl-dev python3-pip
pip install requests cryptography
g++ -O3 -march=native -flto -std=c++17 kalshi_fast.cpp -o kalshi-fast -lssl -lcrypto
export KALSHI_KEY_ID=<your key id> KALSHI_KEY_PATH=<your Ed25519 key .pem>
```

Everything uses the **demo** exchange unless you also `export KALSHI_ENV=prod`.
Demo needs its own account and API key (demo.kalshi.co); it gives you play money.

## 2. Pick a market

Any open market works for the latency benchmark. For the replay, pick a liquid one so
the top of the book actually moves. Use its ticker as `TICKER` below.

## 3. Measure

```
./kalshi-fast --bench TICKER 500 > cpp.csv            # ~2 min
cd tools
python3 py_baseline.py TICKER 200 > ../py.csv         # ~1 min, naive baseline
python3 record_book.py TICKER 120 > ../book.jsonl     # 2 min of order book
```

The benchmark places 1-contract post-only bids at $0.01, which rest instead of filling,
and cancels each one right away. It paces itself to stay inside the Basic rate limit.
If it ever prints `CANCEL FAILED`, cancel that order by hand.

## 4. Build the data file

```
python3 build_data.py --cpp ../cpp.csv --py ../py.csv --book ../book.jsonl \
  --ticker TICKER --env demo --location "AWS us-east-2" -o ../data.json
```

Load `data.json` on the page (footer: "Load your own measurements"), or put it next to
the page's index.html when you host it (for example on GitHub Pages) and the page picks
it up automatically.
