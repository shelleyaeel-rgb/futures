"""Parallel IF paper trials. Only the service can change the active rule."""
from __future__ import annotations

import json
from pathlib import Path
import queue
import threading
import uuid

from .common import now_china, parse_time, write_json
from .feed import CONTRACT
from .strategy import finite_number, timestamp
from .trial_engine import force_close, live_step, new_book
from .trial_history import REPORT, fingerprint, replay
from .trial_metrics import evaluate, summarize
from .trial_specs import SPECS


def valid_quote(q, now):
    stamp = parse_time(q.get("datetime"))
    expiry = timestamp(q.get("expire_datetime"))
    return (stamp and -2 <= (now - stamp).total_seconds() <= 10
            and stamp.date() == now.date() and q.get("expired") is False
            and expiry and expiry > stamp.timestamp() and q.get("price_tick") == 0.2
            and q.get("volume_multiple") == 300 and finite_number(q.get("last_price"))
            and q["last_price"] > 0 and CONTRACT.fullmatch(str(q.get("symbol", "")))
            and (570 <= stamp.hour * 60 + stamp.minute < 690 or 780 <= stamp.hour * 60 + stamp.minute < 900))


class Trials:
    specs = SPECS
    references = ()
    report_name = REPORT
    prefix = "if-forward"
    lookback = 60
    signature_of = staticmethod(fingerprint)
    make_book = staticmethod(new_book)

    def _replay(self):
        return replay(self.directory, self.config)

    def __init__(self, directory: Path, config: dict):
        self.directory, self.config = directory, config
        self.signature = self.signature_of(config)
        self.path = directory / (self.prefix + "-" + self.signature[:20] + ".json")
        self.lock = threading.RLock()
        self.busy = False
        self.error = self.forward_error = None
        self.token = uuid.uuid4().hex
        self._queue = queue.Queue(maxsize=60)
        self._worker = self._historian = None
        self.history = {}
        self.forward = {"books": {s["id"]: self.make_book() for s in self.specs},
                        "signature": self.signature, "observed": {},
                        "started_at": None, "symbol": None, "last_stamp": 0}
        self._invalid = False
        try:
            if self.path.exists():
                saved = json.loads(self.path.read_text(encoding="utf8"))
                if (set(saved["books"]) != set(self.forward["books"])
                        or saved["signature"] != self.signature):
                    raise ValueError("incomplete forward state")
                for key, book in saved["books"].items():
                    self._forward_stats(key, book)
                self.forward = saved
        except (OSError, ValueError, KeyError, TypeError, ZeroDivisionError):
            self._invalid = True
            self.forward_error = "并行账本无法读取，已保留原文件并停止验证。"
        try:
            if (directory / self.report_name).exists():
                saved = json.loads((directory / self.report_name).read_text(encoding="utf8"))
                expected = {s["id"] for s in (*self.specs, *self.references)}
                if saved["signature"] == self.signature and set(saved["results"]) == expected:
                    self.history = saved
        except (OSError, ValueError, KeyError, TypeError):
            self.error = "历史报告无法读取，请重新回测。"

    def start(self):
        if not self._invalid:
            self._worker = threading.Thread(target=self._consume, name="if-shadow", daemon=True)
            self._worker.start()
        if not self.history.get("source", {}).get("fixed"):
            self.backtest()

    def close(self):
        if self._worker and self._worker.is_alive():
            self._queue.put(None)
            self._worker.join(timeout=4)
        if self._historian:
            self._historian.join(timeout=5)

    def backtest(self):
        with self.lock:
            if self.busy:
                return {"status": "busy", "message": "回测正在运行。"}
            self.busy = True
            self.error = None
            self.token = uuid.uuid4().hex
            self._historian = threading.Thread(target=self._backtest, name="if-backtest", daemon=True)
            self._historian.start()
            return {"status": "accepted", "message": "正在按交易日分别检验各组规则。"}

    def _backtest(self):
        try:
            report = self._replay()
            with self.lock:
                self.history = report
        except Exception as exc:
            with self.lock:
                self.error = f"历史回测未完成（{type(exc).__name__}）。请核对历史行情，先前报告如有保留仅供参考。"
        finally:
            with self.lock:
                self.busy = False

    def submit(self, market, quote, allow_entry):
        # Copy only the indicator lookback. No disk/network I/O in the risk loop.
        if (self._invalid or not quote.get("calendar_verified") or not quote.get("session_open")
                or not market.get("quote_is_fresh") or market.get("status") != "connected"):
            return
        now = now_china()
        if not valid_quote(quote, now):
            return
        old = market.get("previous_quote") or {}
        try:
            self._queue.put_nowait((quote, market.get("bars_1m", [])[-self.lookback:],
                                    market.get("bars_5m", [])[-60:], allow_entry,
                                    market.get("main_symbol") or quote["symbol"],
                                    old if valid_quote(old, now) else {}))
        except queue.Full:
            self._invalid = True
            self.forward_error = "并行行情处理落后，已停止验证，主模拟盘继续运行。"

    def _consume(self):
        while True:
            args = self._queue.get()
            if args is None:
                if not self._invalid and self.forward["started_at"]:
                    write_json(self.path, self.forward)
                return
            if self._invalid:
                continue
            try:
                with self.lock:
                    self._observe(*args)
            except Exception as exc:
                self._invalid = True
                self.forward_error = f"并行验证已停止（{type(exc).__name__}），请检查本地账本。"

    def _observe(self, quote, one, five, allow_entry, main, previous):
        f = self.forward
        at = timestamp(quote["datetime"])
        if at <= f["last_stamp"]:
            return
        books = f["books"]
        prior = f["symbol"]
        if prior and prior != main:
            # A roll must use fresh executable quotes for the OLD month. No
            # synthetic exit on yesterday's quote or the new contract's price.
            old = quote if quote["symbol"] == prior else previous
            for book in books.values():
                if book["position"] and (not old or not force_close(book, self.config, old)):
                    self.forward_error = "换月中，等待旧合约可成交报价。"
                    write_json(self.path, f)
                    return
            f["symbol"] = None
            self.forward_error = None
            write_json(self.path, f)
        if quote["symbol"] != main:
            return
        if f["started_at"] is None:
            f["started_at"] = quote["datetime"]
        f["symbol"] = main
        new_minute = int(f["last_stamp"] // 60) != int(at // 60)
        f["last_stamp"] = at
        # Pausing the main account must not earn days of forward validation.
        # Count a day only after observing at least 90% of its trading minutes.
        observed, dirty = self._advance(books, quote, one, five, allow_entry, new_minute)
        if allow_entry and observed:
            day = parse_time(quote["datetime"]).date().isoformat()
            f["observed"][day] = f["observed"].get(day, 0) + 1
        if dirty or new_minute:
            write_json(self.path, f)

    def _advance(self, books, quote, one, five, allow_entry, new_minute):
        dirty = False
        for spec in self.specs:
            book = books[spec["id"]]
            protected = book["position"] is not None
            live_step(book, spec, self.config, quote, one, five, allow_entry=allow_entry)
            dirty |= protected or book["position"] is not None
        return new_minute and len(one) >= 15 and len(five) >= 22, dirty

    def _forward_stats(self, key, book):
        return summarize(book)

    def _checks(self, stages, baseline, neighbors):
        return evaluate(stages, baseline, neighbors)

    def _rows(self):
        results = self.history.get("results", {})
        fixed = self.history.get("source", {}).get("fixed", False)
        rows = []
        for spec in self.specs:
            key = spec["id"]
            history = results.get(key, {})
            forward = self._forward_stats(key, self.forward["books"][key])
            forward["days"] = sum(minutes >= 216 for minutes in self.forward["observed"].values())
            stages = {**history.get("stages", {}), "forward": forward}
            neighbors = history.get("neighbors", [])
            checks = []
            status = "base"
            if key != "base":
                checks = self._checks(stages, rows[0]["stages"], neighbors)
                if not fixed:
                    checks.insert(0, dict(label="固定历史行情", detail="近期缓存不能用于正式验收。", status="pending"))
                statuses = {check["status"] for check in checks}
                status = "fail" if "fail" in statuses else "pass" if statuses == {"pass"} else "pending"
            rows.append(dict(id=key, name=spec["name"], description=spec["description"],
                             checks=checks, stages=stages, neighbors=neighbors, status=status))
        for spec in self.references:
            stages = results.get(spec["id"], {}).get("stages", {})
            rows.append(dict(**spec, stages=stages, checks=[], neighbors=[], status="reference"))
        return rows

    def state(self, active=None):
        with self.lock:
            today = now_china().date().isoformat()
            return dict(enabled=True, busy=self.busy, active=active, token=self.token,
                        started_at=self.forward["started_at"], as_of=self.history.get("as_of"),
                        today_minutes=self.forward["observed"].get(today, 0),
                        source=self.history.get("source", {}), rows=self._rows(),
                        message="通过全部检验后仍需确认，主模拟盘不会自动换规则。",
                        error=self.forward_error or self.error)

    def can_adopt(self, key, token):
        with self.lock:
            return (token == self.token and not self.busy and not self.error and not self.forward_error
                    and not self._invalid and any(r["id"] == key and r["status"] == "pass" for r in self._rows()))
