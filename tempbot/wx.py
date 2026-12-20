"""Weather data: METAR observations (aviationweather.gov) and the NWS hourly forecast (api.weather.gov).

METARs are used rather than the 5-minute feed: their T-group gives tenths of a degree
Celsius, and the six-hourly and midnight reports carry the station's own max/min over
the hours between reports. The 5-minute feed is whole degrees and arrives late.
"""
from __future__ import annotations

import json
import os
import re
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

AWC = os.environ.get("AWC_BASE", "https://aviationweather.gov").rstrip("/")
NWS = os.environ.get("NWS_BASE", "https://api.weather.gov").rstrip("/")

_BODY = re.compile(r"^(M?\d{2})/(M?\d{2})?$")
_TGRP = re.compile(r"^T([01])(\d{3})(?:[01]\d{3})?$")
_MAX6 = re.compile(r"^1([01])(\d{3})$")
_MIN6 = re.compile(r"^2([01])(\d{3})$")
_EXT24 = re.compile(r"^4([01])(\d{3})([01])(\d{3})$")


def c_to_f(c: float) -> float:
    return c * 9 / 5 + 32


def _tenths(sign, digits):
    v = int(digits) / 10
    return -v if sign == "1" else v


@dataclass
class Metar:
    station: str
    t: datetime                    # observation time, UTC
    kind: str                      # METAR or SPECI
    temp_c: float | None
    tenths: bool                   # True when temp came from the T-group
    max6_c: float | None = None    # 6-hour max ending at t
    min6_c: float | None = None
    max24_c: float | None = None   # 24-hour max/min ending at t (midnight standard-time report)
    min24_c: float | None = None
    maintenance: bool = False      # "$": station needs maintenance
    raw: str = ""


def parse_metar(raw: str, now: datetime) -> Metar:
    tok = raw.split()
    i, kind = 0, "METAR"
    if tok and tok[0] in ("METAR", "SPECI"):
        kind, i = tok[0], 1
    st, ts = tok[i], tok[i + 1]
    if not re.fullmatch(r"\d{6}Z", ts):
        raise ValueError("no time group")
    day, hh, mm = int(ts[:2]), int(ts[2:4]), int(ts[4:6])
    y, m = now.year, now.month
    for _ in range(2):
        try:
            t = datetime(y, m, day, hh, mm, tzinfo=timezone.utc)
            if t <= now + timedelta(hours=2):
                break
        except ValueError:
            pass
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    else:
        raise ValueError("bad date")
    rest = tok[i + 2:]
    body, rmk = (rest[:rest.index("RMK")], rest[rest.index("RMK") + 1:]) if "RMK" in rest else (rest, [])
    mt = Metar(st, t, kind, None, False, raw=raw, maintenance=raw.rstrip().endswith("$"))
    for x in body:
        if (g := _BODY.match(x)):
            v = g.group(1)
            mt.temp_c = float(-int(v[1:]) if v.startswith("M") else int(v))
            break
    for x in rmk:
        if (g := _TGRP.match(x)):
            mt.temp_c, mt.tenths = _tenths(g.group(1), g.group(2)), True
        elif (g := _MAX6.match(x)):
            mt.max6_c = _tenths(g.group(1), g.group(2))
        elif (g := _MIN6.match(x)):
            mt.min6_c = _tenths(g.group(1), g.group(2))
        elif (g := _EXT24.match(x)):
            mt.max24_c, mt.min24_c = _tenths(g.group(1), g.group(2)), _tenths(g.group(3), g.group(4))
    return mt


class Metars:
    """Keeps every report seen per station; one request covers all stations."""

    def __init__(self, user_agent: str):
        self.s = requests.Session()
        self.s.headers["User-Agent"] = user_agent
        self.by_station: dict[str, dict[str, Metar]] = {}
        self.last_fetch = 0.0

    def poll(self, stations: list[str], hours: int = 30) -> int:
        """Fetch new reports. Stations seen before only need the last few hours, which keeps
        each request small. If the combined request fails (aviationweather.gov returns 502s
        under load), each station is fetched on its own. Raises only if every request fails."""
        if not stations:
            return 0
        fresh = [st for st in stations if st not in self.by_station]
        known = [st for st in stations if st in self.by_station]
        new, ok, last_err = 0, False, None
        for group, h in ((fresh, hours), (known, 3)):
            if not group:
                continue
            try:
                new += self._fetch(group, h)
                ok = True
                continue
            except requests.RequestException as e:
                last_err = e
            if len(group) == 1:
                continue
            for st in group:                      # fall back to one station at a time
                try:
                    new += self._fetch([st], h)
                    ok = True
                except requests.RequestException as e:
                    last_err = e
        if not ok and last_err is not None:
            raise last_err
        self.last_fetch = time.time()
        return new

    def _fetch(self, ids: list[str], hours: int) -> int:
        r = self.s.get(f"{AWC}/api/data/metar", params={"ids": ",".join(ids), "format": "json", "hours": hours},
                       timeout=15)
        if r.status_code == 204:
            for st in ids:
                self.by_station.setdefault(st, {})
            return 0
        r.raise_for_status()
        now = datetime.now(timezone.utc)
        new = 0
        for st in ids:
            self.by_station.setdefault(st, {})
        for o in r.json():
            raw = (o.get("rawOb") or o.get("rawText") or "").strip()
            if not raw:
                continue
            try:
                m = parse_metar(raw, now)
            except (ValueError, IndexError):
                continue
            d = self.by_station.setdefault(m.station, {})
            if raw not in d:
                d[raw] = m
                new += 1
        return new

    def reports(self, station: str) -> list[Metar]:
        return sorted(self.by_station.get(station, {}).values(), key=lambda m: m.t)


class Forecasts:
    """NWS hourly forecast per station, located through /stations and /points; cached."""

    def __init__(self, user_agent: str, cache_file: Path, refresh_s: int = 1200):
        self.s = requests.Session()
        self.s.headers.update({"User-Agent": user_agent, "Accept": "application/geo+json"})
        self.cache_file = cache_file
        self.refresh_s = refresh_s
        try:
            self.urls = json.loads(cache_file.read_text())
        except (OSError, ValueError):
            self.urls = {}
        self.data: dict[str, tuple[float, list[tuple[datetime, float]]]] = {}

    def _url(self, station: str) -> str:
        if station in self.urls:
            return self.urls[station]
        st = self.s.get(f"{NWS}/stations/{station}", timeout=15)
        st.raise_for_status()
        lon, lat = st.json()["geometry"]["coordinates"][:2]
        pt = self.s.get(f"{NWS}/points/{lat:.4f},{lon:.4f}", timeout=15)
        pt.raise_for_status()
        url = pt.json()["properties"]["forecastHourly"]
        self.urls[station] = url
        try:
            self.cache_file.write_text(json.dumps(self.urls, indent=1))
        except OSError:
            pass
        return url

    def get(self, station: str) -> tuple[float, list[tuple[datetime, float]]]:
        """(fetched_at, [(period start UTC, temp F)]), refreshed every refresh_s."""
        have = self.data.get(station)
        if have and time.time() - have[0] < self.refresh_s:
            return have
        try:
            r = self.s.get(self._url(station), timeout=20)
            r.raise_for_status()
            out = []
            for p in r.json()["properties"]["periods"]:
                t = datetime.fromisoformat(p["startTime"]).astimezone(timezone.utc)
                v = float(p["temperature"])
                if p.get("temperatureUnit", "F") == "C":
                    v = c_to_f(v)
                out.append((t, v))
            self.data[station] = (time.time(), out)
        except (requests.RequestException, KeyError, ValueError):
            if not have:
                raise
        return self.data[station]
