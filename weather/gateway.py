"""Talks to `kalshi-fast --gateway`, which keeps a warm TLS connection to Kalshi."""
from __future__ import annotations

import json
import os
import select
import subprocess


class GatewayError(RuntimeError):
    pass


class Gateway:
    def __init__(self, path: str, timeout_s: float = 10.0):
        self.timeout = timeout_s
        self.p = subprocess.Popen([path, "--gateway"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                  text=True, bufsize=1, env=os.environ.copy())
        line = self._read()
        if line != "READY":
            raise GatewayError(f"gateway did not start: {line!r}")

    def _read(self) -> str:
        r, _, _ = select.select([self.p.stdout], [], [], self.timeout)
        if not r:
            raise GatewayError("gateway timed out")
        line = self.p.stdout.readline()
        if not line:
            raise GatewayError("gateway exited")
        return line.rstrip("\n")

    def order(self, tag: str, ticker: str, side: str, price: float, count: int, tif: str) -> dict:
        self.p.stdin.write(f"ORDER {tag} {ticker} {side} {price:.4f} {count}.00 {tif}\n")
        self.p.stdin.flush()
        parts = self._read().split(" ", 4)
        if len(parts) < 5 or parts[0] != "RESULT":
            raise GatewayError(f"unexpected reply {parts!r}")
        status, rtt, rest = int(parts[2]), float(parts[3]), parts[4]
        out = {"status": status, "rtt_ms": rtt, "raw": rest}
        if status > 0:
            try:
                out["body"] = json.loads(rest)
            except ValueError:
                out["body"] = None
        return out

    def close(self):
        try:
            self.p.stdin.close()
            self.p.wait(timeout=5)
        except Exception:
            self.p.kill()
