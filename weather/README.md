# Weather signal engine

Watches METAR reports for the stations that settle Kalshi's daily-high markets and trades
ranges the data has already decided, through the C++ client's warm connection.

## The signal

A METAR temperature is an average of readings taken during the day, so it can never be
above the day's official high. Each report is therefore a **lower bound** on the official
high. With the tenths-of-a-degree T-group (and the 6-hour maximum in the six-hourly
reports), the engine converts that bound to whole °F, rounding as pessimistically as
possible, then:

- **A range that tops out below the bound can't win** → buy NO (sell YES at the best bid).
- **An "X or above" range the bound has already reached has won** → buy YES at the offer.

It only trades if the price still leaves at least `min_edge_per_contract` after Kalshi's
taker fee, always with immediate-or-cancel orders, so nothing ever rests on the book.

The climate day is midnight to midnight **local standard time** all year, as the NWS
uses it. Only readings inside today's climate day count.

## Setup

```
g++ -O3 -march=native -flto -std=c++17 ../cpp/kalshi_fast.cpp -o ../cpp/kalshi-fast -lssl -lcrypto
pip install requests cryptography
export KALSHI_KEY_ID=<key id> KALSHI_KEY_PATH=<Ed25519 key .pem>
python3 -m unittest test_weather.py          # 10 tests, no network needed
```

## Run

```
python3 trader.py                 # dry run: logs what it would trade, sends nothing
python3 trader.py --live          # demo exchange (KALSHI_ENV unset)
KALSHI_ENV=prod CONFIRM_PROD=1 python3 trader.py --live   # real money
```

Run the dry run for a few days first and read `logs/weather-YYYYMMDD.jsonl`:

- `bound` lines show each rise in the lower bound and the report behind it.
- `pass ... range unclear` means a market's strike fields disagree with its label. If you
  see this on **every** market, my reading of Kalshi's strike fields is wrong for that
  series; send me a few market objects and I'll fix `brackets.py`.
- `dry_run` lines are the trades it would have made, with the edge after fees.

**Stop it instantly:** `touch STOP` in the working directory. No new orders go out while
the file exists; delete it to resume.

## Stations

Only New York (KXHIGHNY, Central Park) and Chicago (KXHIGHCHI, Midway) are enabled. The
others in `stations.json` have unverified series tickers. On startup the engine reads each
series' market rules and disables any station whose rules don't mention its
`rules_keyword`. Check the rules on Kalshi before enabling more.

## Safety settings (`stations.json` → `risk`)

| Setting | Default | What it does |
| --- | --- | --- |
| `margin_f` | 1 | Extra °F of safety on top of the rounding math. 0 is more aggressive. |
| `max_contracts_per_order` | 10 | Cap per order |
| `max_exposure_per_event` | 20.0 | Dollars at risk per city per day |
| `max_exposure_per_day` | 50.0 | Dollars at risk across all cities per day |
| `min_edge_per_contract` | 0.01 | Minimum profit per contract after fees |
| `max_price` | 0.98 | Most it will pay for a YES it believes has won |
| `require_tenths` | true | Ignore whole-degree readings without a T-group |
| `skip_maintenance_flag` | true | Ignore reports ending in `$` (station needs maintenance) |
| `spike_c` | 4.0 | Hold a jump this large until a later report confirms it |
| `fee_multiplier` | 1.0 | Set from Kalshi's fee schedule if your series has one |

## What can still go wrong

- **Data errors.** A bad reading can raise the bound wrongly. The spike filter,
  maintenance-flag check and margin reduce this but can't remove it.
- **Settlement differs from the live data.** Kalshi settles on the final NWS climate
  report and can review results that don't match the METAR highs. Rare, but it's the
  risk you're paid for.
- **Small edges.** Most of these trades make a few cents per contract. One mistake can
  erase many wins, so keep the limits small.
- **Speed.** Reports reach aviationweather.gov seconds to minutes after the reading. The
  engine reacts within one poll (5 s near each station's report minute, 60 s otherwise);
  the order itself adds milliseconds. Others watching the same feed are just as fast.
- **NO positions.** Kalshi's order API quotes the YES side, so buying NO is sent as
  selling YES. If you already hold YES in that market, the sale reduces it instead.

Not financial advice. Test on demo with small limits before using real money.
