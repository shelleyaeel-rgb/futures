"""Adopted IF rules operate only on an explicitly versioned simulation."""
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest

from futures_app.broker import PaperBroker, TZ
from futures_app.strategy import base_strategy_v2
from test_paper_broker import configuration


class AdoptedBrokerTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "ledger.sqlite3"
        self.now = datetime(2026, 11, 2, 14, 0, tzinfo=TZ)
        self.restart()
        self.addCleanup(lambda: self.broker.close())

    def restart(self):
        if hasattr(self, "broker"):
            self.broker.close()
        self.broker = PaperBroker(self.path, configuration())
        self.broker._clock = lambda: self.now

    def quote(self, price=4000, **changes):
        return {"symbol": "CFFEX.IF2612", "last_price": price,
                "datetime": self.now.isoformat(), "price_tick": 0.2, "volume_multiple": 300,
                "bid_price1": round(price - 0.2, 1), "ask_price1": price,
                "bid_volume1": 10, "ask_volume1": 10, "upper_limit": 6000, "lower_limit": 2000,
                "expire_datetime": datetime(2026, 12, 18, 15, tzinfo=TZ).timestamp(),
                "expired": False, "calendar_verified": True, "session_open": True, **changes}

    def enter(self, version, action="open_long", **quote):
        strategy = base_strategy_v2()
        decision = {"strategy_version": version, "action": action, "origin": "rules",
                    "rule_plan": {"parameters": strategy["parameters"], "execution": strategy["execution"],
                                  "atr": 5}}
        return self.broker.execute(decision, self.quote(**quote))

    def test_profit_cooldown_uses_net_close_time_and_survives_restart(self):
        self.assertTrue(self.enter("trend-v2")["executed"])
        self.now += timedelta(seconds=1)
        closed = self.broker.execute({"action": "close"}, self.quote(4010))
        self.assertGreater(closed["trade"]["net_pnl"], 0)
        self.restart()
        self.now += timedelta(seconds=599)
        for side in ("open_long", "open_short"):
            blocked = self.enter("trial-v1-cooldown", side)
            self.assertEqual(blocked["status"], "blocked")
            self.assertIn("盈利后冷却10分钟", blocked["reason"])
        self.now += timedelta(seconds=1)
        self.assertTrue(self.enter("trial-v1-cooldown", "open_short")["executed"])

    def test_gross_gain_with_net_loss_keeps_existing_loss_cooldown(self):
        self.assertTrue(self.enter("trial-v1-cooldown")["executed"])
        self.now += timedelta(seconds=1)
        closed = self.broker.execute({"action": "close"}, self.quote(4002))
        self.assertGreater(closed["trade"]["gross_pnl"], 0)
        self.assertLess(closed["trade"]["net_pnl"], 0)
        self.now += timedelta(seconds=1)
        self.assertIn("亏损后冷却10分钟", self.enter("trial-v1-cooldown")["reason"])

    def test_cutoff_allows_holding_past_the_close(self):
        self.now = self.now.replace(minute=44, second=59)
        self.assertTrue(self.enter("trial-v1-cutoff")["executed"])
        self.now = self.now.replace(minute=55)
        self.assertIsNone(self.broker.on_quote(self.quote())["risk_action"])
        self.now = self.now.replace(day=3, hour=9, minute=30)
        self.assertIsNone(self.broker.on_quote(self.quote())["position"]["pending_exit"])

    def test_entry_boundaries_and_lookalike_version(self):
        self.now = self.now.replace(minute=45)
        self.assertIn("14:45", self.enter("trial-v1-cutoff")["reason"])
        self.now = self.now.replace(minute=55)
        for stamp in (self.now - timedelta(seconds=1), self.now):
            self.assertIn("14:55", self.enter("trial-v1-flat", datetime=stamp.isoformat())["reason"])
        self.assertTrue(self.enter("trial-v1-flat-other")["executed"])
        self.now += timedelta(seconds=1)
        self.assertIsNone(self.broker.on_quote(self.quote())["risk_action"])

    def test_flat_only_uses_first_eligible_quote_of_original_contract(self):
        self.now = self.now.replace(minute=54, second=48)
        old_quote = self.quote()
        self.assertTrue(self.enter("trial-v1-flat")["executed"])
        self.now += timedelta(seconds=12)
        stale = self.broker.on_quote(old_quote)
        self.assertFalse(stale["quote_accepted"])
        self.assertEqual(stale["position"]["pending_exit"], "flat")
        delayed = self.quote(datetime=(self.now - timedelta(seconds=1)).isoformat())
        self.assertIsNone(self.broker.on_quote(delayed)["risk_action"])
        other = self.broker.on_quote(self.quote(symbol="CFFEX.IF2703"))
        self.assertIsNone(other["risk_action"])
        illiquid = self.broker.on_quote(self.quote(bid_volume1=0))
        self.assertEqual(illiquid["risk_action"]["status"], "blocked")
        self.assertEqual(len(self.broker.history()["trades"]), 1)
        self.restart()
        self.assertEqual(self.broker.snapshot()["position"]["pending_exit"], "flat")
        self.now += timedelta(seconds=1)
        result = self.broker.on_quote(self.quote(4003))
        self.assertIsNone(result["position"])
        trade = result["risk_action"]["trade"]
        self.assertIn("收盘前平仓", trade["reason"])
        self.assertEqual(trade["price"], 4002.4)
        self.assertEqual(trade["strategy_version"], "trial-v1-flat")
        self.assertEqual(trade["origin"], "program_risk")
        self.assertEqual(len([e for e in self.broker.events() if e["kind"] == "flat_exit_pending"]), 1)

    def test_missed_close_persists_across_days_even_without_tail_quotes(self):
        self.now = self.now.replace(minute=54, second=59)
        self.assertTrue(self.enter("trial-v1-flat", "open_short")["executed"])
        self.now = self.now.replace(day=3, hour=9, minute=29)
        self.restart()
        result = self.broker.on_quote(self.quote(session_open=False))
        self.assertEqual(result["position"]["pending_exit"], "flat")
        self.now += timedelta(seconds=1)
        action = self.broker.on_quote(self.quote(3995))["risk_action"]
        self.assertTrue(action["executed"])
        self.assertEqual(action["trade"]["price"], 3995.4)
        self.assertEqual(action["trade"]["fees"]["fee_kind"], "close_previous")

    def test_flat_at_exact_time_closes_once_and_does_not_reverse(self):
        self.assertTrue(self.enter("trial-v1-flat")["executed"])
        self.now = self.now.replace(minute=55)
        action = self.enter("trial-v1-flat", "open_short")
        self.assertEqual(action["trade"]["action"], "close")
        self.assertIn("收盘前平仓", action["reason"])
        self.assertIsNone(self.broker.on_quote(self.quote())["risk_action"])
        self.assertEqual(len(self.broker.history()["trades"]), 2)

    def test_flat_exact_time_and_stop_precedence(self):
        self.assertTrue(self.enter("trial-v1-flat")["executed"])
        self.now = self.now.replace(minute=54, second=59)
        self.assertIsNone(self.broker.on_quote(self.quote())["risk_action"])
        self.now += timedelta(seconds=1)
        action = self.broker.on_quote(self.quote(3989))["risk_action"]
        self.assertTrue(action["executed"])
        self.assertIn("止损", action["reason"])

    def test_expiry_overrides_scheduled_exit_without_a_fake_fill(self):
        self.assertTrue(self.enter("trial-v1-flat")["executed"])
        self.now = self.now.replace(minute=55)
        held = self.broker.on_quote(self.quote(bid_volume1=0))
        self.assertEqual(held["position"]["pending_exit"], "flat")
        self.now += timedelta(seconds=1)
        held = self.broker.on_quote(self.quote(expired=True))
        self.assertEqual(held["position"]["pending_exit"], "expired_requires_settlement")
        self.assertEqual(len(self.broker.history()["trades"]), 1)

    def test_long_trail_waits_one_full_r_then_locks_75_percent_distance(self):
        self.assertTrue(self.enter("trial-v1-trail")["executed"])
        self.now += timedelta(seconds=1)
        self.assertEqual(self.broker.on_quote(self.quote(4009.2))["position"]["stop_loss"], 3991.4)
        self.now += timedelta(seconds=1)
        trailed = self.broker.on_quote(self.quote(4009.4))["position"]
        self.assertEqual(trailed["initial_risk_distance"], 9)
        self.assertEqual(trailed["stop_loss"], 4002.6)
        self.restart()
        self.now += timedelta(seconds=1)
        pullback = self.broker.on_quote(self.quote(4003))
        self.assertEqual(pullback["position"]["stop_loss"], 4002.6)
        self.now += timedelta(seconds=1)
        self.assertIsNone(self.broker.on_quote(self.quote(4002.6))["position"])

    def test_short_trail_rounds_up_to_tick_and_other_rules_do_not_tighten(self):
        self.assertTrue(self.enter("trial-v1-trail", "open_short")["executed"])
        self.now += timedelta(seconds=1)
        self.assertEqual(self.broker.on_quote(self.quote(3990.4))["position"]["stop_loss"], 3997.2)
        self.now += timedelta(seconds=1)
        stopped = self.broker.on_quote(self.quote(3997.2))
        self.assertIsNone(stopped["position"])
        self.assertLess(stopped["risk_action"]["trade"]["net_pnl"], 0)
        self.now += timedelta(minutes=10)
        self.assertTrue(self.enter("trial-v1-cutoff")["executed"])
        self.now += timedelta(seconds=1)
        self.assertEqual(self.broker.on_quote(self.quote(4009.4))["position"]["stop_loss"], 4000.4)
