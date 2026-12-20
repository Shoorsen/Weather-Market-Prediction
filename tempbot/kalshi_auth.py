"""Shared helpers for the Python tools: environment, key loading and request signing."""
import base64
import os
import time

from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ed25519, padding, rsa

PROD = "https://external-api.kalshi.com"
DEMO = "https://external-api.demo.kalshi.co"
API = "/trade-api/v2"


def base_url():
    """KALSHI_TEST_BASE (for a local mock) > KALSHI_ENV=prod > demo."""
    if os.environ.get("KALSHI_TEST_BASE"):
        return os.environ["KALSHI_TEST_BASE"].rstrip("/")
    return PROD if os.environ.get("KALSHI_ENV") == "prod" else DEMO


def env_name():
    return "prod" if os.environ.get("KALSHI_ENV") == "prod" else "demo"


class Signer:
    def __init__(self, key_id, key_path):
        self.key_id = key_id
        with open(key_path, "rb") as f:
            self.key = serialization.load_pem_private_key(f.read(), password=None)
        if isinstance(self.key, ed25519.Ed25519PrivateKey):
            self.kind = "Ed25519"
        elif isinstance(self.key, rsa.RSAPrivateKey):
            self.kind = "RSA-PSS"
        else:
            raise SystemExit("key must be Ed25519 or RSA")

    def headers(self, method, path):
        """Headers for one request. `path` is the full URL path; any query is not signed."""
        ts = str(int(time.time() * 1000))
        msg = (ts + method + path.split("?", 1)[0]).encode()
        if self.kind == "Ed25519":
            sig = self.key.sign(msg)
        else:
            sig = self.key.sign(
                msg,
                padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=hashes.SHA256().digest_size),
                hashes.SHA256(),
            )
        return {
            "KALSHI-ACCESS-KEY": self.key_id,
            "KALSHI-ACCESS-TIMESTAMP": ts,
            "KALSHI-ACCESS-SIGNATURE": base64.b64encode(sig).decode(),
        }


def signer_from_env(required=True):
    kid, kpath = os.environ.get("KALSHI_KEY_ID"), os.environ.get("KALSHI_KEY_PATH")
    if not (kid and kpath):
        if required:
            raise SystemExit("set KALSHI_KEY_ID and KALSHI_KEY_PATH")
        return None
    return Signer(kid, kpath)
