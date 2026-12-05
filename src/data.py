"""Ingest the instructor file and validate the shared OHLCV contract."""
import argparse
import csv
import hashlib
import json
import math
from datetime import date
from pathlib import Path

FIELDS = ("date", "open", "high", "low", "close", "volume")


def validate(bars):
    if not isinstance(bars, list) or not bars:
        raise ValueError("empty or invalid bars array")
    previous = ""
    for bar in bars:
        if not isinstance(bar, dict) or not set(FIELDS).issubset(bar):
            raise ValueError("missing bar fields")
        day = bar["date"]
        if not isinstance(day, str) or date.fromisoformat(day).isoformat() != day or day <= previous:
            raise ValueError("invalid, duplicated or unordered date")
        previous = day
        prices = [bar[key] for key in FIELDS[1:5]]
        if not all(type(p) in (int, float) and math.isfinite(p) for p in prices):
            raise ValueError("invalid OHLC")
        o, h, l, c = prices
        if not (0 < l <= o <= h and l <= c <= h):
            raise ValueError("inconsistent OHLC")
        v = bar["volume"]
        if type(v) is not int or v < 0:
            raise ValueError("invalid volume")


def snapshot_hash(bars):
    ordered = sorted(bars, key=lambda b: str(b.get("date", "")) if isinstance(b, dict) else "")
    encoded = json.dumps(ordered, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(encoded.encode()).hexdigest()


def read_csv(path, ticker=None):
    bars = []
    with Path(path).open(newline="", encoding="utf-8-sig") as source:
        for row in csv.DictReader(source):
            if ticker and row["Name"] != ticker:
                continue
            bars.append({"date": row["date"], **{k: float(row[k]) for k in FIELDS[1:5]},
                         "volume": int(row["volume"])})
    validate(bars)
    return bars


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("source", type=Path)
    parser.add_argument("destination", type=Path)
    parser.add_argument("--limit", type=int)
    args = parser.parse_args()
    rows = read_csv(args.source, "NVDA")[:args.limit]
    with args.destination.open("w", newline="") as dest:
        writer = csv.DictWriter(dest, FIELDS, lineterminator="\n")
        writer.writeheader()
        writer.writerows(rows)
    print(len(rows), rows[0]["date"], rows[-1]["date"], snapshot_hash(rows))
