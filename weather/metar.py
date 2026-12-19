"""METAR parsing and the lower bound on the official daily high.

The idea: the official high (NWS daily climate report) is the day's highest reading,
rounded to a whole degree Fahrenheit. Every METAR temperature is an average of readings
taken during that day, so it can never be above the official high. That makes each
METAR a *lower bound* on the official high, and any Kalshi range that sits entirely
below that bound can no longer win.

Precision matters. METAR remarks carry a T-group with tenths of a degree Celsius
(T02560178 = 25.6 C), which narrows the bound a lot compared with the whole-degree
body temperature. The METARs issued every six hours also carry a 6-hour maximum
(10261 = 26.1 C) that covers readings between reports.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone

_BODY_TEMP = re.compile(r"^(M?\d{2})/(M?\d{2})?$")
_TGROUP = re.compile(r"^T([01])(\d{3})(?:[01]\d{3})?$")
_MAX6 = re.compile(r"^1([01])(\d{3})$")


@dataclass
class Metar:
    station: str
    obs_time: datetime          # UTC
    kind: str                   # "METAR" or "SPECI"
    temp_c: float | None        # best available temperature
    temp_prec_c: float          # 0.1 with a T-group, 1.0 from the body only
    max6_c: float | None        # 6-hour maximum, tenths of a degree
    maintenance: bool           # "$" flag: station needs maintenance, data may be off
    raw: str


def _tenths(sign: str, digits: str) -> float:
    v = int(digits) / 10
    return -v if sign == "1" else v


def _whole(tok: str) -> int:
    return -int(tok[1:]) if tok.startswith("M") else int(tok)


def _obs_time(ddhhmm: str, now: datetime) -> datetime:
    """METARs give only day/hour/minute; pick the matching month (today or last month)."""
    day, hh, mm = int(ddhhmm[0:2]), int(ddhhmm[2:4]), int(ddhhmm[4:6])
    y, m = now.year, now.month
    for _ in range(2):
        try:
            t = datetime(y, m, day, hh, mm, tzinfo=timezone.utc)
            if t <= now + timedelta(hours=2):
                return t
        except ValueError:
            pass
        m -= 1
        if m == 0:
            y, m = y - 1, 12
    raise ValueError(f"cannot place time {ddhhmm}")


def parse(raw: str, now: datetime | None = None) -> Metar:
    now = now or datetime.now(timezone.utc)
    toks = raw.split()
    i, kind = 0, "METAR"
    if toks and toks[0] in ("METAR", "SPECI"):
        kind, i = toks[0], 1
    station = toks[i]
    ts = toks[i + 1]
    if not re.fullmatch(r"\d{6}Z", ts):
        raise ValueError(f"no time group in {raw!r}")
    obs = _obs_time(ts[:6], now)
    rest = toks[i + 2:]
    if "RMK" in rest:
        k = rest.index("RMK")
        body, rmk = rest[:k], rest[k + 1:]
    else:
        body, rmk = rest, []

    temp, prec = None, 1.0
    for t in body:
        m = _BODY_TEMP.match(t)
        if m:
            temp = float(_whole(m.group(1)))
            break
    max6 = None
    for t in rmk:
        m = _TGROUP.match(t)
        if m:
            temp, prec = _tenths(m.group(1), m.group(2)), 0.1
            continue
        m = _MAX6.match(t)
        if m:
            max6 = _tenths(m.group(1), m.group(2))
    return Metar(station, obs, kind, temp, prec, max6, raw.rstrip().endswith("$"), raw)


# ---------- bounds ----------

def c_to_f(c: float) -> float:
    return c * 9 / 5 + 32


def lower_bound_f(temp_c: float, prec_c: float) -> int:
    """Lowest whole-degree F official high consistent with a reading of temp_c (+/- prec/2).

    The true value is at least temp_c - prec/2. The official high is at least that, then
    rounded to a whole degree. We round as pessimistically as possible (a value exactly
    on .5 counts as rounding down) so the bound never overstates.
    """
    f_min = c_to_f(temp_c - prec_c / 2)
    return math.ceil(round(f_min - 0.5, 6))


# ---------- climate day ----------

def climate_window(d: date, std_utc_offset_h: int) -> tuple[datetime, datetime]:
    """The NWS climate day is midnight to midnight local *standard* time, all year.

    (During daylight saving time that is 1:00 AM to 12:59 AM the next day on the clock.)
    """
    start = datetime(d.year, d.month, d.day, tzinfo=timezone.utc) - timedelta(hours=std_utc_offset_h)
    return start, start + timedelta(days=1)


def climate_date(t: datetime, std_utc_offset_h: int) -> date:
    return (t + timedelta(hours=std_utc_offset_h)).date()


def bounds_from(m: Metar, std_utc_offset_h: int, require_tenths: bool = True) -> list[tuple[date, int, str]]:
    """(climate date, lower bound in F, source) pairs this report supports."""
    out = []
    if m.temp_c is not None and (m.temp_prec_c <= 0.1 or not require_tenths):
        out.append((climate_date(m.obs_time, std_utc_offset_h), lower_bound_f(m.temp_c, m.temp_prec_c),
                    f"{m.kind} {m.obs_time:%H%M}Z temp {m.temp_c:g}C"))
    if m.max6_c is not None:
        # The 6-hour max covers roughly the six hours before the report. Use it only when
        # that whole window falls inside one climate day.
        end = m.obs_time
        start = end - timedelta(hours=6, minutes=10)
        d = climate_date(end, std_utc_offset_h)
        cs, _ = climate_window(d, std_utc_offset_h)
        if start >= cs:
            out.append((d, lower_bound_f(m.max6_c, 0.1), f"{m.obs_time:%H%M}Z 6-hour max {m.max6_c:g}C"))
    return out
