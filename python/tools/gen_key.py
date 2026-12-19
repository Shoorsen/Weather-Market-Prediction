"""Generate an Ed25519 key pair for Kalshi without openssl (works on Windows).

    python tools/gen_key.py              # writes demo-key.pem + demo-key.pub
    python tools/gen_key.py --name prod-key

Paste the printed PUBLIC key into Kalshi's API key page. Keep the .pem private.
"""
import argparse
from pathlib import Path

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ap = argparse.ArgumentParser()
ap.add_argument("--name", default="demo-key")
a = ap.parse_args()

priv_path, pub_path = Path(f"{a.name}.pem"), Path(f"{a.name}.pub")
if priv_path.exists():
    raise SystemExit(f"{priv_path} already exists; not overwriting.")

key = Ed25519PrivateKey.generate()
priv_path.write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                        serialization.PrivateFormat.PKCS8,
                                        serialization.NoEncryption()))
pub = key.public_key().public_bytes(serialization.Encoding.PEM,
                                    serialization.PublicFormat.SubjectPublicKeyInfo)
pub_path.write_bytes(pub)

print(f"private key -> {priv_path.resolve()}   (keep secret, don't commit)")
print(f"public key  -> {pub_path.resolve()}\n")
print("Paste this into Kalshi's 'Create API key' public-key field:\n")
print(pub.decode())
