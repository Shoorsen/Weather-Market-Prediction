#!/usr/bin/env python3
"""Continuously trades today's highest/lowest temperature markets from public weather data.

    python3 bot.py                  # paper mode: prints and logs what it would do
    python3 bot.py --live           # demo exchange (KALSHI_ENV unset), real orders
    KALSHI_ENV=prod CONFIRM_PROD=1 python3 bot.py --live    # real money

Each cycle (every few seconds):
  1. Find today's open high/low events (every 10 minutes); the station comes from the
     market rules (e.g. "Chicago (CLIMDW)" -> KMDW), the day from the close time.
  2. Pull new METARs and, every 20 minutes, the NWS hourly forecast.
  3. Estimate the probability of every range (model.py).
  4. Keep one resting bid and one resting ask per range around that probability, cancel
     and replace them when the probability or the book moves, and trade immediately only
     on large mispricings (strategy.py).

Stops quoting an event when its data is stale, the model and market disagree wildly, it is
close to the market close, or its exposure limit is hit (then only reduces). A file named
STOP cancels everything and pauses. Ctrl+C cancels every order it placed, then exits.
"""
from __future__ import annotations

import argparse
import collections
import json
import math
import os
import re
import sys
import time
import uuid
import zlib
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

import model as M
import strategy as S
from kalshi_api import Kalshi
from kalshi_auth import env_name, signer_from_env
from wx import Forecasts, Metars

HERE = Path(__file__).resolve().parent
DEFAULT_CFG = {
    "contact": "set-your-email@example.com",   # NWS asks for a contact in the User-Agent
    "series": [],                  # only these series tickers; empty = every high/low series found
    "max_events": 8,
    "cycle_s": 10,
    "discover_s": 600,
    "trade_tomorrow": False,       # also quote tomorrow's events (forecast only)
    "stop_before_close_min": 20,
    "stale_obs_min": 100,          # no new report for this long -> stop quoting that city
    "stale_forecast_h": 4,
    "sanity_max_diff_f": 6,        # model vs market mean further apart -> stop (wrong station/data?)
    "edge": 0.04,                  # extra buffer each side of fair value, dollars
    "take_edge": 0.12,             # cross the spread only when off by more than this
    "quote_size": 3,
    "max_position": 15,            # contracts per range
    "inventory_skew": 0.03,
    "max_spend": 10.0,             # hard cap: net dollars out of the account since the budget started
                                   # + money tied up in resting orders. See README "Spending cap".
    "max_event_exposure": 15.0,    # dollars per city-day; above it only reduce
    "max_total_exposure": 40.0,
    "max_actions_per_cycle": 24,
    "metar_slow_s": 60,            # METAR check interval outside minutes :45-:59 (catches special reports)
    "requote_tolerance": 0.02,     # keep a resting quote if it's within this of the new price...
    "take_cooldown_s": 30,
    "take_profit": 0.10,           # sell a position once that locks in >= this per contract (0 = off)
    "stop_loss": 0.0,              # sell once the loss reaches this per contract (0 = off)
    "exit_retry_s": 60,            # after a take-profit/stop-loss order fills nothing, wait this long to retry
    "min_return": 0.08,            # skip a resting quote whose expected profit / money tied up is below this
                                   # (e.g. selling a 5c longshot ties up 95c to make ~5c); exits always allowed         # wait between immediate trades on the same range
    "fee_multiplier": 1.0,
    "model": {},                   # overrides for model.DEFAULTS
}
CLI = re.compile(r"\bCLI([A-Z]{3})\b")


def iso(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


class Log:
    def __init__(self, folder: Path):
        folder.mkdir(parents=True, exist_ok=True)
        self.folder = folder

    def __call__(self, what, **kw):
        now = datetime.now(timezone.utc)
        with open(self.folder / f"tempbot-{now:%Y%m%d}.jsonl", "a") as f:
            f.write(json.dumps({"t": now.isoformat(timespec="milliseconds"), "log": what, **kw}, default=str) + "\n")
        msg = " ".join(f"{k}={v}" for k, v in kw.items())
        print(f"{now:%H:%M:%S} {what:8} {msg}", flush=True)


class Event:
    def __init__(self, e, kind, station, start, end):
        self.ticker, self.kind, self.station, self.start, self.end = e["event_ticker"], kind, station, start, end
        self.title = e.get("title", "")
        self.markets = e.get("markets") or []
        self.halted = ""
        self.last_line, self.last_line_t = None, 0.0


def discover(k: Kalshi, cfg, log, now):
    found = []
    try:
        series = k.weather_series()
    except requests.RequestException as e:
        log("error", where="series", error=str(e))
        return None
    for s in series:
        title = (s.get("title") or "").lower()
        kind = "high" if "highest" in title or "maximum" in title else "low" if "lowest" in title or "minimum" in title else None
        if not kind or "temp" not in title or (cfg["series"] and s["ticker"] not in cfg["series"]):
            continue
        try:
            events = k.open_events(s["ticker"])
        except requests.RequestException:
            continue
        for e in events:
            ms = e.get("markets") or []
            closes = [iso(m["close_time"]) for m in ms if m.get("close_time")]
            if not closes:
                continue
            end = min(closes)
            start = end - timedelta(hours=24)
            today = start <= now < end
            if not (today or (cfg["trade_tomorrow"] and now < start < now + timedelta(hours=24))):
                continue
            rules = " ".join((m.get("rules_primary") or "") + " " + (m.get("rules_secondary") or "") for m in ms[:2])
            g = CLI.search(rules)
            if not g:
                log("skip", event=e["event_ticker"], why="no CLIxxx station code in the rules")
                continue
            found.append(Event(e, kind, "K" + g.group(1), start, end))
    found.sort(key=lambda ev: ev.end)
    return found[: cfg["max_events"]]


def market_mean(markets):
    """Mean of the market's implied distribution from mid prices (rough sanity check)."""
    num = den = 0.0
    for m in markets:
        r = S.yes_range(m)
        b, a = S._f(m.get("yes_bid_dollars")) or 0.0, S._f(m.get("yes_ask_dollars"))
        if r is None or a is None:
            continue
        mid = (b + min(a, 1.0)) / 2
        lo, hi = r
        x = (lo + hi) / 2 if lo is not None and hi is not None else (hi - 1 if lo is None else lo + 1)
        num += mid * x
        den += mid
    return num / den if den > 0.3 else None


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--live", action="store_true", help="send real orders (default: paper mode)")
    ap.add_argument("--config", default=str(HERE / "config.json"))
    ap.add_argument("--log-dir", default=str(HERE / "logs"))
    ap.add_argument("--kill-file", default=str(HERE / "STOP"))
    ap.add_argument("--max-runtime", type=float, default=0, help="seconds; 0 = forever")
    ap.add_argument("--reset-budget", action="store_true",
                    help="start the max_spend budget over from the current balance")
    args = ap.parse_args()
    cfg = dict(DEFAULT_CFG)
    if Path(args.config).exists():
        cfg.update(json.loads(Path(args.config).read_text()))
    log = Log(Path(args.log_dir))
    if args.live and env_name() == "prod" and os.environ.get("CONFIRM_PROD") != "1":
        sys.exit("Live trading on PROD also needs CONFIRM_PROD=1. Run it on demo first.")

    if "example.com" in cfg["contact"]:
        print("note: put your email in config.json \"contact\" (weather.gov asks for one in the User-Agent)")
    k = Kalshi(signer_from_env(required=args.live))

    # --- spending cap -------------------------------------------------------------------
    # The budget starts from the account balance the first time the bot runs live, and that
    # starting point is saved, so restarting the bot does not reset it (--reset-budget does).
    budget_file = HERE / f"budget-{env_name()}.json"
    start_balance = None
    if args.live:
        bal = k.balance()
        if budget_file.exists() and not args.reset_budget:
            start_balance = float(json.loads(budget_file.read_text())["start_balance"])
        else:
            start_balance = bal
            budget_file.write_text(json.dumps({"start_balance": bal, "started": time.time()}))
        log("budget", max_spend=cfg["max_spend"], start_balance=round(start_balance, 2),
            balance=round(bal, 2), spent=round(start_balance - bal, 2))
    budget = {"used": 0.0, "blocked": 0}
    pos_now: dict[str, int] = {}

    def fee(price, n, taker):
        return math.ceil((0.07 if taker else 0.0175) * cfg["fee_multiplier"] * price * (1 - price) * n * 100) / 100

    def order_cost(ticker, side, price, size, taker):
        """Worst-case dollars this order can add: buying YES costs price, selling YES you
        don't hold (= buying NO) costs 1 - price. Closing an existing position costs nothing."""
        q = pos_now.get(ticker, 0)
        closing = min(size, -q) if side == "bid" and q < 0 else min(size, q) if side == "ask" and q > 0 else 0
        each = price if side == "bid" else 1 - price
        return (size - closing) * each + fee(price, size, taker)
    ua = f"(kalshi-fast tempbot, {cfg['contact']})"
    metars, fcs = Metars(ua), Forecasts(ua, HERE / ".forecast_urls.json")
    prefix = f"tb{uuid.uuid4().hex[:6]}-"
    mine: dict[str, dict] = {}         # client_order_id -> {ticker, side, price, size, order_id}
    paper: dict[str, dict] = {}        # paper mode's pretend resting orders
    events: list[Event] = []
    last_disc, last_poll, t0 = 0.0, 0.0, time.time()
    seq = 0
    last_take: dict[tuple[str, str], float] = {}
    exit_miss: dict[str, float] = {}   # ticker -> when a take-profit/stop-loss order last filled nothing
    last_fill = 0.0                    # contracts filled immediately by the most recent place()
    log("start", mode="LIVE" if args.live else "paper", env=env_name(), prefix=prefix,
        risk={x: cfg[x] for x in ("edge", "take_edge", "quote_size", "max_position", "max_event_exposure")})

    def cancel(o, why):
        if not args.live:
            paper.pop(o["coid"], None)
            budget["used"] -= o.get("cost", 0)
            log("paper", action="cancel", market=o["ticker"], side=o["side"], price=o["price"], why=why)
            return
        st, body = k.cancel(o["order_id"], o["ticker"])
        mine.pop(o["coid"], None)
        budget["used"] -= o.get("cost", 0)
        log("cancel", market=o["ticker"], side=o["side"], price=o["price"], status=st, why=why)

    def place(ticker, side, price, size, tif, why):
        nonlocal seq, last_fill
        seq += 1
        last_fill = 0.0
        coid = f"{prefix}{seq}"
        taker = tif != "good_till_canceled"
        cost = order_cost(ticker, side, price, size, taker)
        if cost > 0.005 and budget["used"] + cost > cfg["max_spend"] + 1e-9:
            budget["blocked"] += 1
            return False
        budget["used"] += cost
        rec = {"coid": coid, "ticker": ticker, "side": side, "price": price, "size": size,
               "remaining": size, "cost": 0 if taker else cost}
        if not args.live:
            if tif == "good_till_canceled":
                paper[coid] = rec
            log("paper", action="place", market=ticker, side=side, price=f"{price:.2f}", size=size, tif=tif, why=why)
            return True
        st, body = k.place(ticker, side, price, size, tif, tif == "good_till_canceled", coid)
        last_fill = float(body.get("fill_count") or 0) if st == 201 else 0.0
        if st == 201 and tif == "good_till_canceled" and float(body.get("remaining_count") or size) > 0:
            mine[coid] = {**rec, "order_id": body.get("order_id")}
        log("order", market=ticker, side=side, price=f"{price:.2f}", size=size, tif=tif, status=st,
            filled=body.get("fill_count"), why=why, reply=str(body)[:200])
        return True

    def resting_mine():
        """Our resting orders as {coid: rec}, refreshed from Kalshi in live mode."""
        if not args.live:
            return dict(paper)
        out = {}
        for o in k.resting_orders():
            coid = o.get("client_order_id") or ""
            if coid in mine:
                rec = mine[coid]
                rec["order_id"] = o.get("order_id")
                rec["remaining"] = float(o.get("remaining_count_fp") or 0)
                if rec["size"]:
                    rec["cost"] = rec.get("cost", 0) * rec["remaining"] / rec["size"]
                    rec["size"] = rec["remaining"]
                out[coid] = rec
            elif re.match(r"^tb[0-9a-f]{6}-\d+$", coid):   # left over from an earlier run
                k.cancel(o["order_id"], o["ticker"])
                log("cancel", market=o["ticker"], why="left over from an earlier run")
        for c in list(mine):
            if c not in out:
                mine.pop(c)      # filled or cancelled elsewhere
        return out

    def cancel_all(why):
        for o in list(resting_mine().values()):
            cancel(o, why)

    try:
        while not (args.max_runtime and time.time() - t0 > args.max_runtime):
            cycle_start = time.time()
            now = datetime.now(timezone.utc)
            if os.path.exists(args.kill_file):
                if mine or paper:
                    cancel_all("kill switch")
                    log("halted", why="STOP file present; orders cancelled, waiting")
                time.sleep(cfg["cycle_s"])
                continue

            if time.time() - last_disc > cfg["discover_s"] or not events:
                got = discover(k, cfg, log, now)
                if got is not None:
                    events = got
                    last_disc = time.time()
                    log("events", found=[f"{e.ticker}({e.kind},{e.station})" for e in events])
            stations = sorted({e.station for e in events})

            # METARs: every cycle near the usual report minutes (:45-:59), else every 60 s
            if time.time() - last_poll > (cfg["cycle_s"] if now.minute >= 45 else cfg["metar_slow_s"]):
                try:
                    if metars.poll(stations):
                        log("metar", new_reports=True)
                    last_poll = time.time()
                except requests.RequestException as e:
                    log("error", where="metar", error=str(e)[:160])
                    last_poll = time.time() - (cfg["cycle_s"] if now.minute >= 45 else cfg["metar_slow_s"]) + 30   # retry in ~30 s

            try:
                plist = k.positions() if args.live else []
                pos = {p["ticker"]: round(float(p.get("position_fp") or 0)) for p in plist}
                expo = {p["ticker"]: abs(float(p.get("market_exposure_dollars") or 0)) for p in plist}
                resting = resting_mine()
            except requests.RequestException as e:
                log("error", where="portfolio", error=str(e))
                time.sleep(cfg["cycle_s"])
                continue
            total_expo = sum(expo.values())
            actions = 0
            pos_now = pos
            # money already out of the account + money tied up in our resting orders
            try:
                spent = (start_balance - k.balance()) if args.live else 0.0
            except requests.RequestException as e:
                log("error", where="balance", error=str(e))
                time.sleep(cfg["cycle_s"])
                continue
            budget["used"] = spent + sum(o.get("cost", 0) for o in resting.values())
            if bool(budget["blocked"]) != budget.get("was_blocked", False):   # log only when it changes
                log("budget", at_cap=bool(budget["blocked"]), used=round(budget["used"], 2), max_spend=cfg["max_spend"])
                budget["was_blocked"] = bool(budget["blocked"])
            budget["blocked"] = 0
            over_budget = budget["used"] >= cfg["max_spend"] - 0.01

            for ev in events:
                ours = [o for o in resting.values() if o["ticker"].startswith(ev.ticker + "-")]
                why_halt = ""
                if ev.end - now < timedelta(minutes=cfg["stop_before_close_min"]):
                    why_halt = "closing soon"
                reports = metars.reports(ev.station)
                if not why_halt and ev.start <= now and (not reports or now - reports[-1].t > timedelta(minutes=cfg["stale_obs_min"])):
                    why_halt = "no recent METAR"
                fc = []
                if not why_halt:
                    try:
                        fetched, fc = fcs.get(ev.station)
                        if time.time() - fetched > cfg["stale_forecast_h"] * 3600:
                            why_halt = "forecast stale"
                    except (requests.RequestException, KeyError, ValueError) as e:
                        why_halt = f"no forecast ({e.__class__.__name__})"
                if not why_halt:
                    try:
                        ev.markets = k.markets(ev.ticker)
                    except requests.RequestException as e:
                        why_halt = f"market data error ({e.__class__.__name__})"
                est = None
                if not why_halt:
                    # same inputs -> same simulation, so quotes don't flicker between cycles
                    seed = zlib.crc32(f"{ev.ticker}|{reports[-1].raw if reports else ''}|{fc[:1]}|{now:%H}".encode())
                    est = M.estimate(ev.kind, reports, fc, ev.start, ev.end, now, cfg["model"], seed=seed)
                    if not est.probs:
                        why_halt = "model has no data"
                    elif est.so_far is None and now - ev.start > timedelta(hours=2):
                        why_halt = "no usable observations for today yet"
                    else:
                        mm = market_mean(ev.markets)
                        if mm is not None and abs(mm - est.mean) > cfg["sanity_max_diff_f"]:
                            why_halt = f"model {est.mean:.1f}F vs market {mm:.1f}F too far apart"
                if why_halt:
                    if why_halt != ev.halted:
                        log("pause", event=ev.ticker, why=why_halt)
                    ev.halted = why_halt
                    for o in ours:
                        cancel(o, why_halt)
                    continue
                if ev.halted:
                    log("resume", event=ev.ticker)
                    ev.halted = ""

                ev_expo = sum(v for t, v in expo.items() if t.startswith(ev.ticker + "-"))
                reduce_only = (ev_expo >= cfg["max_event_exposure"] or total_expo >= cfg["max_total_exposure"]
                               or over_budget)
                line = dict(event=ev.ticker, station=ev.station, measure=ev.kind,
                            so_far=None if est.so_far is None else round(est.so_far, 1), mean=round(est.mean, 1),
                            sd=round(est.sd, 2), bias=round(est.bias, 1), exposure=round(ev_expo, 2),
                            reduce_only=reduce_only)
                # only print when something changed (or every 10 minutes), so the console stays readable
                if line != ev.last_line or time.time() - ev.last_line_t > 600:
                    log("model", **line, hours_left=round(est.hours_left, 1))
                    ev.last_line, ev.last_line_t = line, time.time()

                by_side = collections.defaultdict(list)
                for o in ours:
                    by_side[(o["ticker"], o["side"])].append(o)
                for m in ev.markets:
                    if actions >= cfg["max_actions_per_cycle"]:
                        break
                    tk, rng = m["ticker"], S.yes_range(m)
                    if rng is None or m.get("status") not in (None, "active", "open"):
                        for o in by_side[(tk, "bid")] + by_side[(tk, "ask")]:
                            cancel(o, "range unclear or market not active")
                            actions += 1
                        continue
                    p = est.prob_range(*rng)
                    pl = S.plan(m, p, pos.get(tk, 0), cfg, reduce_only)
                    q = pos.get(tk, 0)
                    # our own best resting price on the side an exit would trade into
                    own = (max((o["price"] for o in by_side[(tk, "bid")]), default=None) if q > 0 else
                           min((o["price"] for o in by_side[(tk, "ask")]), default=None))
                    ex = S.exit_check(m, q, expo.get(tk, 0) / abs(q) if q else None, cfg, own)
                    if ex and time.time() - exit_miss.get(tk, 0) >= cfg["exit_retry_s"]:
                        side, px, n, why = ex
                        if place(tk, side, px, n, "immediate_or_cancel", why):
                            actions += 1
                            if last_fill <= 0:
                                exit_miss[tk] = time.time()
                        continue           # quotes for this range resume next cycle
                    if pl.take and time.time() - last_take.get((tk, pl.take[0]), 0) < cfg["take_cooldown_s"]:
                        pl.take = None     # same direction too soon; the opposite direction (an exit) is never held
                    if pl.take:
                        side, px, n = pl.take
                        if place(tk, side, px, n, "immediate_or_cancel", f"{pl.note} (p={p:.3f})"):
                            last_take[(tk, side)] = time.time()
                            actions += 1
                    for side, want in (("bid", pl.bid), ("ask", pl.ask)):
                        have = by_side[(tk, side)]
                        keep = None
                        for o in have:
                            # ...and still on the right side of fair value by at least half the edge
                            safe = (o["price"] <= pl.fair - cfg["edge"] / 2) if side == "bid" else (o["price"] >= pl.fair + cfg["edge"] / 2)
                            if want and keep is None and safe and o["remaining"] >= 1 and \
                                    abs(o["price"] - want[0]) <= cfg["requote_tolerance"] + 1e-9:
                                keep = o
                            else:
                                cancel(o, f"requote (p={p:.3f})")
                                actions += 1
                        if want and not pl.take:
                            q = pos.get(tk, 0)
                            exiting = (side == "bid" and q < 0) or (side == "ask" and q > 0)
                            px = want[0]
                            ret = (pl.fair - px) / px if side == "bid" else (px - pl.fair) / max(0.01, 1 - px)
                            if not exiting and ret < cfg["min_return"]:
                                if keep is not None:
                                    cancel(keep, "return too low for the money tied up")
                                    actions += 1
                                want = None
                        if want and keep is None and not pl.take:
                            if place(tk, side, want[0], want[1], "good_till_canceled", f"quote around p={p:.3f}"):
                                actions += 1

            time.sleep(max(0.0, cfg["cycle_s"] - (time.time() - cycle_start)))
    except KeyboardInterrupt:
        pass
    finally:
        try:
            cancel_all("shutting down")
        except Exception as e:  # never leave quietly with orders out
            log("error", where="shutdown", error=f"{e}; check open orders on Kalshi")
        log("stop")


if __name__ == "__main__":
    main()
