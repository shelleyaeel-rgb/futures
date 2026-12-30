import datetime as dt
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from futures_app.common import CHINA, ROOT
from futures_app.service import TradingService
from futures_app.strategy import aggregate_five_minute
from futures_app.trials import Trials
from test_trial_engine import make_day, quote


class TrialServiceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        for name in ("calendar.json", "config.json"):
            (self.root / name).write_bytes((ROOT / name).read_bytes())
        self.config = json.loads((self.root / "config.json").read_text(encoding="utf8"))
        self.directory = self.root / "data"
        bars = make_day()
        self.one, self.five = bars[:110], aggregate_five_minute(bars[:110])
        self.at = bars[110]["datetime"]
        self.market = {"quote_is_fresh": True, "status": "connected",
                       "bars_1m": self.one, "bars_5m": self.five}

    def tick(self, sec=0, px=4044):
        t = self.at + sec
        return {**quote(t, px), "datetime": dt.datetime.fromtimestamp(t, CHINA).isoformat(),
                "expired": False, "calendar_verified": True, "session_open": True}

    def test_independent_books_valid_quotes_only_pause_protection_restart(self):
        manager = Trials(self.directory, self.config)
        manager.history = {"source": {"fixed": True}}
        q = self.tick()
        manager.start()
        try:
            with patch("futures_app.trials.now_china", return_value=dt.datetime.fromtimestamp(self.at, CHINA)):
                manager.submit(self.market, self.tick(-50), True)
                manager.submit(dict(self.market, status="cached"), q, True)
                manager.submit(self.market, dict(q, calendar_verified=False), True)
                self.assertTrue(manager._queue.empty())
                manager.submit(self.market, q, True)
        finally:
            manager.close()
        again = Trials(self.directory, self.config)
        self.assertFalse(again.forward_error)
        self.assertEqual(again.forward["started_at"], q["datetime"])
        self.assertFalse((self.directory / "futures.sqlite3").exists())
        for book in again.forward["books"].values():
            self.assertIsNotNone(book["position"])
        for t in (q, self.tick(1, 4010), self.tick(2, 4010)):
            again._observe(t, self.one, self.five, False, q["symbol"], {})
        loaded = Trials(self.directory, self.config)
        for row in loaded.state()["rows"]:
            self.assertEqual(row["stages"]["forward"]["trades"], 1)
            self.assertFalse(row["stages"]["forward"]["open"])
            self.assertEqual(row["stages"]["forward"]["days"], 0)
        self.assertEqual(list(loaded.forward["observed"].values()), [1])

    def test_roll_never_closes_with_new_price(self):
        manager = Trials(self.directory, self.config)
        old, new = self.tick(), dict(self.tick(3, 4300), symbol="CFFEX.IF2703")
        manager._observe(old, self.one, self.five, True, old["symbol"], {})
        manager._observe(new, [], [], False, new["symbol"], {})
        self.assertIn("旧合约", manager.forward_error)
        manager._observe(new, [], [], False, new["symbol"], self.tick(2, 4040))
        self.assertIsNone(manager.forward_error)
        for book in manager.forward["books"].values():
            self.assertEqual(book["trades"][0]["reason"], "roll")
            self.assertLess(book["trades"][0]["price"], 4040)
            self.assertEqual(book["trades"][0]["symbol"], old["symbol"])

    def test_concurrent_backtests_do_not_block_state_and_preserve_results(self):
        manager = Trials(self.directory, self.config)
        manager.history = {"as_of": "before"}
        started, released = threading.Event(), threading.Event()
        def wait(*_):
            started.set()
            released.wait(3)
            raise ValueError()
        with patch("futures_app.trials.replay", side_effect=wait):
            self.assertEqual(manager.backtest()["status"], "accepted")
            self.assertTrue(started.wait(1))
            self.assertEqual(manager.backtest()["status"], "busy")
            self.assertTrue(manager.state()["busy"])
            released.set()
            manager.close()
        self.assertTrue(manager.state()["error"])
        self.assertEqual(manager.state()["as_of"], "before")
        self.assertFalse(manager.state()["busy"])

    def test_manual_selection_revalidates_status_flatness_and_revision(self):
        service = TradingService(self.root)
        self.addCleanup(service.stop)
        trials = service.trials
        token = trials.state()["token"]
        change = lambda key, t: service.control("adopt", trial_id=key, token=t)["status"]
        self.assertEqual(change("cooldown", token), "blocked")
        trials.history = {"source": {"fixed": True}}
        with patch("futures_app.trials.evaluate", return_value=[{"status": "pass"}]):
            self.assertIsNone(service.state()["trials"]["active"])
            self.assertEqual(change("base", token), "blocked")
            self.assertEqual(change("cooldown", "outdated"), "blocked")
            with patch.object(service.broker, "snapshot", return_value={"position": {"quantity": 1}}):
                self.assertEqual(change("cooldown", token), "blocked")
            self.assertEqual(change("cooldown", token), "ok")
        self.assertEqual(service.state()["strategy"]["current"]["version"], "trial-v1-cooldown")
        restored = TradingService(self.root)
        self.addCleanup(restored.stop)
        self.assertEqual(restored.state()["trials"]["active"], "cooldown")
        self.assertEqual(restored.control("restore", trial_id="cooldown", token=token)["status"], "blocked")
        response = restored.control("restore", trial_id="cooldown", token=restored.trials.token)
        self.assertEqual(response["status"], "ok")
        self.assertIsNone(restored.state()["trials"]["active"])

    def test_unreadable_forward_storage_cannot_be_replaced(self):
        manager = Trials(self.directory, self.config)
        self.directory.mkdir()
        manager.path.write_text("{", encoding="utf8")
        manager = Trials(self.directory, self.config)
        self.assertTrue(manager.state()["error"])
        self.assertFalse(manager.can_adopt("cooldown", manager.token))
        manager.close()
        self.assertEqual(manager.path.read_text(encoding="utf8"), "{")
