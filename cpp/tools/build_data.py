"""Packs benchmark CSVs and a recorded order book into data.json for the showcase page.

    python3 build_data.py --cpp cpp.csv --py py.csv --book book.jsonl --ticker KXSOMETHING \
        --env demo --location "AWS us-east-2" -o data.json

Only --cpp is required. Warmup rows and non-success responses are dropped; the page
shows medians, so a few slow outliers do not distort the bars.
"""
import argparse
import csv
import datetime
import json
import statistics


def load(path):
    with open(path, newline="") as f:
        rows = [r for r in csv.DictReader(f) if r["warmup"] == "0" and r["op"] == "create" and r["http_status"] == "201"]
    if not rows:
        raise SystemExit(f"{path}: no successful non-warmup create rows")
    return rows


def summarize(name, detail, rows):
    med = lambda k: statistics.median(float(r[k]) for r in rows) / 1000  # µs -> ms
    sign, stack, total = med("sign_us"), med("build_us") + med("write_us"), med("total_us")
    return {"name": name, "detail": detail, "n": len(rows), "sign": round(sign, 3), "stack": round(stack, 3),
            "wire": round(max(0.0, total - sign - stack), 3), "total": round(total, 3)}


def p4(dollars):
    """Dollar string -> integer ten-thousandths of a dollar, so prices compare exactly."""
    return round(float(dollars) * 10000)


def load_book(path):
    frames, t0 = [], None
    with open(path) as f:
        for line in f:
            s = json.loads(line)
            t0 = s["t"] if t0 is None else t0
            bids = sorted(([p4(p), float(q)] for p, q in s["yes"]), key=lambda x: -x[0])[:6]
            asks = sorted(([10000 - p4(p), float(q)] for p, q in s["no"]), key=lambda x: x[0])[:6]
            if len(bids) >= 1 and len(asks) >= 1:
                frames.append({"t": s["t"] - t0, "bids": bids, "asks": asks})
    if len(frames) < 20:
        raise SystemExit(f"{path}: only {len(frames)} usable snapshots (need 20+, with both sides of the book)")
    return frames


def main():
    a = argparse.ArgumentParser()
    a.add_argument("--cpp", required=True)
    a.add_argument("--rust")
    a.add_argument("--py")
    a.add_argument("--fix", help="CSV from kalshi-fix --bench")
    a.add_argument("--py-detail", default="requests, new connection per order")
    a.add_argument("--book")
    a.add_argument("--ticker", default="")
    a.add_argument("--env", choices=["demo", "prod"], default="demo")
    a.add_argument("--location", required=True, help='where the benchmark ran, e.g. "AWS us-east-2"')
    a.add_argument("-o", "--out", default="data.json")
    o = a.parse_args()

    cpp = load(o.cpp)
    bench = []
    if o.py:
        bench.append(summarize("Python baseline", o.py_detail, load(o.py)))
    if o.rust:
        bench.append(summarize("Rust", "reqwest + rustls, Ed25519, warm pool", load(o.rust)))
    bench.append(summarize("C++", "raw HTTP/1.1 on OpenSSL, Ed25519, one warm socket", cpp))
    if o.fix:
        bench.append(summarize("C++ over FIX", "FIX 5.0 SP2 on KalshiNR, signed once at logon", load(o.fix)))

    data = {
        "meta": {"env": o.env, "location": o.location, "date": datetime.date.today().isoformat()},
        "latency": [round(float(r["total_us"]) / 1000, 3) for r in cpp],
        "bench": bench,
    }
    if o.book:
        data["book"] = {"ticker": o.ticker, "frames": load_book(o.book)}
    with open(o.out, "w") as f:
        json.dump(data, f, separators=(",", ":"))
    print(f"wrote {o.out}: {len(data['latency'])} latency samples, {len(bench)} benchmark rows"
          + (f", {len(data['book']['frames'])} book frames" if o.book else ""))


if __name__ == "__main__":
    main()
