"""Service wiring tests with disposable accounts, no external feeds or models."""
import datetime as dt
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from futures_app.common import CHINA, ROOT
from futures_app.service import TradingService
from test_trial_engine import quote


class RegimeServiceTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / "calendar.json").write_bytes((ROOT / "calendar.json").read_bytes())

    def make_service(self, *, enabled=True, original=True):
        config = json.loads((ROOT / "config.json").read_text(encoding="utf8"))
        config["regimes"]["enabled"] = enabled
        config["trials"]["enabled"] = original
        config["automatic_trading_enabled"] = False
        (self.root / "config.json").write_text(json.dumps(config), encoding="utf8")
        service = TradingService(self.root)
        self.addCleanup(service.stop)
        return service

    def test_research_is_independent_and_has_no_adopt_action(self):
        service = self.make_service(original=False)
        self.assertIsNone(service.state()["trials"])
        self.assertIsNotNone(service.state()["regimes"])
        with patch.object(service.regimes, "backtest", return_value={"status": "accepted"}) as replay:
            self.assertEqual(service.control("regime_backtest")["status"], "accepted")
            self.assertEqual(service.control("backtest")["status"], "blocked")
            replay.assert_called_once_with()
        self.assertEqual(service.control("adopt", trial_id="switch", token="none")["status"], "blocked")
        self.assertIsNone(service._adopted)

    def test_disabling_research_preserves_original_trials(self):
        service = self.make_service(enabled=False)
        self.assertIsNone(service.state()["regimes"])
        self.assertIsNotNone(service.state()["trials"])
        self.assertEqual(service.control("regime_backtest")["status"], "blocked")
        with patch.object(service.trials, "backtest", return_value={"status": "accepted"}) as replay:
            self.assertEqual(service.control("backtest")["status"], "accepted")
            replay.assert_called_once_with()

    def test_start_and_reconnect_keep_the_contract_with_live_exposure(self):
        service = self.make_service()
        service.trials.forward["symbol"] = "CFFEX.IF2612"
        service.regimes.forward["symbol"] = "CFFEX.IF2703"
        original = next(iter(service.trials.forward["books"].values()))
        study = next(iter(service.regimes.forward["books"].values()))
        original["position"] = {"symbol": "CFFEX.IF2612"}
        with patch.object(service.feed, "start") as feed_start, patch.object(service, "_run"), \
                patch.object(service, "request_daily_rules"), patch.object(service.trials, "start") as first, \
                patch.object(service.regimes, "start") as second:
            service.start()
            first.assert_called_once_with()
            second.assert_called_once_with()
            feed_start.assert_called_once_with(None)
            self.assertEqual(service.feed.trial_symbol, "CFFEX.IF2612")
        original["position"] = None
        study["position"] = {"symbol": "CFFEX.IF2703"}
        service._watch_trial_contract()
        self.assertEqual(service.feed.trial_symbol, "CFFEX.IF2703")

    def test_same_quote_reaches_both_queues_with_own_lookbacks_and_pause(self):
        service = self.make_service()
        moment = dt.datetime(2026, 12, 8, 10, 15, tzinfo=CHINA)
        tick = dict(quote(moment.timestamp(), 4044), datetime=moment.isoformat(),
                    calendar_verified=True, session_open=True, expired=False)
        bars = [{"datetime": moment.timestamp() - i * 60} for i in reversed(range(1400))]
        market = {"status": "connected", "quote_is_fresh": True, "bars_1m": bars, "bars_5m": []}
        calendar = {"session_open": True, "is_trading_day": True}
        with patch.object(service._stop, "wait", side_effect=[False, True]), \
                patch.object(service, "_market", return_value=(market, calendar, tick)), \
                patch.object(service, "request_daily_rules"), \
                patch.object(service.broker, "on_quote", return_value={"position": None}), \
                patch("futures_app.trials.now_china", return_value=moment):
            service._run()
        for study, length in ((service.trials, 60), (service.regimes, 1201)):
            queued = study._queue.get_nowait()
            self.assertEqual(queued[0], tick)
            self.assertEqual(queued[1], bars[-length:])
            self.assertFalse(queued[3])
        self.assertNotEqual(service.trials.path, service.regimes.path)
        self.assertFalse(service.broker.history(limit=10)["trades"])


if __name__ == "__main__":
    unittest.main()
