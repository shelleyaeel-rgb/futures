"""End-to-end chronological replays using only synthetic, temporary files."""
from copy import deepcopy
import datetime as dt
import gzip
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from futures_app import trial_history as history
from futures_app.common import CHINA
from futures_app.trials import Trials
from test_trial_engine import CONFIG, make_day


DATES = [f"2026-10-{day:02d}" for day in (*range(19, 24), *range(26, 31))]
OLD, NEW = "CFFEX.IF2611", "CFFEX.IF2612"
FIELDS = ("datetime", "open", "high", "low", "close", "volume")


def session(day, direction=1):
    opened = dt.datetime.fromisoformat(day + "T09:30:00").replace(tzinfo=CHINA)
    return make_day(direction, opened.timestamp())


def archived_days():
    # Switch in the middle of the validation phase, with a large price gap.
    result = {}
    for i, day in enumerate(DATES):
        rows = session(day)
        for row in rows:
            for key in ("open", "high", "low", "close"):
                row[key] += i * 96 - (800 if i >= 7 else 0)
        result[day] = {"symbol": OLD if i < 7 else NEW,
                       "bars": [[row[key] for key in FIELDS] for row in rows]}
    return result


class TrialHistoryTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.archive = self.root / history.ARCHIVE
        self.report = self.root / history.REPORT
        self.fills = self.root / "if-trial-fills.json.gz"
        digest = hashlib.sha256(",".join(DATES).encode()).hexdigest()
        self.enterContext(patch.object(history, "CALENDAR_DIGEST", digest))
        self.enterContext(patch.object(history, "START", dt.date.fromisoformat(DATES[0])))
        self.enterContext(patch.object(history, "END", dt.date.fromisoformat(DATES[-1])))
        self.enterContext(patch.object(history, "now_china", return_value=dt.datetime(2026, 11, 1, tzinfo=CHINA)))

    def write_archive(self, days, source=history.SYMBOL):
        with gzip.open(self.archive, "wt", encoding="utf8") as f:
            json.dump({"source": source, "days": days}, f)

    def write_preview(self, bars):
        payload = {"symbol": NEW, "bars_1m": bars}
        (self.root / "market-cache.json").write_text(json.dumps(payload), encoding="utf8")

    def test_full_replay_splits_by_day_and_rolls_using_the_old_price(self):
        self.write_archive(dict(reversed(archived_days().items())))
        report = history.replay(self.root, CONFIG)
        self.assertEqual(report, json.loads(self.report.read_text(encoding="utf8")))
        with gzip.open(self.fills, "rt", encoding="utf8") as f:
            ledger = json.load(f)
        self.assertEqual(ledger["as_of"], report["as_of"])
        source = report["source"]
        self.assertTrue(source["fixed"])
        self.assertEqual((source["days"], source["bars"], source["segments"]), (10, 2400, 2))
        self.assertEqual(source["contracts"], [OLD, NEW])
        spans = {"train": DATES[:6], "validation": DATES[6:8], "test": DATES[8:], "history": DATES}
        variants = {"base": [], "cutoff": ["14:40", "14:50"], "flat": ["14:53", "14:57"],
                    "cooldown": ["8 分钟", "12 分钟"], "trail": ["65%", "85%"]}
        self.assertEqual(set(report["results"]), set(variants))
        for key, labels in variants.items():
            result = report["results"][key]
            self.assertEqual([n["name"] for n in result["neighbors"]], labels)
            for n in result["neighbors"]:
                self.assertEqual(n["days"], 2)
                self.assertGreater(n["trades"], 0)
            for phase, dates in spans.items():
                with self.subTest(variant=key, phase=phase):
                    if phase != "history":
                        self.assertEqual(source["split"][phase],
                                         dict(start=dates[0], end=dates[-1], days=len(dates)))
                    stats = result["stages"][phase]
                    trades = ledger["trades"][key][phase]
                    self.assertFalse(stats["open"])
                    self.assertEqual(stats["days"], len(dates))
                    self.assertTrue(trades)
                    self.assertEqual(stats["trades"], len(trades))
                    self.assertAlmostEqual(stats["net"], sum(t["net"] for t in trades))
                    for t in trades:
                        opened = dt.datetime.fromtimestamp(t["opened_at"], CHINA).date().isoformat()
                        self.assertIn(opened, dates)
                        self.assertIn(t["day"], dates)
                        self.assertEqual(t["symbol"], OLD if opened < DATES[7] else NEW)
                        self.assertEqual(t["symbol"], OLD if t["day"] < DATES[7] else NEW)
                        self.assertLess(abs(t["entry_price"] - t["price"]), 100)
                        self.assertAlmostEqual(t["net"], t["gross"] - t["fees"])
        first_new = next(t for t in ledger["trades"]["base"]["history"] if t["symbol"] == NEW)
        # The new contract needs its own complete five-minute lookback.
        self.assertGreaterEqual(first_new["opened_at"], session(DATES[7])[110]["datetime"])

    def test_holdout_prices_cannot_change_training_selection_or_neighbors(self):
        days = archived_days()
        before, _ = history._replay(days, True, CONFIG)
        for day in DATES[8:]:
            days[day]["bars"] = [[r[k] for k in FIELDS] for r in session(day, -1)]
        after, _ = history._replay(days, True, CONFIG)
        self.assertNotEqual(before["results"]["base"]["stages"]["test"],
                            after["results"]["base"]["stages"]["test"])
        for key, item in before["results"].items():
            changed = after["results"][key]
            self.assertEqual(item["neighbors"], changed["neighbors"])
            for phase in ("train", "validation"):
                self.assertEqual(item["stages"][phase], changed["stages"][phase])

    def test_preview_drops_partial_sessions_and_never_authorizes_adoption(self):
        bars = [r for day in DATES[:6] for r in session(day)]
        bars[-1]["complete"] = False
        self.write_preview(bars + session("2026-11-02"))
        source = history.replay(self.root, CONFIG)["source"]
        self.assertFalse(source["fixed"])
        self.assertEqual((source["days"], source["start"], source["end"]), (5, DATES[0], DATES[4]))
        trials = Trials(self.root, CONFIG)
        self.addCleanup(trials.close)
        # Even otherwise successful checks cannot make a rolling cache official.
        with patch("futures_app.trials.evaluate", side_effect=lambda *_: [{"status": "pass"}]):
            state = trials.state()
            for row in state["rows"][1:]:
                self.assertEqual(row["status"], "pending")
                self.assertFalse(trials.can_adopt(row["id"], state["token"]))

    def test_invalid_archive_is_not_replaced_by_a_cache_or_an_old_report(self):
        self.write_preview([r for day in DATES for r in session(day)])
        self.report.write_text("previous report", encoding="utf8")
        self.fills.write_bytes(b"previous fills")
        days = archived_days()
        for omitted in (DATES[0], DATES[5], DATES[-1]):
            self.write_archive({d: rows for d, rows in days.items() if d != omitted})
            with self.assertRaises(ValueError):
                history.replay(self.root, CONFIG)
        self.write_archive(days, "KQ.m@CFFEX.IH")
        with self.assertRaises(ValueError):
            history.replay(self.root, CONFIG)
        self.assertEqual(self.report.read_text(encoding="utf8"), "previous report")
        self.assertEqual(self.fills.read_bytes(), b"previous fills")

    def test_bad_session_symbol_date_minute_or_ohlc_is_rejected(self):
        days = archived_days()
        for day, symbol in (("2026-10-24", OLD), ("2026-10-16", OLD), (DATES[0], "KQ.m@CFFEX.IF")):
            bars = [[r[k] for k in FIELDS] for r in session(day)]
            with self.assertRaises(ValueError):
                history._series({**days, day: {"symbol": symbol, "bars": bars}}, True)
        for case in ("missing", "duplicate", "lunch", "impossible"):
            changed = deepcopy(days)
            bars = changed[DATES[0]]["bars"]
            if case == "missing":
                bars.pop(50)
            elif case == "duplicate":
                bars[1][0] = bars[0][0]
            elif case == "lunch":
                bars[119][0] += 60
            else:
                bars[50][2] = bars[50][3] - 1
            with self.subTest(case=case), self.assertRaises(ValueError):
                history._series(changed, True)

    def test_missing_or_insufficient_data_cannot_produce_a_passing_row(self):
        trials = Trials(self.root, CONFIG)
        self.addCleanup(trials.close)
        state = trials.state()
        for row in state["rows"][1:]:
            self.assertEqual(row["status"], "pending")
            self.assertFalse(trials.can_adopt(row["id"], state["token"]))
        for bars in ([], [r for day in DATES[:4] for r in session(day)]):
            self.write_preview(bars)
            with self.assertRaises(ValueError):
                history.replay(self.root, CONFIG)
        self.assertFalse(self.report.exists())
        self.assertFalse(self.fills.exists())

    def test_cost_change_disqualifies_previous_report(self):
        self.write_archive(archived_days())
        history.replay(self.root, CONFIG)
        config = deepcopy(CONFIG)
        config["simulation_policy"]["slippage_ticks"] += 1
        trials = Trials(self.root, config)
        self.addCleanup(trials.close)
        state = trials.state()
        self.assertFalse(state["source"])
        self.assertTrue(all(row["status"] == "pending" for row in state["rows"][1:]))
