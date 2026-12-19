"""Key loading, request signing, and pre-signed header cache.

Kalshi signs  timestamp_ms + METHOD + path  (no body, no query string).
Because the body isn't signed, a background task can keep a fresh signature
for "POST <order path>" ready, and the hot path only reads it — zero crypto
at fire time.
"""
from __future__ import annotations

import asyncio
import base64
import time

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.asymmetric.rsa import RSAPrivateKey

_PSS = padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH)


def load_private_key(path: str):
    with open(path, "rb") as f:
        key = serialization.load_pem_private_key(f.read(), password=None)
    # Detect type from the parsed key, not the PEM header.
    if not isinstance(key, (Ed25519PrivateKey, RSAPrivateKey)):
        raise TypeError(f"unsupported key type {type(key).__name__}")
    return key


class Signer:
    def __init__(self, key_id: str, key):
        self.key_id = key_id
        self.key = key
        self.is_ed25519 = isinstance(key, Ed25519PrivateKey)

    def sign(self, ts_ms: str, method: str, path: str) -> str:
        msg = (ts_ms + method + path).encode()
        if self.is_ed25519:
            sig = self.key.sign(msg)                       # ~tens of µs
        else:
            sig = self.key.sign(msg, _PSS, hashes.SHA256())  # ~1 ms, avoid
        return base64.b64encode(sig).decode()

    def headers(self, method: str, path: str) -> list[tuple[str, str]]:
        ts = str(time.time_ns() // 1_000_000)
        return [
            ("KALSHI-ACCESS-KEY", self.key_id),
            ("KALSHI-ACCESS-TIMESTAMP", ts),
            ("KALSHI-ACCESS-SIGNATURE", self.sign(ts, method, path)),
            ("Content-Type", "application/json"),
        ]


class PresignCache:
    """Keeps fresh signed headers for a fixed set of (method, path) pairs."""

    def __init__(self, signer: Signer, routes: list[tuple[str, str]],
                 refresh_ms: int = 100, max_age_ms: int = 1000):
        self.signer = signer
        self.routes = routes
        self.refresh_s = refresh_ms / 1000
        self.max_age_ns = max_age_ms * 1_000_000
        self._cache: dict[tuple[str, str], tuple[int, list]] = {}
        self._task: asyncio.Task | None = None
        self.inline_fallbacks = 0
        self.refresh_all()

    def refresh_all(self) -> None:
        now = time.time_ns()
        for r in self.routes:
            self._cache[r] = (now, self.signer.headers(*r))

    async def _loop(self) -> None:
        while True:
            await asyncio.sleep(self.refresh_s)
            self.refresh_all()

    def start(self) -> None:
        if self._task is None:
            self._task = asyncio.get_running_loop().create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    def get(self, method: str, path: str) -> list[tuple[str, str]]:
        """Hot path: dict lookup + one clock read. Signs inline only if stale."""
        entry = self._cache.get((method, path))
        if entry is not None and time.time_ns() - entry[0] < self.max_age_ns:
            return entry[1]
        self.inline_fallbacks += 1
        h = self.signer.headers(method, path)
        self._cache[(method, path)] = (time.time_ns(), h)
        return h
