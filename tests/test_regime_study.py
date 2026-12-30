"""Exercise the complete historical and forward study without live accounts."""
import datetime as dt
import gzip
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from futures_app import regime_study as study, trial_history
from futures_app.common import CHINA
from futures_app.regime_signals import Entry, Signal, prepare_signals
from futures_app.regime_trials import RegimeTrials
from futures_app.strategy import aggregate_five_minute
from futures_app.trial_engine import prepare_history
from futures_app.trials import Trials
from test_regime_signals import bar
from test_trial_engine import CONFIG, make_day, quote
from test_trial_history import archived_days, DATES, OLD


def decision(rule="breakout", regime="strong_up", distance=7, target=None, direction=1):
    entry = Entry(direction, distance, 3, target, rule)
    return Signal(regime, {rule: entry, "switch": entry}, {}, True, regime, {})


class RegimeBookTests(unittest.TestCase):
    def setUp(self):
        self.rules = study.study_rules(CONFIG)
        self.frames = prepare_history(make_day())

    def test_change_of_regime_keeps_entry_rule_and_uses_its_exit(self):
        book = study.study_book()
        first, second, third = self.frames[:3]
        study.advance(book, "switch", first.tick, decision(), self.rules, True)
        signal = decision("elder", "down", direction=-1)._replace(switch_exits={"elder": 1})
        study.advance(book, "switch", second.tick, signal, self.rules, True)
        self.assertEqual(book["position"]["rule"], "breakout")
        signal = signal._replace(switch_exits={"breakout": 1})
        study.advance(book, "switch", third.tick, signal, self.rules, False)
        trade, = book["trades"]
        self.assertEqual(trade["reason"], "reverse")
        self.assertEqual(trade["closed_at"], third.tick.at)
        self.assertEqual((trade["regime"], trade["rule"]), ("strong_up", "breakout"))
        self.assertEqual(book["signals"], 1)
        stats = study.metrics(book, "switch")
        self.assertEqual(stats["by_regime"]["strong_up"]["net"], trade["net"])
        self.assertAlmostEqual(stats["by_rule"]["breakout"]["mean_r"], trade["net"] / trade["planned_risk"])

    def test_no_minimum_size_exception_and_no_target_inflation(self):
        tick = self.frames[0].tick
        for signal, equity, reason in [
            (decision(distance=16), 2_000_000, "risk_rejected"),
            (decision(distance=10), 750_000, "risk_rejected"),
            (decision("range", "range", target=4003), 1_000_000, "ratio_rejected"),
        ]:
            book = study.study_book()
            rules = self.rules._replace(balance=equity)
            study.advance(book, "switch", tick, signal, rules, True)
            self.assertIsNone(book["position"])
            self.assertEqual(book[reason], 1)
            self.assertIsNone(study.metrics(book, "switch")["mean_r"])
        book = study.study_book()
        study.advance(book, "switch", tick, decision("range", "range", target=4020.11), self.rules, True)
        self.assertEqual(book["position"]["take_profit"], 4020)

    def test_double_hit_stop_first_for_both_sides_and_net_risk_includes_costs(self):
        for direction in (1, -1):
            book = study.study_book()
            frame = self.frames[0]._replace(high=4050, low=3950)
            study.run_intraday(book, "breakout", [frame], [decision(direction=direction)], self.rules, OLD)
            t, = book["trades"]
            self.assertEqual(t["symbol"], OLD)
            self.assertEqual(t["reason"], "stop_loss")
            self.assertGreater(t["planned_risk"], 7 * 300 + t["fees"])
            self.assertAlmostEqual(t["net"], t["gross"] - t["fees"])
            self.assertAlmostEqual(t["entry_price"], 4000 + direction * 0.6)

    def test_cutoff_flattens_and_prevents_reentry(self):
        book = study.study_book()
        study.run_intraday(book, "switch", self.frames[-6:], [decision()] * 6, self.rules, OLD)
        trade, = book["trades"]
        self.assertEqual((trade["reason"], trade["closed_at"]), ("flat", self.frames[-5].tick.at))
        self.assertEqual(study.metrics(book, "switch")["other_rejected"], 4)


class RegimeStudyTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.enterContext(patch.object(trial_history, "now_china",
                                      return_value=dt.datetime(2026, 12, 30, tzinfo=CHINA)))

    def test_replay_matches_v2_and_isolates_all_samples_and_symbols(self):
        days = archived_days()
        # Narrower bars put a one-lot breakout within budget.
        for raw in days.values():
            for row in raw["bars"]:
                row[2], row[3] = row[1] + .4, row[1] - .4
        old, _ = trial_history._replay(days, False, CONFIG)
        path = self.root / trial_history.REPORT
        path.write_text("old", encoding="utf8")
        with patch.object(study, "_input", return_value=(days, False)):
            report = study.replay(self.root, CONFIG)
        self.assertEqual(path.read_text(encoding="utf8"), "old")
        with gzip.open(self.root / study.FILLS, "rt", encoding="utf8") as f:
            ledger = json.load(f)
        self.assertEqual(ledger["as_of"], report["as_of"])
        self.assertEqual(old["source"], report["source"])
        for phase, original in old["results"]["base"]["stages"].items():
            current = report["results"]["base"]["stages"][phase]
            self.assertEqual(original, {k: current[k] for k in original})
        trades = ledger["trades"]["switch"]["history"]
        self.assertTrue(trades)
        self.assertTrue(all(t["symbol"] == OLD and t["day"] >= DATES[3] for t in trades))
        combo = report["results"]["switch"]
        self.assertEqual(combo["stages"]["test"]["ready_days"], 0)
        self.assertEqual(len(combo["neighbors"]), 2)
        self.assertTrue(all(n["days"] == 2 for n in combo["neighbors"]))
        self.assertAlmostEqual(combo["stages"]["history"]["mean_r"],
                               sum(t["net"] / t["planned_risk"] for t in trades) / len(trades))
        restored = RegimeTrials(self.root, CONFIG)
        self.assertEqual(restored.history, report)
        rows = restored.state()["rows"]
        self.assertEqual(len(rows), 7)
        for row in rows[-2:]:
            self.assertEqual(row["status"], "reference")
            self.assertNotIn("forward", row["stages"])
        self.assertFalse(restored.can_adopt("switch", restored.token))
        for day in DATES[8:]:
            for row in days[day]["bars"]:
                row[1:5] = [4000] * 4
        changed, _ = study._replay(days, False, CONFIG)
        for key, result in report["results"].items():
            other = changed["results"][key]
            self.assertEqual(result["neighbors"], other["neighbors"])
            for phase in ("train", "validation"):
                self.assertEqual(result["stages"][phase], other["stages"][phase])

    def test_forward_matches_replay_and_survives_restart_and_pause(self):
        rows = [bar(i, 4000 + i * .4, .4) for i in range(981)]
        frame = prepare_history(rows)[-1]
        history = study.study_book()
        study.advance(history, "switch", frame.tick, prepare_signals(rows)[-1],
                      study.study_rules(CONFIG), True)
        self.assertIsNotNone(history["position"])
        manager = RegimeTrials(self.root, CONFIG)
        old = Trials(self.root, CONFIG)
        old.path.write_text(json.dumps(old.forward), encoding="utf8")

        def tick(offset, last):
            at = frame.tick.at + offset
            return dict(quote(at, last), datetime=dt.datetime.fromtimestamp(at, CHINA).isoformat())

        q = tick(0, frame.tick.last)
        manager._observe(q, rows, aggregate_five_minute(rows), True, q["symbol"], {})
        again = RegimeTrials(self.root, CONFIG)
        actual = again.forward["books"]["switch"]["position"]
        self.assertEqual(actual, {**history["position"], "symbol": q["symbol"]})
        self.assertEqual(again.state()["current"], "strong_up")
        self.assertEqual(sum(again.forward["observed"].values()), 1)
        again._observe(tick(0, 4100), rows, [], False, q["symbol"], {})
        self.assertTrue(again.forward["books"]["switch"]["position"])
        again._observe(tick(1, 4350), [], [], False, q["symbol"], {})
        latest = RegimeTrials(self.root, CONFIG)
        trade, = latest.forward["books"]["switch"]["trades"]
        self.assertEqual(trade["reason"], "stop_loss")
        self.assertEqual(trade["regime"], "strong_up")
        self.assertEqual(Trials(self.root, CONFIG).forward, old.forward)
        self.assertEqual(latest.state()["rows"][4]["stages"]["forward"]["days"], 0)
        self.assertFalse((self.root / "futures.sqlite3").exists())

    def test_roll_does_not_warm_new_month_with_pre_roll_subscription(self):
        rows = [bar(i, 4000 + i * .4, .4) for i in range(981)]
        at = rows[-1]["datetime"]
        manager = RegimeTrials(self.root, CONFIG)
        for symbol, offset in [(OLD, -60), ("CFFEX.IF2612", 0)]:
            q = dict(quote(at + offset, rows[-1]["open"]), symbol=symbol,
                     datetime=dt.datetime.fromtimestamp(at + offset, CHINA).isoformat())
            manager._observe(q, rows, [], True, symbol, {})
        restarted = RegimeTrials(self.root, CONFIG)
        self.assertEqual(restarted.state()["current"], "cold")
        self.assertEqual(restarted.forward["books"]["switch"]["signals"], 0)
        self.assertEqual(sum(restarted.forward["observed"].values()), 1)

    def test_await_closed_bar_then_count_and_process_minute_exactly_once(self):
        rows = [bar(i, 4000 + i * .4, .4) for i in range(981)]
        at = rows[-1]["datetime"]
        manager = RegimeTrials(self.root, CONFIG)
        book = manager.forward["books"]["switch"]
        for sec in range(4):
            rows[-2]["completed"] = sec > 0
            q = dict(quote(at + sec, rows[-1]["open"]),
                     datetime=dt.datetime.fromtimestamp(at + sec, CHINA).isoformat())
            manager._observe(q, rows, [], True, q["symbol"], {})
            self.assertEqual(book["signals"], int(sec > 0))
            self.assertEqual(sum(manager.forward["observed"].values()), int(sec > 0))
            self.assertEqual(bool(book["position"]), sec > 0)
        self.assertEqual(book["position"]["opened_at"], at + 1)

    def test_missing_trade_labels_block_bad_file_without_stopping_state(self):
        manager = RegimeTrials(self.root, CONFIG)
        manager.forward["books"]["switch"]["trades"].append(
            {"day": "2026-11-23", "net": 10, "fees": 2, "gross": 12, "planned_risk": 20})
        bad = json.dumps(manager.forward)
        manager.path.write_text(bad, encoding="utf8")
        restored = RegimeTrials(self.root, CONFIG)
        self.assertTrue(restored.state()["error"])
        self.assertEqual(restored.path.read_text(encoding="utf8"), bad)
