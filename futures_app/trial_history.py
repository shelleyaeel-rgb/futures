"""Chronological comparison for a fixed, pre-registered set of IF rules."""
from __future__ import annotations

from collections import defaultdict
import datetime as dt
import gzip
import hashlib
import json
from pathlib import Path

from .common import CHINA, ROOT, iso_now, now_china, write_json
from .feed import CONTRACT
from .strategy import base_strategy_v2, closed_bars
from .trial_engine import new_book, prepare_history, run_history
from .trial_metrics import summarize
from .trial_source import ARCHIVE, END, MINUTES, START, SYMBOL
from .trial_specs import SPECS, VERSION, neighbor_name

REPORT = "if-trial-report.json"
PHASES = ("train", "validation", "test")
# Ordered session dates in the frozen 683-day TqBacktest study, 2024-01-02
# through 2026-10-30. Reject partial replays even if the last date is present.
CALENDAR_DIGEST = "bdc7bc126adf8ef68eab0558af528ff17f9d8ab0e9982992e8c8733770577245"


def fingerprint(config):
    # Description changes should not throw away a forward sample.
    inputs = [VERSION, SYMBOL, CALENDAR_DIGEST, base_strategy_v2(),
              [(s["kind"], s["value"], s["neighbors"]) for s in SPECS],
              config["simulation_policy"], config["account"], config.get("risk_policy", {}).get("contract_expiry")]
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


def _input(directory):
    archive = directory / ARCHIVE
    if archive.exists():
        with gzip.open(archive, "rt", encoding="utf8") as f:
            raw = json.load(f)
        digest = hashlib.sha256(",".join(sorted(raw["days"])).encode()).hexdigest()
        if raw["source"] != SYMBOL or digest != CALENDAR_DIGEST or max(raw["days"]) != END.isoformat():
            raise ValueError("wrong historical interval")
        return raw["days"], True
    # A fresh installation can preview recent days without using TqBacktest.
    # Never use that rolling sample as holdout evidence for adoption.
    market = json.loads((directory / "market-cache.json").read_text(encoding="utf8"))
    days = {}
    for row in closed_bars(market["bars_1m"], 60, now_china().timestamp()):
        day = dt.datetime.fromtimestamp(row["datetime"], CHINA).date().isoformat()
        item = days.setdefault(day, {"symbol": market["symbol"], "bars": []})
        item["bars"].append([row[k] for k in ("datetime", "open", "high", "low", "close", "volume")])
    return days, False


def _series(raw, fixed):
    segments, dates = [], []
    latest = now_china().timestamp()
    for day, item in sorted(raw.items()):
        symbol, date = item["symbol"], dt.date.fromisoformat(day)
        if not CONTRACT.fullmatch(symbol) or date.weekday() >= 5 or (fixed and not START <= date <= END):
            raise ValueError("invalid IF session")
        start = dt.datetime.combine(date, dt.time(), CHINA).timestamp()
        bars = [{"datetime": ts, "open": o, "high": h, "low": low, "close": c, "volume": v}
                for ts, o, h, low, c, v in item["bars"]]
        cleaned = closed_bars(bars, 60, latest)
        if len(bars) != 240 or [r["datetime"] for r in cleaned] != [start + m * 60 for m in MINUTES]:
            if fixed:
                raise ValueError("incomplete minute series: " + day)
            continue
        if not segments or symbol != segments[-1][0]:
            segments.append((symbol, []))
        segments[-1][1].extend(cleaned)
        dates.append(day)
    if len(dates) < 5:
        raise ValueError("not enough full sessions")
    return segments, dates


def _periods(days, fixed):
    segments, dates = _series(days, fixed)
    count = len(dates)
    cuts = [0, count * 3 // 5, count * 4 // 5, count]
    split = {key: {"start": dates[a], "end": dates[b - 1], "days": b - a}
             for key, a, b in zip(PHASES, cuts, cuts[1:])}
    codes = [s for s, _ in segments]
    source = {"symbol": "IF 主力月合约" if fixed else codes[0], "fixed": fixed,
              "start": dates[0], "end": dates[-1], "days": count, "bars": count * 240,
              "segments": len(segments), "contracts": codes, "split": split}
    # Whole history is a separate continuous run. Each independent sample
    # begins flat; prior closed bars can warm its indicators, never its PnL.
    ranges = dict(zip(PHASES, zip(cuts, cuts[1:])), history=(0, count))
    return segments, source, ranges


def _replay(days, fixed, config):
    segments, source, ranges = _periods(days, fixed)
    books = {s["id"]: {key: new_book() for key in ranges} for s in SPECS}
    adjacent = defaultdict(list)
    for spec in SPECS:
        for value in spec["neighbors"]:
            adjacent[spec["id"]].append(({**spec, "value": value}, new_book()))
    offset = 0
    for symbol, bars in segments:
        prepared = prepare_history(bars)
        for key, (a, b) in ranges.items():
            start = max(0, 240 * a - offset)
            end = min(len(bars), 240 * b - offset)
            if start >= end:
                continue
            sample = prepared[start:end]
            for spec in SPECS:
                book = books[spec["id"]][key]
                before = len(book["trades"])
                run_history(sample, spec, config, book=book)
                for trade in book["trades"][before:]:
                    trade["symbol"] = symbol
                if key == "validation":
                    for variant, other in adjacent[spec["id"]]:
                        run_history(sample, variant, config, book=other)
        offset += len(bars)
    results = {}
    for key, phases in books.items():
        results[key] = {
            "stages": {name: summarize(book) for name, book in phases.items()},
            "neighbors": [dict(summarize(other), name=neighbor_name(spec["kind"], spec["value"]))
                          for spec, other in adjacent[key]],
        }
    trades = {key: {phase: b["trades"] for phase, b in phases.items()} for key, phases in books.items()}
    return {"signature": fingerprint(config), "source": source, "results": results, "as_of": iso_now()}, trades


def _save(directory, report_name, fills_name, report, trades):
    path = directory / fills_name
    tmp = path.with_suffix(".tmp")
    with gzip.open(tmp, "wt", encoding="utf8") as f:
        json.dump({"as_of": report["as_of"], "trades": trades}, f, allow_nan=False, separators=(",", ":"))
    tmp.replace(path)
    write_json(directory / report_name, report)
    return report


def replay(directory: Path, config: dict):
    days, fixed = _input(directory)
    report, trades = _replay(days, fixed, config)
    return _save(directory, REPORT, "if-trial-fills.json.gz", report, trades)


if __name__ == "__main__":
    result = replay(ROOT / "data", json.loads((ROOT / "config.json").read_text(encoding="utf8")))
    print(json.dumps(result["source"], ensure_ascii=False))
    for key, values in result["results"].items():
        print(key, {name: (row["trades"], row["net"]) for name, row in values["stages"].items()})
