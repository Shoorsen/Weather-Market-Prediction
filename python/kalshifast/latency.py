"""Allocation-light latency recording: fixed ring buffer, summarized off the hot path."""
from __future__ import annotations

import statistics

STAGES = ("trigger", "checked", "rendered", "sent", "acked")


class LatencyRecorder:
    def __init__(self, size: int = 100_000):
        self.size = size
        self.buf: list[tuple | None] = [None] * size
        self.i = 0

    def record(self, t_trigger, t_checked, t_rendered, t_sent, t_acked,
               conn_id: int, status: int, exch_ts_ms: int | None = None) -> None:
        self.buf[self.i % self.size] = (t_trigger, t_checked, t_rendered, t_sent,
                                        t_acked, conn_id, status, exch_ts_ms)
        self.i += 1

    def rows(self):
        n = min(self.i, self.size)
        start = self.i - n
        return [self.buf[k % self.size] for k in range(start, self.i)]

    def summary(self) -> dict:
        rows = [r for r in self.rows() if r]
        if not rows:
            return {}

        def pct(xs, p):
            xs = sorted(xs)
            return xs[min(len(xs) - 1, int(p / 100 * len(xs)))]

        out = {}
        spans = {
            "check_us": (0, 1), "render_us": (1, 2), "pre_send_us": (2, 3),
            "network_us": (3, 4), "total_us": (0, 4),
        }
        for name, (a, b) in spans.items():
            xs = [(r[b] - r[a]) / 1000 for r in rows]
            out[name] = {"p50": round(pct(xs, 50), 1), "p99": round(pct(xs, 99), 1),
                         "max": round(max(xs), 1), "mean": round(statistics.fmean(xs), 1)}
        out["n"] = len(rows)
        return out
