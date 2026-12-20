# tempbot: trade today's high/low temperature markets

`bot.py` runs in a loop. It finds today's "Highest temperature in ..." and "Lowest temperature
in ..." events on Kalshi, works out a probability for every temperature range from public
weather data, and keeps a bid and an ask resting on each range around that probability. When
the weather or the order book moves, it cancels and re-posts those orders. It trades
immediately only when a price is far from its estimate, and it sells what it holds once the
estimate turns against it.

It runs in **paper mode** by default: it reads real markets and real weather, then logs what
it would do. With `--live` it sends orders to the **demo** exchange. Real money needs
`KALSHI_ENV=prod CONFIRM_PROD=1` as well.

## Run it

From the `kalshi-fast` folder, using the same venv as `demo.py`:

```
.venv/bin/pip install requests cryptography          # skip if demo.py already works

# 1. put your email in tempbot/config.json under "contact" (weather.gov asks for one)

# 2. paper mode: no key needed, no orders sent
.venv/bin/python3 tempbot/bot.py

# 3. real orders on the demo exchange
export KALSHI_KEY_ID=<demo key id> KALSHI_KEY_PATH=~/Downloads/kalshi-demo.pem
.venv/bin/python3 tempbot/bot.py --live
```

It runs until you stop it:

| To | Do |
| --- | --- |
| Stop and cancel every order it placed | Ctrl+C |
| Pause and cancel everything, but keep it running | `touch tempbot/STOP` (remove the file to resume) |
| Run for a fixed time | `--max-runtime 3600` (seconds) |
| See what it did | console, plus `tempbot/logs/tempbot-YYYYMMDD.jsonl` (one JSON object per line) |

To leave it running on a laptop overnight: `caffeinate -i .venv/bin/python3 tempbot/bot.py --live`
on a Mac. An always-on machine is better.

Add these to `.gitignore`: `tempbot/logs/`, `tempbot/.forecast_urls.json` and `tempbot/budget-*.json`.

## What it does each cycle (every 10 s)

1. **Find events** (every 10 minutes). It looks for weather series whose titles mention the
   highest or lowest temperature, then picks the event for today. The station comes from the
   market rules: "Chicago (CLIMDW)" means NWS climate station KMDW. The climate day runs from
   24 hours before the close until the close, which is local standard-time midnight.
2. **Get weather.**
   - Hourly METARs from aviationweather.gov, checked every cycle from :45 to :59 (when the
     routine report arrives) and every minute otherwise, so special reports are caught too.
   - The NWS hourly forecast from weather.gov, refreshed every 20 minutes.
3. **Estimate** the probability of each whole-degree outcome (`model.py`).
4. **Quote and trade** each range (`strategy.py`), then fix up its resting orders.

### Why hourly METARs, not the 5-minute feed

The hourly report carries the temperature in tenths of °C, and its remarks also carry the
6-hour and 24-hour max and min. Those are the same sensor readings the official climate
report is built from. The 5-minute feed rounds to whole °C, which is about 2°F of uncertainty
on a market whose ranges are 2°F wide. It also arrives 5 to 10 minutes late and has had long
outages. A temperature peak doesn't come and go in five minutes, so the hourly feed loses
almost nothing on timing and is much more precise.

### The model

The final high equals the larger of two things: the highest temperature seen so far, and the
highest temperature still to come.

- **Seen so far** is the maximum of the hourly readings and the 6-hour and 24-hour max groups
  since the day started. The true peak can fall between reports, so the model adds a small
  positive gap (`gap_sd_f`).
- **Still to come** is the NWS hourly forecast for the rest of the day. The forecast is shifted
  by how wrong it is right now: if it called for 40°F at this hour and the station reads 42°F,
  the rest of the day is raised by 2°F, with the shift fading over a few hours (`bias_tau_h`).
  The uncertainty grows with how far away the forecast peak is (`sigma0_f`,
  `sigma_per_hour_f`, capped at `sigma_max_f`).
- 6,000 simulated days give a probability for every whole °F, which becomes a probability for
  each range, such as "75° to 76°", "68° or below" or "77° or above".

The same inputs always give the same numbers, so quotes don't flicker between cycles. Lows work
the same way with the signs flipped.

This is where the edge comes from. Early in the day the model mostly follows the forecast, and
so does everyone else. Once the peak has passed, or the temperature already sits inside a
range, the outcome is nearly settled, and the market is often slow to price that in.

### The strategy

For each range, with p = the model's probability:

- **fair** = p, nudged down when it already holds YES and up when it holds NO, so it leans
  toward getting flat.
- **Bid** at fair − `edge` − maker fee. **Ask** at fair + `edge` + maker fee. Both are rounded
  away from fair to whole cents and posted as post-only (they never cross the book).
- **Take** with immediate-or-cancel only when the best ask is below fair − `take_edge` − taker
  fee, or the best bid is above fair + `take_edge` + taker fee. The same direction on the same
  range waits `take_cooldown_s` before trading again. The opposite direction (getting out) is
  never held back.
- A resting order is kept if it is within `requote_tolerance` of the new price and still on the
  right side of fair. Otherwise it is cancelled and replaced. Each order costs rate-limit
  tokens and queue position, so it doesn't re-post for a 1-cent change.
- Fees: taker 0.07 × p × (1 − p) and maker 0.0175 × p × (1 − p) per contract, rounded up
  (`fee_multiplier` scales both).

### Safety

For an event, it cancels its orders and stops quoting when any of these is true:

- the market closes within `stop_before_close_min`
- no METAR for `stale_obs_min` minutes
- no forecast newer than `stale_forecast_h` hours
- the model's mean is more than `sanity_max_diff_f` °F from the mean the market implies (a
  sign that it has the wrong station or day)
- market data can't be read

Once an event's exposure reaches `max_event_exposure` dollars, or all events together reach
`max_total_exposure`, it only places orders that reduce a position. Each range is capped at
`max_position` contracts, and each cycle sends at most `max_actions_per_cycle` orders and
cancels. Every order it sends has a client order id starting with `tb`, and at startup it
cancels any `tb` orders left over from an earlier run.

## Spending cap

`max_spend` in `config.json` (default **$10**) is a hard limit on how much money the bot can have
out at once:

> money gone from your account since the budget started + money tied up in its resting orders
> + the cost of the order it is about to send

Every order is checked against it before it is sent. An order that would go over is not sent,
and once the cap is reached the bot only places orders that close positions. Closing costs
nothing and frees budget. Buying YES costs the price, selling YES you don't hold (buying NO)
costs 1 − price, and fees are included. Winnings that settle back into your account free budget
again, so this caps your loss, not the number of trades.

The starting balance is saved in `tempbot/budget-demo.json` (or `budget-prod.json`) the first time
it runs live, so restarting the bot does not give it a fresh $10. To start the budget over from
your current balance, run it once with `--reset-budget`.

The bot assumes the account is used only by it. If you trade by hand on the same account while it
runs, that counts against the budget too. If Kalshi holds cash for resting orders, those orders
get counted twice, which only makes the bot stop sooner, never later. The console shows
`budget at_cap=True used=...` when it hits the limit.

## Settings (`config.json`)

| Setting | Default | Meaning |
| --- | --- | --- |
| `contact` | | your email, sent to weather.gov in the User-Agent |
| `series` | `[]` | limit to these series, e.g. `["KXHIGHNY","KXHIGHCHI"]`; empty = all it can find |
| `max_events` | 8 | at most this many events at once |
| `cycle_s` | 10 | seconds between cycles |
| `trade_tomorrow` | false | also trade tomorrow's event once it opens (forecast only, no observations yet) |
| `max_spend` | 10 | hard cap in dollars (see Spending cap) |
| `edge` | 0.04 | how far from fair (in dollars) the resting quotes sit |
| `take_edge` | 0.12 | how far off a price must be to trade immediately |
| `quote_size` | 3 | contracts per order |
| `max_position` | 15 | max contracts held per range, either side |
| `inventory_skew` | 0.03 | how much fair moves per `max_position` held |
| `max_event_exposure` / `max_total_exposure` | 15 / 40 | dollars at risk before it only reduces |
| `take_cooldown_s` | 30 | wait between immediate trades in the same direction on a range |
| `min_return` | 0.08 | skip a resting quote whose expected profit is under 8% of the money it ties up (exits always allowed) |
| `take_profit` | 0.10 | sell a position as soon as selling locks in at least this much profit per contract, after fees (0 = off) |
| `stop_loss` | 0 (off) | sell once the loss per contract reaches this. Off by default: on thin markets it mostly sells at the worst price |
| `exit_retry_s` | 60 | after a take-profit or stop-loss order fills nothing, wait this many seconds before trying that range again |
| `requote_tolerance` | 0.02 | keep a resting order if it's within this of the new price |
| `stop_before_close_min` | 20 | stop quoting this close to the market close |
| `stale_obs_min` / `stale_forecast_h` | 100 / 4 | data age limits |
| `sanity_max_diff_f` | 6 | max °F gap between the model and the market before it stands aside |
| `model` | | model parameters (see below) |

## Calibrate before trusting it

The model parameters are reasonable guesses, not fitted values. Before putting real money
behind them, check them against history:

1. Download a season of hourly METARs for a few stations (Iowa Environmental Mesonet ASOS
   archive) and the official daily highs and lows (NWS CLI reports, or the NCEI daily summaries).
2. Replay each day hour by hour through `model.estimate` and score the probabilities against the
   real outcome (Brier score, or a reliability plot: of the times it said 70%, did 70% happen?).
3. Tune `gap_sd_f`, `sigma0_f`, `sigma_per_hour_f` and `bias_tau_h` until the probabilities are
   honest. Archived NWS forecasts are hard to get, so you may want to start saving the hourly
   forecast yourself now.

The paper-mode log is also a test: it records every estimate next to the market prices, so after
a week you can see whether the model or the market was closer.

## Limits

- Settlement uses The Weather Company's copy of the NWS climate data. This bot assumes it
  matches the station's METARs to the nearest °F. Odd days (a sensor outage, a late correction)
  can settle differently.
- The 6-hour and 24-hour groups are in tenths of °C and convert cleanly. A reading exactly on a
  °F rounding boundary is a coin flip.
- Low-temperature series were listed but had no open markets when this was written. The bot picks
  them up when they open.
- On demo, few other traders mean fills come mostly from the demo market makers, so demo profit
  says little about real markets.
- Rate limits: the Basic tier allows about 10 orders a second. The bot sends at most
  `max_actions_per_cycle` (24) orders and cancels per 10-second cycle, and only re-posts what
  changed, so it stays well under that. With many events, the first few cycles are spent
  putting quotes up.

## Tests

```
cd tempbot && ../.venv/bin/python3 -m unittest -v test_tempbot.py
```

The tests cover METAR parsing (including the 6-hour and 24-hour groups), that late in the day the
estimate stays near the high already seen, that early in the day it follows the forecast, the bias
shift, lows, range parsing, quotes, takes, that orders never cross the book, the position limits,
and reduce-only.

This is a school project, not financial advice. Run it on demo first, and keep sizes tiny if you
ever try it on prod.
