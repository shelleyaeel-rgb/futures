"""Paper-only observation of the market-regime experiments."""
from __future__ import annotations

from .common import parse_time
from .regime_signals import latest_signal
from .regime_study import (DAILY, FORWARD, REPORT, advance, metrics, replay,
                           signature, study_book, study_rules)
from .strategy import timestamp
from .trial_engine import _live_tick, live_step
from .trial_metrics import evaluate
from .trials import Trials


class RegimeTrials(Trials):
    specs = FORWARD
    references = DAILY
    report_name = REPORT
    prefix = "if-regime-forward"
    lookback = 1201
    signature_of = staticmethod(signature)
    make_book = staticmethod(study_book)

    def _replay(self):
        return replay(self.directory, self.config)

    def _advance(self, books, quote, one, five, allow_entry, new_minute):
        tick = _live_tick(quote)
        if tick is None:
            return False, False
        # A quote subscription includes pre-roll history of the new month.
        # Discard that history on observed rolls, as in the segment replay.
        symbol = quote["symbol"]
        previous = self.forward.get("indicator_symbol")
        if previous and symbol != previous:
            self.forward["since"] = parse_time(quote["datetime"]).replace(
                hour=0, minute=0, second=0, microsecond=0).timestamp()
            self.forward["current"] = "cold"
        self.forward["indicator_symbol"] = symbol
        # Quotes can advance before the previous K-line is marked complete.
        # Wait for that bar, never evaluating the same closed minute twice.
        minute = int(tick.at // 60)
        signal = None
        if self.forward.get("decision_minute") != minute:
            if new_minute:
                self.forward["current"] = "cold"
            if any(timestamp(row.get("datetime")) == (minute - 1) * 60
                   and row.get("completed") is not False and row.get("complete") is not False
                   for row in one[-3:]):
                signal = latest_signal(one, tick.at, since=self.forward.get("since"))
                self.forward["decision_minute"] = minute
        if signal:
            self.forward["current"] = signal.regime
        rules = study_rules(self.config)
        dirty = signal is not None
        for spec in self.specs:
            key = spec["id"]
            book = books[key]
            held = book["position"]
            if key == "base":
                live_step(book, spec, self.config, quote, one[-60:], five, allow_entry=allow_entry)
                if not held and book["position"]:
                    book["position"].update(rule=key, regime=signal.regime if signal else "cold")
            else:
                book["last_quote"] = tick.at
                advance(book, key, tick, signal, rules, allow_entry)
            dirty |= held is not None or book["position"] is not None
        return bool(signal and signal.ready), dirty

    def _forward_stats(self, key, book):
        return metrics(book, key)

    def _checks(self, stages, baseline, neighbors):
        checks = evaluate(stages, baseline, neighbors, test_name="末段复核")
        history = stages.get("history", {})
        if history.get("trades"):
            net = history["net"]
            checks.insert(0, dict(label="全段连续回测", detail=f"净利润 {net:,.2f} 元，须大于 0 元",
                                  status="pass" if net > 0 else "fail"))
        return checks

    def state(self, active=None):
        with self.lock:
            return dict(super().state(), current=self.forward.get("current"),
                        message="仅做研究对照。检验通过后提示，主模拟盘保持原规则。")

    def can_adopt(self, key, token):
        return False
