"""Weather signal engine for Kalshi daily-high markets.

    python3 trader.py                      # dry run: logs what it would trade, sends nothing
    python3 trader.py --live               # sends orders through ../cpp/kalshi-fast --gateway

Loop:
  1. Poll aviationweather.gov for METARs. Fast (every few seconds) in a window around
     each station's usual report minute, slow (every minute) otherwise, to catch
     special reports (SPECI) without hammering the server.
  2. Each new report gives a lower bound on today's official high (see metar.py).
  3. When the bound rises, fetch the day's Kalshi markets for that city and find ranges
     that can no longer win (or "X or above" ranges that already have).
  4. If the price still leaves an edge after fees, send an immediate-or-cancel order,
     within per-order, per-event and per-day limits. Nothing ever rests on the book.

Everything is logged to logs/weather-YYYYMMDD.jsonl. Create a file named STOP in the
working directory to stop new orders immediately (the loop keeps logging).
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import requests

import metar as M
from brackets import evaluate
from gateway import Gateway, GatewayError
from kalshi_auth import API, base_url, env_name, signer_from_env

AWC = os.environ.get("AWC_BASE", "https://aviationweather.gov").rstrip("/")
UA = "kalshi-fast-weather/1.0 (personal project)"
MONTHS = "JAN FEB MAR APR MAY JUN JUL AUG SEP OCT NOV DEC".split()
HERE = Path(__file__).resolve().parent

DEFAULT_RISK = {
    "margin_f": 1,                  # extra degrees of safety on top of the rounding math
    "max_contracts_per_order": 10,
    "max_exposure_per_event": 20.0,  # dollars at risk per city-day
    "max_exposure_per_day": 50.0,    # dollars at risk across all cities per climate day
    "min_edge_per_contract": 0.01,   # dollars, after fees
    "max_price": 0.98,               # never pay more than this for a locked-in YES
    "fee_multiplier": 1.0,           # check Kalshi's fee schedule for your series
    "require_tenths": True,          # only use readings with a T-group (tenths of a degree)
    "skip_maintenance_flag": True,   # ignore reports ending in "$"
    "spike_c": 4.0,                  # hold a jump this large until a later report confirms it
    "poll_fast_s": 5,
    "poll_slow_s": 60,
    "window_before_min": 2,
    "window_after_min": 5,
    "recheck_s": 30,                 # re-check prices this often even without new data
    "cooldown_s": 20,                # wait between orders on the same market
}


def event_ticker(series: str, d) -> str:
    return f"{series}-{d:%y}{MONTHS[d.month - 1]}{d.day:02d}"


class Log:
    def __init__(self, folder: Path):
        folder.mkdir(parents=True, exist_ok=True)
        self.folder = folder
        self.once = set()

    def __call__(self, kind: str, **kw):
        now = datetime.now(timezone.utc)
        rec = {"t": now.isoformat(timespec="milliseconds"), "kind": kind, **kw}
        with open(self.folder / f"weather-{now:%Y%m%d}.jsonl", "a") as f:
            f.write(json.dumps(rec, default=str) + "\n")
        msg = " ".join(f"{k}={v}" for k, v in kw.items())
        print(f"{now:%H:%M:%S} {kind:9} {msg}", file=sys.stderr, flush=True)

    def first(self, key, kind: str, **kw):
        if key not in self.once:
            self.once.add(key)
            self(kind, **kw)


class Station:
    def __init__(self, cfg: dict):
        self.cfg = cfg
        self.id = cfg["station"]
        self.off = cfg["std_utc_offset"]
        self.bound = {}               # climate date -> (lower bound F, source)
        self.last_ok = None           # (obs_time, temp_c) of the last accepted reading
        self.pending = []             # big jumps waiting for confirmation
        self.routine_minute = None
        self.dirty = False
        self.last_check = 0.0

    def accept(self, m: M.Metar, spike_c: float) -> list[M.Metar]:
        """Spike filter: a reading far above the last good one must be confirmed by a later report."""
        out = []
        if m.temp_c is None:
            return out
        if self.last_ok and m.temp_c - self.last_ok[1] > spike_c and (m.obs_time - self.last_ok[0]).total_seconds() < 5400:
            self.pending.append(m)
            return out
        for p in list(self.pending):
            if m.obs_time > p.obs_time and m.temp_c >= p.temp_c - 1.5:
                out.append(p)
            if m.obs_time > p.obs_time:
                self.pending.remove(p)
        out.append(m)
        self.last_ok = (m.obs_time, m.temp_c)
        return out


def fetch_metars(sess, ids, hours):
    r = sess.get(f"{AWC}/api/data/metar", params={"ids": ",".join(ids), "format": "json", "hours": hours}, timeout=10)
    if r.status_code == 204:
        return []
    r.raise_for_status()
    out = []
    for o in r.json():
        raw = o.get("rawOb") or o.get("rawText") or o.get("raw_text")
        if raw:
            out.append(raw.strip())
    return out


def main():
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("--config", default=str(HERE / "stations.json"))
    a.add_argument("--live", action="store_true", help="actually send orders (default: dry run)")
    a.add_argument("--gateway", default=str(HERE.parent / "cpp" / "kalshi-fast"))
    a.add_argument("--kill-file", default="STOP")
    a.add_argument("--log-dir", default="logs")
    a.add_argument("--max-runtime", type=float, default=0, help="seconds; 0 = run until stopped")
    a.add_argument("--skip-rules-check", action="store_true")
    args = a.parse_args()

    cfg = json.load(open(args.config))
    risk = {**DEFAULT_RISK, **cfg.get("risk", {})}
    log = Log(Path(args.log_dir))
    if args.live and env_name() == "prod" and os.environ.get("CONFIRM_PROD") != "1":
        raise SystemExit("Live trading on PROD needs CONFIRM_PROD=1 as well. Run on demo first.")

    sess = requests.Session()
    sess.headers["User-Agent"] = UA
    ksess = requests.Session()
    signer = signer_from_env(required=args.live)

    def kget(path, params=None):
        h = signer.headers("GET", path) if signer else {}
        r = ksess.get(base_url() + path, params=params, headers=h, timeout=10)
        r.raise_for_status()
        return r.json()

    stations = [Station(s) for s in cfg["stations"] if s.get("enabled")]
    if not stations:
        raise SystemExit("no stations enabled in the config")

    # Check each series' rules mention the station we think settles it.
    if not args.skip_rules_check:
        for st in list(stations):
            try:
                mk = kget(f"{API}/markets", {"series_ticker": st.cfg["series"], "limit": 1}).get("markets", [])
            except requests.RequestException as e:
                raise SystemExit(f"cannot reach Kalshi to check rules: {e}")
            rules = (mk[0].get("rules_primary") or "") if mk else ""
            kw = st.cfg.get("rules_keyword", "")
            if not mk or (kw and kw.lower() not in rules.lower()):
                log("disabled", station=st.id, series=st.cfg["series"],
                    why=f"market rules do not mention {kw!r}; check the series ticker and station")
                stations.remove(st)
        if not stations:
            raise SystemExit("no stations left after the rules check")

    ids = [s.id for s in stations]
    by_id = {s.id: s for s in stations}

    # Learn each station's routine report minute from the last day of METARs.
    seen = set()
    try:
        hist = fetch_metars(sess, ids, 24)
    except requests.RequestException as e:
        raise SystemExit(f"cannot reach aviationweather.gov: {e}")
    mins = collections.defaultdict(collections.Counter)
    now = datetime.now(timezone.utc)
    for raw in hist:
        try:
            m = M.parse(raw, now)
        except (ValueError, IndexError):
            continue
        if m.kind == "METAR" and m.station in by_id:
            mins[m.station][m.obs_time.minute] += 1
    for st in stations:
        st.routine_minute = mins[st.id].most_common(1)[0][0] if mins[st.id] else 51
    log("start", mode="LIVE" if args.live else "dry-run", env=env_name(),
        stations={s.id: f":{s.routine_minute:02d}" for s in stations}, risk=risk)

    gw = Gateway(args.gateway) if args.live else None
    exp_event = collections.defaultdict(float)
    exp_day = collections.defaultdict(float)
    last_order = {}
    broken = False
    t0 = time.time()

    try:
        while True:
            if args.max_runtime and time.time() - t0 > args.max_runtime:
                break
            now = datetime.now(timezone.utc)
            halted = broken or os.path.exists(args.kill_file)

            # 1. new reports -> bounds
            try:
                raws = fetch_metars(sess, ids, 3)
            except requests.RequestException as e:
                log("error", source="aviationweather", error=str(e))
                raws = []
            fresh = []
            for raw in raws:
                if raw in seen:
                    continue
                seen.add(raw)
                try:
                    fresh.append(M.parse(raw, now))
                except (ValueError, IndexError):
                    log.first(("bad", raw), "skip", why="unparseable", raw=raw)
            for m in sorted(fresh, key=lambda x: x.obs_time):
                st = by_id.get(m.station)
                if not st:
                    continue
                if m.maintenance and risk["skip_maintenance_flag"]:
                    log("skip", station=st.id, why="maintenance flag ($)", raw=m.raw)
                    continue
                for ok in st.accept(m, risk["spike_c"]):
                    for d, lb, src in M.bounds_from(ok, st.off, risk["require_tenths"]):
                        if lb > st.bound.get(d, (-999, ""))[0]:
                            st.bound[d] = (lb, src)
                            st.dirty = True
                            log("bound", station=st.id, date=d, high_at_least_f=lb, source=src)
                if st.pending:
                    log.first(("pend", st.id, st.pending[-1].raw), "hold", station=st.id,
                              why="large jump, waiting for the next report to confirm", raw=st.pending[-1].raw)

            # 2. bounds -> markets -> orders
            for st in stations:
                d = M.climate_date(now, st.off)
                b = st.bound.get(d)
                if not b or (not st.dirty and time.time() - st.last_check < risk["recheck_s"]):
                    continue
                st.dirty, st.last_check = False, time.time()
                ev = event_ticker(st.cfg["series"], d)
                try:
                    markets = kget(f"{API}/markets", {"event_ticker": ev, "status": "open", "limit": 100}).get("markets", [])
                except requests.RequestException as e:
                    log("error", source="kalshi", event=ev, error=str(e))
                    continue
                for mk in markets:
                    tk = mk.get("ticker", "?")
                    close = mk.get("close_time")
                    if close and datetime.fromisoformat(close.replace("Z", "+00:00")) <= now:
                        continue
                    if time.time() - last_order.get(tk, 0) < risk["cooldown_s"]:
                        continue
                    left = min(risk["max_exposure_per_event"] - exp_event[ev], risk["max_exposure_per_day"] - exp_day[d])
                    intent, why = evaluate(mk, b[0], risk, left)
                    if intent is None:
                        if why != "still possible":
                            log.first((tk, why), "pass", market=tk, why=why)
                        continue
                    if halted:
                        log.first((tk, "halted"), "halted", market=tk, would=intent.reason)
                        continue
                    last_order[tk] = time.time()
                    per_cost = intent.cost / intent.count
                    if not args.live:
                        exp_event[ev] += intent.cost
                        exp_day[d] += intent.cost
                        log("dry_run", market=tk, side=intent.side, price=f"{intent.price:.4f}", count=intent.count,
                            at_risk=round(intent.cost, 2), edge=round(intent.edge, 2), why=intent.reason, basis=b[1])
                        continue
                    tag = f"w{int(time.time() * 1000)}"
                    try:
                        res = gw.order(tag, tk, intent.side, intent.price, intent.count, "immediate_or_cancel")
                    except GatewayError as e:
                        broken = True
                        log("halted", why=f"gateway failed: {e}; no more orders this run", market=tk)
                        break
                    body = res.get("body") or {}
                    filled = float(body.get("fill_count") or 0) if res["status"] == 201 else 0.0
                    exp_event[ev] += filled * per_cost
                    exp_day[d] += filled * per_cost
                    log("order", market=tk, side=intent.side, price=f"{intent.price:.4f}", count=intent.count,
                        status=res["status"], filled=filled, rtt_ms=res["rtt_ms"], why=intent.reason, basis=b[1],
                        reply=res["raw"][:300])
                    if res["status"] == -1:
                        broken = True
                        log("halted", why="connection lost mid-order; reconcile by client_order_id before restarting")

            # 3. sleep: fast near each station's report minute, slow otherwise
            mn = datetime.now(timezone.utc).minute
            near = any(
                (mn - s.routine_minute) % 60 <= risk["window_after_min"]
                or (s.routine_minute - mn) % 60 <= risk["window_before_min"]
                for s in stations)
            wait = risk["poll_fast_s"] if near else risk["poll_slow_s"]
            if args.max_runtime:
                wait = max(0.0, min(wait, args.max_runtime - (time.time() - t0)))
            time.sleep(wait)
    except KeyboardInterrupt:
        pass
    finally:
        if gw:
            gw.close()
        log("stop", exposure_by_event=dict(exp_event))


if __name__ == "__main__":
    main()
