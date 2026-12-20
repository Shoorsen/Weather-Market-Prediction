"""Probability model for today's official high (or low) at a climate station.

The final high is the larger of two things:

  1. What has already happened: the highest reading so far, plus a small allowance
     because the official value is the highest 1-minute reading and hourly reports
     only sample it (gap_sd_f). A 6-hour or 24-hour max group, when inside the day, is
     the exact extreme for its span, so readings it covers get no allowance.
  2. What is still to come: the NWS hourly forecast for the rest of the day, corrected
     by how far the forecast is currently missing (latest observation minus the
     forecast for that hour, fading out over bias_tau_h hours), with a forecast error
     that grows with the hours until the forecast peak.

A simulation draws both parts many times, rounds each draw to a whole degree F as the
climate report does, and turns the counts into a probability for every integer. Lows are
the same with signs flipped. Every parameter is a starting assumption to calibrate
against history (see README).
"""
from __future__ import annotations

import math
import random
from dataclasses import dataclass
from datetime import datetime, timedelta

from wx import Metar, c_to_f

DEFAULTS = {
    "gap_sd_f": 0.7,          # official extreme beyond the hourly readings, half-normal scale
    "sigma0_f": 1.2,          # forecast error at zero lead
    "sigma_per_hour_f": 0.15, # extra error per hour until the forecast peak
    "sigma_max_f": 4.0,
    "hourly_noise_f": 0.5,    # independent noise per forecast hour (forecasts are whole degrees)
    "peak_bump_f": 0.5,       # true peak between forecast hours, half-normal scale
    "bias_tau_h": 6.0,        # how fast the current forecast miss fades
    "samples": 6000,
}


@dataclass
class Estimate:
    probs: dict[int, float]   # official value (F) -> probability
    mean: float
    sd: float
    so_far: float | None      # extreme so far, F (from tenths)
    bias: float               # forecast correction applied now, F
    sigma: float              # forecast error used, F
    hours_left: float
    n_obs: int

    def prob_range(self, lo: int | None, hi: int | None) -> float:
        return sum(p for v, p in self.probs.items() if (lo is None or v >= lo) and (hi is None or v <= hi))


def estimate(kind: str, reports: list[Metar], forecast: list[tuple[datetime, float]],
             start: datetime, end: datetime, now: datetime, prm: dict | None = None,
             seed: int | None = None) -> Estimate:
    p = {**DEFAULTS, **(prm or {})}
    sgn = 1.0 if kind == "high" else -1.0
    rng = random.Random(seed)

    # 1. observations inside the day, in "high space" (negated for lows)
    # A "$" at the end of a report only means the station is due for maintenance; its
    # readings are still the ones the climate report uses, so they are kept.
    obs = []          # (time, value) point readings
    ext = []          # extremes from max/min groups: exact, no gap needed
    covered = []      # time spans those groups cover
    for m in reports:
        if not (start <= m.t < end + timedelta(minutes=5)):
            continue
        if m.temp_c is not None:
            # Some stations (e.g. KMCO) send no remarks, so only whole-degree C readings;
            # those are kept, with +-0.5 C (0.9 F) of rounding uncertainty in the simulation.
            obs.append((m.t, sgn * c_to_f(m.temp_c), 0.0 if m.tenths else 0.9))
        g6 = m.max6_c if kind == "high" else m.min6_c
        if g6 is not None and m.t - timedelta(hours=6, minutes=10) >= start:
            ext.append(sgn * c_to_f(g6))
            covered.append((m.t - timedelta(hours=6, minutes=10), m.t))
        g24 = m.max24_c if kind == "high" else m.min24_c
        if g24 is not None and m.t - timedelta(hours=24, minutes=10) >= start - timedelta(minutes=20):
            ext.append(sgn * c_to_f(g24))
            covered.append((m.t - timedelta(hours=24, minutes=10), m.t))
    # The true extreme can fall between hourly readings, so readings get a small allowance
    # (gap_sd_f) -- except where a max/min group already covers that time, since the group
    # IS the extreme for its span.
    loose = [(v, j) for t, v, j in obs if j or not any(a <= t <= b for a, b in covered)]
    exact = max([v for t, v, j in obs if not j and any(a <= t <= b for a, b in covered)] + ext, default=None)
    loose_max = max((v for v, _ in loose), default=None)
    loose_top = [(v, j) for v, j in loose if v >= loose_max - 1.8] if loose else []   # only these can matter
    so_far = max([x for x in (exact, loose_max) if x is not None], default=None)

    # 2. forecast for the rest of the day, with the current miss as a fading correction
    fut = [(t, sgn * v) for t, v in forecast if t + timedelta(hours=1) > now and t < end]
    bias, t_obs = 0.0, None
    if obs and forecast and now - obs[-1][0] < timedelta(minutes=100):
        t_obs, v_obs, _ = obs[-1]
        near = min(forecast, key=lambda tv: abs((tv[0] - t_obs).total_seconds()))
        if abs((near[0] - t_obs).total_seconds()) <= 5400:
            bias = v_obs - sgn * near[1]
    # Right after an observation the corrected forecast IS the observation, so its error
    # starts near zero and grows with the hours since the last report (full sigma0_f after
    # ~3 hours, plus sigma_per_hour_f per hour). With no observation yet, it starts at sigma0_f.
    adj = []          # (time, corrected value, error sd, noise scale)
    for t, v in fut:
        if t_obs is not None and t <= t_obs:
            continue                      # already observed
        h = max(0.0, (t - (t_obs or now)).total_seconds() / 3600)
        if t_obs is not None:
            sd = p["sigma0_f"] * min(1.0, h / 3) + p["sigma_per_hour_f"] * h
            ns = min(1.0, h / 2)
        else:
            sd, ns = p["sigma0_f"] + p["sigma_per_hour_f"] * h, 1.0
        adj.append((t, v + bias * math.exp(-h / p["bias_tau_h"]), min(p["sigma_max_f"], sd), ns))
    if adj:
        i_peak = max(range(len(adj)), key=lambda i: adj[i][1])
        sigma = adj[i_peak][2]
        # a peak between forecast hours only exists if the forecast actually peaks later on
        bump = p["peak_bump_f"] if 0 < i_peak < len(adj) - 1 else 0.0
    else:
        sigma, bump = 0.0, 0.0
    hours_left = max(0.0, (end - now).total_seconds() / 3600)

    # 3. simulate
    counts: dict[int, int] = {}
    vals = []
    n = int(p["samples"])
    for _ in range(n):
        x = None
        if so_far is not None:
            x = exact if exact is not None else -1e9
            if loose_top:
                top = max(v + (rng.uniform(-j, j) if j else 0.0) for v, j in loose_top)
                x = max(x, top + abs(rng.gauss(0, p["gap_sd_f"])))
        if adj:
            z = rng.gauss(0, 1)           # one forecast error for the whole day, scaled by lead
            r = max(v + z * sd + ns * rng.gauss(0, p["hourly_noise_f"]) for _, v, sd, ns in adj)
            if bump:
                r += abs(rng.gauss(0, bump))
            x = r if x is None else max(x, r)
        if x is None:
            continue
        real = sgn * x
        k = math.floor(real + 0.5)
        counts[k] = counts.get(k, 0) + 1
        vals.append(real)
    if not vals:
        return Estimate({}, float("nan"), float("nan"), None, 0.0, sigma, hours_left, 0)
    tot = len(vals)
    mean = sum(vals) / tot
    sd = math.sqrt(sum((v - mean) ** 2 for v in vals) / tot)
    return Estimate({k: c / tot for k, c in sorted(counts.items())}, mean, sd,
                    None if so_far is None else sgn * so_far, sgn * bias, sigma, hours_left, len(obs))
