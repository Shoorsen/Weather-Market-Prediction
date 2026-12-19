#!/usr/bin/env python3
"""Live demo of fast order placement on Kalshi's demo exchange, pausing between steps.

    export KALSHI_KEY_ID=<demo key id>
    export KALSHI_KEY_PATH=$HOME/kalshi-demo.pem
    python3 demo.py                 # press Enter to move to each step
    python3 demo.py --no-pause      # run straight through (good for a rehearsal)

Steps:
  1. Check the setup and build the C++ client if needed
  2. Find an open market where 1-cent test bids will rest (any temperature market
     works; it's only a test market, the demo doesn't use weather data)
  3. Benchmark the C++ client (warm connection)       -> results/cpp.csv
  4. Benchmark the naive Python script (reconnects)   -> results/py.csv
  5. Print the comparison
  6. Show how to measure the website in Chrome DevTools
  7. Write results/data.json for the showcase page
  (--with-weather adds the weather engine's tests and a dry run, for later)

Every benchmark order is a 1-contract post-only bid at $0.01, cancelled right away.
Refuses to run against production.
"""
import argparse
import csv
import os
import platform
import shutil
import statistics
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
CPP, TOOLS, WEATHER, OUT = ROOT / "cpp", ROOT / "cpp" / "tools", ROOT / "weather", ROOT / "results"
BIN = CPP / "kalshi-fast"


def say(title):
    print(f"\n\033[1m=== {title} ===\033[0m", flush=True)


def pause(args, what="continue"):
    if not args.no_pause:
        input(f"\n[Enter] to {what} ")


def fail(msg):
    print(f"\n\033[31mStopped:\033[0m {msg}")
    sys.exit(1)


def run(cmd, **kw):
    print("$ " + " ".join(str(c) for c in cmd), flush=True)
    return subprocess.run([str(c) for c in cmd], **kw)


def check_setup():
    if os.environ.get("KALSHI_ENV") == "prod":
        fail("KALSHI_ENV=prod is set. This demo only runs on the demo exchange: run `unset KALSHI_ENV`.")
    kid, kpath = os.environ.get("KALSHI_KEY_ID"), os.environ.get("KALSHI_KEY_PATH")
    if not kid or not kpath:
        fail("set KALSHI_KEY_ID and KALSHI_KEY_PATH first (see the report's setup section).")
    p = Path(os.path.expanduser(kpath))
    if not p.is_file():
        fail(f"no key file at {p}")
    if not p.read_text(errors="ignore").startswith("-----BEGIN PRIVATE KEY-----"):
        fail(f"{p} doesn't look like an Ed25519 key. Create a new demo key with Ed25519 selected.")
    for mod in ("requests", "cryptography"):
        try:
            __import__(mod)
        except Exception as e:
            fail(f"can't import {mod} in this Python ({sys.executable}):\n  {e.__class__.__name__}: {e}\n"
                 f"Install it for this exact Python with:\n  {sys.executable} -m pip install requests cryptography")
    print(f"key id {kid[:8]}…, key file {p}")


def build():
    src = CPP / "kalshi_fast.cpp"
    if BIN.exists() and BIN.stat().st_mtime >= src.stat().st_mtime:
        print(f"{BIN.name} is up to date")
        return
    cmd = ["g++", "-O3", "-std=c++17", src, "-o", BIN]
    if platform.system() == "Darwin":
        brew = shutil.which("brew")
        if not brew:
            fail("on macOS the build needs Homebrew OpenSSL: install Homebrew, then `brew install openssl@3`")
        pre = subprocess.run([brew, "--prefix", "openssl@3"], capture_output=True, text=True).stdout.strip()
        cmd += [f"-I{pre}/include", f"-L{pre}/lib"]
    else:
        cmd[1:1] = ["-march=native", "-flto"]
    cmd += ["-lssl", "-lcrypto"]
    if run(cmd).returncode != 0:
        fail("build failed (see the compiler error above)")


def find_ticker(args):
    if args.ticker:
        return args.ticker
    r = run([sys.executable, TOOLS / "find_ticker.py"], stdout=subprocess.PIPE, text=True)
    if r.returncode != 0 or not r.stdout.strip():
        fail("couldn't find a market automatically; rerun with --ticker <TICKER>")
    return r.stdout.strip()


def creates(path):
    with open(path, newline="") as f:
        return [float(x["total_us"]) / 1000 for x in csv.DictReader(f)
                if x["warmup"] == "0" and x["op"] == "create" and x["http_status"] == "201"]


def bench(cmd, out, label):
    with open(out, "w") as f:
        r = run(cmd, stdout=f)
    n = len(creates(out)) if out.exists() else 0
    if r.returncode != 0 and n == 0:
        fail(f"{label} benchmark failed before any order went through (see the message above)")
    print(f"{label}: {n} orders timed -> {out.relative_to(ROOT)}")


def compare():
    rows = []
    for name, f in (("Naive Python (new connection each order)", OUT / "py.csv"),
                    ("C++ client (warm connection)", OUT / "cpp.csv")):
        v = sorted(creates(f))
        rows.append((name, statistics.median(v), v[int(0.9 * (len(v) - 1))], len(v)))
    print(f"\n{'':44}{'median':>10}{'p90':>10}{'orders':>8}")
    for name, med, p90, n in rows:
        print(f"{name:44}{med:8.2f}ms{p90:8.2f}ms{n:8}")
    print(f"\nThe C++ client is {rows[0][1] / rows[1][1]:.1f}x faster per order at the median, from this machine.")


def main():
    a = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    a.add_argument("--no-pause", action="store_true", help="don't wait for Enter between steps")
    a.add_argument("--ticker", help="use this market instead of finding one")
    a.add_argument("--n", type=int, default=40, help="orders per benchmark (default 40)")
    a.add_argument("--with-weather", action="store_true", help="also run the weather engine's tests and a dry run")
    a.add_argument("--weather-seconds", type=int, default=60, help="length of the weather dry run")
    a.add_argument("--location", default="my laptop", help="where you're running, printed on the showcase page")
    args = a.parse_args()
    OUT.mkdir(exist_ok=True)

    say("1. Setup")
    check_setup()
    build()

    say("2. Pick a test market")
    ticker = find_ticker(args)
    print(f"Using {ticker}")
    pause(args, "start the C++ benchmark")

    say("3. C++ client: one connection, reused for every order")
    bench([BIN, "--bench", ticker, args.n], OUT / "cpp.csv", "C++")
    pause(args, "run the naive Python version")

    say("4. Naive Python: a new connection for every order")
    bench([sys.executable, TOOLS / "py_baseline.py", ticker, args.n], OUT / "py.csv", "Python")

    say("5. Comparison")
    compare()
    pause(args, "see how to measure the website")

    say("6. The website, for comparison (in Chrome)")
    print("Open demo.kalshi.co, press F12, open the Network tab and tick 'Preserve log'.\n"
          f"Place a 1-cent limit buy on {ticker}, click the request that appears and open Timing.\n"
          "Initial connection and SSL show 0: the browser reuses its connection too.\n"
          "The difference is everything around the request: noticing, deciding and clicking\n"
          "(about 200-300 ms for a person), the page's own work, and the distance to Kalshi.\n"
          "Cancel that order on the website afterwards.")
    if args.with_weather:
        weather(args)
    pause(args, "build the showcase data")

    say("7. Showcase page data")
    run([sys.executable, TOOLS / "build_data.py", "--cpp", OUT / "cpp.csv", "--py", OUT / "py.csv",
         "--env", "demo", "--location", args.location, "-o", OUT / "data.json"])
    shutil.copy(OUT / "data.json", ROOT / "showcase" / "data.json")
    print("Open the showcase page and load results/data.json from its footer, or serve the folder:\n"
          "  python3 -m http.server -d showcase 8000   then open http://localhost:8000")
    print(f"\nDone. Everything from this run is in {OUT.relative_to(ROOT)}/")


def weather(args):
    pause(args, "run the weather engine")
    say("Extra: weather engine tests, then a dry run (sends no orders)")
    if run([sys.executable, "-m", "unittest", "-q", "test_weather.py"], cwd=WEATHER).returncode != 0:
        fail("weather tests failed")
    print(f"\nDry run for {args.weather_seconds} s. To show the kill switch, run `touch results/STOP` "
          "in another terminal: trades it would make show as 'halted'.")
    run([sys.executable, WEATHER / "trader.py", "--max-runtime", args.weather_seconds], cwd=OUT)
    (OUT / "STOP").unlink(missing_ok=True)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nStopped.")
