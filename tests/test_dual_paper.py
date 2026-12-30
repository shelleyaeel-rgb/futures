"""Paired paper accounts with deterministic clocks, bars, and executable quotes."""
import datetime as dt
from pathlib import Path
import tempfile
import unittest

from futures_app.broker import PaperBroker
from futures_app.common import CHINA, ROOT
from futures_app.dual_paper import DualPaper
from futures_app.service import TradingService
from test_paper_broker import configuration
from test_regime_signals import bar
from test_trial_engine import quote


SESSION = {"calendar_verified": True, "session_open": True}
SYMBOL = "CFFEX.IF2612"


class DualTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.main = PaperBroker(self.root / "main.sqlite3", configuration())
        self.addCleanup(self.main.close)
        self.bars = [bar(i, 4000 + .4 * i, .4) for i in range(981)]
        self.now = dt.datetime.fromtimestamp(self.bars[-1]["datetime"], CHINA)
        self.main._clock = lambda: self.now

    def create(self):
        self.dual = DualPaper(self.main, self.root, configuration(), True)
        self.addCleanup(self.dual.close)
        if self.dual.broker:
            self.dual.broker._clock = lambda: self.now
        return self.dual

    def q(self, price=4392, **kw):
        return {**quote(self.now.timestamp(), price), "datetime": self.now.isoformat(), "expired": False,
                **SESSION, **kw}

    def packet(self, **changes):
        return dict({"status": "connected", "symbol": SYMBOL, "main_symbol": SYMBOL,
                     "quote": self.q(), "bars_1m": self.bars}, **changes)

    def advance(self, **changes):
        self.dual._observe(self.packet(**changes), SESSION, self.dual._generation)

    def open_main(self):
        result = self.main.execute({"action": "open_short", "strategy_version": "trend-v2-test",
                                    "stop_loss": 4401, "reason": "synthetic"}, self.q())
        self.assertTrue(result["executed"], result["reason"])

    def test_existing_loss_excluded_same_capital_then_independent_orders_and_restart(self):
        self.now -= dt.timedelta(seconds=2)
        self.open_main()
        self.now += dt.timedelta(seconds=1)
        self.main.execute({"action": "close"}, self.q(4394))
        before = self.main.snapshot()["account"]["equity"]
        self.assertLess(before, 1_000_000)
        self.now += dt.timedelta(seconds=1)
        dual = self.create()
        result = dual.state("V2")
        for stats in (result["main"], result["theory"]):
            self.assertEqual(stats["account"]["equity"], before)
            self.assertEqual((stats["fees"], stats["pnl"], stats["fills"]), (0, 0, []))
        self.open_main()
        self.advance()
        pair = dual.state("V2")
        self.assertEqual(pair["main"]["position"]["side"], "short")
        theory = pair["theory"]["position"]
        self.assertEqual((theory["side"], theory["rule"], theory["regime"]), ("long", "breakout", "strong_up"))
        self.assertEqual(len(pair["main"]["fills"]), 1)
        self.assertEqual(len(pair["theory"]["fills"]), 1)
        self.now += dt.timedelta(seconds=1)
        dual.control("theory_pause")
        dual.close()
        restored = self.create()
        self.assertFalse(restored.running)
        self.assertEqual(restored.state("V2")["started_at"], result["started_at"])
        self.assertEqual(restored.symbol, SYMBOL)
        stale = restored.control("theory_close", self.packet(), SESSION, "outdated")
        self.assertEqual(stale["status"], "blocked")
        self.assertEqual(restored.control("theory_close", self.packet(), SESSION,
                                          theory["opened_at"])["status"], "executed")
        restored.control("theory_start")
        self.advance()
        state = restored.state("V2")
        self.assertEqual(state["theory"]["trades"], 1)
        self.assertIsNone(state["theory"]["position"])
        self.assertEqual(state["main"]["position"]["side"], "short")
        self.assertEqual(state["delta"], round(state["theory"]["pnl"] - state["main"]["pnl"], 2))

    def test_wait_until_flat_and_never_inherit_old_trades(self):
        self.open_main()
        dual = self.create()
        self.assertIsNone(dual.broker)
        self.assertIn("等平仓", dual.state("V2")["error"])
        self.now += dt.timedelta(seconds=1)
        self.main.execute({"action": "close"}, self.q())
        self.advance()
        state = dual.state("V2")
        self.assertEqual(state["main"]["fills"], [])
        self.assertEqual(state["theory"]["pnl"], 0)
        self.assertEqual(state["initial_equity"], state["main"]["account"]["equity"])

    def test_queued_stale_or_unverified_market_cannot_enter_or_consume_minute(self):
        dual = self.create()
        self.advance(status="cached")
        self.advance(quote=self.q(datetime=(self.now - dt.timedelta(seconds=15)).isoformat()))
        dual._observe(self.packet(), dict(SESSION, calendar_verified=False), 0)
        self.bars[-2]["completed"] = False
        self.advance()
        self.assertFalse(dual.broker.history()["trades"])
        self.bars[-2]["completed"] = True
        self.now += dt.timedelta(seconds=1)
        self.advance()
        self.assertEqual(dual.symbol, SYMBOL)
        dual.control("theory_pause")
        self.now += dt.timedelta(seconds=1)
        self.advance(quote=self.q(4380))
        state = dual.state("V2")
        self.assertEqual(state["theory"]["fills"][0]["exit_code"], "stop_loss")
        self.assertIsNone(state["theory"]["position"])
        self.assertEqual(state["main"]["pnl"], 0)

    def test_worker_consumes_the_same_feed_without_trading_the_main_account(self):
        dual = self.create()
        dual.start()
        dual.submit(self.packet(), SESSION)
        dual.submit(self.packet(), SESSION)
        dual.close()
        again = self.create()
        state = again.state("V2")
        self.assertFalse(state["error"])
        self.assertEqual(len(state["theory"]["fills"]), 1)
        self.assertEqual(state["main"]["fills"], [])

    def test_pending_roll_waits_for_matching_quote_and_retries_failed_liquidity(self):
        dual = self.create()
        self.advance()
        self.now += dt.timedelta(seconds=1)
        new = "CFFEX.IF2701"
        market = dict(main_symbol=new, symbol=new, quote=self.q(4000, symbol=new))
        self.advance(**market)
        self.assertEqual(dual.symbol, SYMBOL)
        self.advance(**market, previous_quote=self.q(bid_volume1=0))
        self.assertEqual(dual.broker.snapshot()["position"]["pending_exit"], "roll")
        self.now += dt.timedelta(seconds=1)
        self.advance(**market, theory_quote=self.q(4393))
        last = dual.state("V2")["theory"]["fills"][0]
        self.assertEqual((last["symbol"], last["exit_code"]), (SYMBOL, "roll"))
        self.assertGreater(float(last["price"]), 4392)

    def test_different_focus_uses_only_active_contract_bars(self):
        dual = self.create()
        focused = "CFFEX.IF2611"
        market = dict(symbol=focused, quote=self.q(3900, symbol=focused), active_quote=self.q())
        self.advance(**market)
        self.assertIsNone(dual.symbol)
        self.advance(**market, active_bars_1m=self.bars)
        self.assertEqual(dual.symbol, SYMBOL)

    def test_missing_paired_account_is_not_silently_recreated(self):
        dual = self.create()
        dual.close()
        dual.path.rename(self.root / "backup.sqlite3")
        new = self.create()
        self.assertIn("配对", new.state("V2")["error"])
        self.assertFalse(new.path.exists())
        self.assertEqual(new.control("theory_start")["status"], "blocked")

    def test_main_and_theory_controls_remain_separate_in_service(self):
        for filename in ("config.json", "calendar.json"):
            (self.root / filename).write_bytes((ROOT / filename).read_bytes())
        service = TradingService(self.root)
        self.addCleanup(service.stop)
        service.control("pause")
        self.assertTrue(service.state()["dual"]["running"])
        service.control("start")
        service.control("theory_pause")
        self.assertTrue(service.state()["runtime"]["running"])
        self.assertFalse(service.state()["dual"]["running"])
        self.assertEqual(service.control("theory_close", position_id="wrong")["status"], "blocked")
        service.control("theory_start")
        self.assertTrue(service.state()["dual"]["running"])
        self.assertEqual(service.state()["strategy"]["mode"], "daily")
