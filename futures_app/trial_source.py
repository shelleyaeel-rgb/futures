"""Replay the IF main series with TqBacktest. Never connect a trading account."""
from __future__ import annotations

import contextlib
import datetime as dt
import gzip
import json
import math
import os
from pathlib import Path
import sys
import time

from .common import CHINA, ROOT, now_china
from .feed import CONTRACT

START = dt.date(2024, 1, 1)
END = dt.date(2026, 10, 30)  # Freeze the study before the trades used to propose these rules.
SYMBOL = "KQ.m@CFFEX.IF"
ARCHIVE = "if-trial-replay.json.gz"
MINUTES = (*range(570, 690), *range(780, 900))


def backtest_input(report):
    from futures_probe.secrets import get_secret
    from tqsdk import TqApi, TqAuth, TqBacktest, TqSim, BacktestFinished

    if END >= now_china().date():
        raise ValueError("only complete historical days allowed")
    auth = TqAuth(get_secret("TQ_USERNAME"), get_secret("TQ_PASSWORD"))
    api = TqApi(TqSim(), auth=auth, backtest=TqBacktest(start_dt=START, end_dt=END),
                disable_print=True, debug=False)
    days = {}
    try:
        quote = api.get_quote(SYMBOL)
        frame = api.get_kline_serial(SYMBOL, 60, data_length=4)
        # Read only the closed bar. Keep the end-of-day bar, including at the
        # end of the requested interval, without inferring a contract from today.
        last_stamp = 0
        while True:
            if not api.wait_update(deadline=time.time() + 60):
                raise TimeoutError("market playback stalled")
            stamp = quote.datetime
            if not stamp or stamp[17:19] != "59":
                continue
            row = frame.iloc[-1]
            seconds = int(row["datetime"]) // 1_000_000_000
            if seconds <= last_stamp:
                continue
            opened = dt.datetime.fromtimestamp(seconds, CHINA)
            day, symbol = opened.date().isoformat(), quote.underlying_symbol
            if opened.strftime("%Y-%m-%d %H:%M") != stamp[:16] or not CONTRACT.fullmatch(symbol):
                raise ValueError("mismatched main contract or clock")
            if not START <= opened.date() <= END:
                continue
            last_stamp = seconds
            item = days.setdefault(day, {"symbol": symbol, "bars": []})
            if item["symbol"] != symbol:
                raise ValueError("intraday contract change")
            values = [float(row[field]) for field in ("open", "high", "low", "close", "volume")]
            if not all(math.isfinite(v) for v in values):
                raise ValueError("non-finite bar")
            item["bars"].append([seconds, *values])
            if len(days) % 40 == 0 and len(item["bars"]) == 240:
                report(day, len(days))
    except BacktestFinished:
        return days
    finally:
        api.close()


def main(directory: Path = ROOT / "data") -> int:
    out = sys.stdout
    def report(*values):
        print(*values, file=out, flush=True)

    try:
        with open(os.devnull, "w") as sink, contextlib.redirect_stdout(sink), contextlib.redirect_stderr(sink):
            days = backtest_input(report)
        if not days or min(days) > (START + dt.timedelta(days=14)).isoformat() or max(days) != END.isoformat():
            raise ValueError("incomplete replay")
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / ARCHIVE
        temp = path.with_suffix(".tmp")
        with gzip.open(temp, "wt", encoding="utf8") as f:
            json.dump(dict(source=SYMBOL, days=days), f, separators=(",", ":"), allow_nan=False)
        temp.replace(path)
        report("TqBacktest", len(days), "days", sum(len(d["bars"]) for d in days.values()), "bars")
        return 0
    except Exception as exc:
        report("IF 历史回放未完成，保留原文件。", type(exc).__name__)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
