import socket
import sys
from pathlib import Path

import pytest
import pytest_asyncio
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from kalshifast import Config, FastOrderEngine, Signer  # noqa: E402
from mock.mock_exchange import MockExchange, serve  # noqa: E402


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


@pytest.fixture
def key():
    return Ed25519PrivateKey.generate()


@pytest.fixture
def signer(key):
    return Signer("test-key", key)


def default_book():
    return {"KXTEST-A": {"yes": {"0.0500": "40.00", "0.0300": "100.00"},
                         "no": {"0.4000": "50.00"}},
            "KXTEST-B": {"yes": {"0.0400": "30.00"}, "no": {}}}


@pytest_asyncio.fixture
async def exchange(key):
    m = MockExchange(key.public_key(), book=default_book())
    port = free_port()
    runner = await serve(m, port)
    m.base = f"http://127.0.0.1:{port}"
    yield m
    await runner.cleanup()


@pytest_asyncio.fixture
async def engine(exchange, signer):
    cfg = Config(rest_base=exchange.base, ws_base=exchange.base.replace("http", "ws"),
                 n_connections=2, max_total_cost_usd=1000, max_contracts_per_market=1000)
    e = FastOrderEngine(cfg, signer)
    await e.start()
    yield e
    await e.close()
