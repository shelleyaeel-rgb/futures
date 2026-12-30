"""Synthetic IF quotes and isolated temporary accounts only."""
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
import unittest

from futures_app.broker import PaperBroker, THEORY_VERSION, TZ
from test_paper_broker import configuration


def opening(side="long", **changes):
    plan = {"rule": "breakout", "regime": "strong_up" if side == "long" else "strong_down",
            "distance": 7.0, "reward": 3.0, "target": None, **changes}
    return {"action": "open_" + side, "origin": "theory", "strategy_version": THEORY_VERSION,
            "reason": "synthetic", "theory_plan": plan}


def closing(code="reverse"):
    return {"action": "close", "origin": "theory_exit", "strategy_version": THEORY_VERSION,
            "exit_code": code}


class TheoryBrokerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.config = configuration()
        self.now = datetime(2026, 11, 2, 10, tzinfo=TZ)
        self.broker = self.make()

    def make(self, name="theory.sqlite3", *, theory=True, config=None):
        broker = PaperBroker(Path(self.temp.name) / name, config or self.config, theory=theory)
        broker._clock = lambda: self.now
        self.addCleanup(broker.close)
        return broker

    def quote(self, last=4000, **updates):
        return {"symbol": "CFFEX.IF2612", "datetime": self.now.isoformat(),
                "last_price": last, "bid_price1": round(last - 0.2, 1), "ask_price1": last,
                "bid_volume1": 5, "ask_volume1": 5, "price_tick": 0.2, "volume_multiple": 300,
                "upper_limit": 4500, "lower_limit": 3500, "expired": False,
                "expire_datetime": datetime(2026, 12, 18, 15, tzinfo=TZ).timestamp(),
                "trading_day": self.now.date().isoformat(), "session_open": True,
                "calendar_verified": True, **updates}

    def advance(self, seconds=1):
        self.now += timedelta(seconds=seconds)

    def test_main_and_theory_are_distinct_ledgers_and_decision_types(self):
        main = self.make("main.sqlite3", theory=False)
        with self.assertRaises(ValueError):
            self.make("main.sqlite3", theory=True)
        with self.assertRaises(ValueError):
            self.make(theory=False)
        normal = {"strategy_version": "trend-v2", "action": "open_long", "stop_loss": 3990}
        self.assertFalse(main.execute(opening(), self.quote())["executed"])
        self.assertFalse(self.broker.execute(normal, self.quote())["executed"])
        self.assertTrue(main.execute(normal, self.quote())["executed"])
        self.assertTrue(self.broker.execute(opening("short"), self.quote())["executed"])
        self.assertEqual(main.snapshot()["position"]["side"], "long")
        self.assertEqual(self.broker.snapshot()["position"]["side"], "short")
        self.advance()
        self.assertTrue(self.broker.execute(closing(), self.quote())["executed"])
        self.assertEqual(len(main.history()["trades"]), 1)
        self.assertEqual(len(self.broker.history()["trades"]), 2)

    def test_fill_based_protection_costs_and_labels_survive_restart(self):
        decision = dict(opening(distance=7.000000000003), stop_loss=1, take_profit=4100)
        result = self.broker.execute(decision, self.quote())
        self.assertTrue(result["executed"], result["reason"])
        p = result["position"]
        self.assertEqual((p["entry_price"], p["stop_loss"], p["take_profit"]), (4000.4, 3993.4, 4021.4))
        self.assertEqual(p["planned_risk"], 2978.93)
        self.assertEqual((p["rule"], p["regime"]), ("breakout", "strong_up"))
        self.assertEqual(self.broker.history()["orders"][0]["decision"]["theory_plan"], decision["theory_plan"])
        self.broker.close()
        restored = self.make()
        self.advance()
        closed = restored.execute(closing(), self.quote(4010))
        self.assertEqual(closed["trade"]["net_pnl"], 1998.58)
        self.assertEqual(closed["trade"]["exit_code"], "reverse")
        self.assertEqual(closed["account"]["equity"], 1001998.58)
        for trade in restored.history()["trades"]:
            self.assertEqual((trade["rule"], trade["regime"]), ("breakout", "strong_up"))

    def test_short_rolling_uses_conservative_tick_rounding_and_trailing(self):
        short = opening("short", rule="elder", regime="down", distance=7.11, reward=2.5)
        opened = self.broker.execute(short, self.quote())
        p = opened["position"]
        self.assertEqual((p["entry_price"], p["stop_loss"], p["take_profit"]), (3999.4, 4006.6, 3981.8))
        self.advance()
        held = self.broker.on_quote(self.quote(3991))
        self.assertEqual(held["position"]["stop_loss"], 3998.2)
        self.advance()
        closed = self.broker.on_quote(self.quote(3998.2))
        self.assertEqual(closed["risk_action"]["trade"]["exit_code"], "stop_loss")
        self.assertEqual(closed["risk_action"]["trade"]["rule"], "elder")

    def test_range_uses_frozen_band_and_actual_net_ratio(self):
        plan = opening(rule="range", regime="range", distance=5.1, reward=50, target=4004)
        rejected = self.broker.execute(plan, self.quote())
        self.assertIn("扣费后", rejected["reason"])
        plan["theory_plan"]["target"] = 4018.19
        opened = self.broker.execute(plan, self.quote())
        self.assertEqual(opened["position"]["take_profit"], 4018)
        self.assertEqual(opened["position"]["stop_loss"], 3995.2)
        self.advance()
        closed = self.broker.on_quote(self.quote(4018.2))
        self.assertEqual(closed["risk_action"]["trade"]["exit_code"], "take_profit")
        self.assertEqual(closed["risk_action"]["trade"]["regime"], "range")

    def test_no_unvalidated_plan_or_wrong_regime_can_trade(self):
        invalid = [
            dict(opening(), strategy_version="other"), dict(opening(), rule_plan={}),
            dict(opening(), theory_plan=None, stop_loss=3990), opening(extra=True),
            opening(rule="elder", reward=2.5), opening(regime="strong_down"),
            opening(rule="range", regime="range"), opening(regime="shock"),
            opening(target=4020), opening(distance=0), opening(distance=float("nan")),
            opening(distance=1e100), opening(reward=True), opening(reward=4),
            opening("short", rule="elder", regime="up", reward=2.5),
        ]
        for decision in invalid:
            with self.subTest(decision=decision):
                self.assertEqual(self.broker.execute(decision, self.quote())["status"], "blocked")
        self.assertIsNone(self.broker.snapshot()["position"])
        self.assertEqual(self.broker.history()["trades"], [])

    def test_dynamic_half_percent_cap_recomputed_after_loss_and_restart(self):
        self.config["account"]["initial_balance_cny"] = 596000
        account = self.make("seeded.sqlite3")
        self.assertEqual(account.snapshot()["account"]["planned_risk_per_trade"], 2980)
        self.assertTrue(account.execute(opening(), self.quote())["executed"])  # 2978.93 <= 2980
        self.advance()
        closed = account.execute(closing(), self.quote())
        self.assertLess(closed["trade"]["net_pnl"], 0)
        account.close()
        self.config["account"]["initial_balance_cny"] = 1000000
        account = self.make("seeded.sqlite3")
        self.assertEqual(account.snapshot()["account"]["equity"], closed["account"]["equity"])
        self.assertLess(account.snapshot()["account"]["planned_risk_per_trade"], 2978.93)
        self.advance(599)
        for side in ("long", "short"):
            self.assertIn("冷却10分钟", account.execute(opening(side), self.quote())["reason"])
        self.advance()
        self.assertIn("超过", account.execute(opening(), self.quote())["reason"])
        self.assertTrue(account.execute(opening(distance=6), self.quote())["executed"])

    def test_existing_hard_limits_and_daily_lock_still_apply(self):
        self.config["account"].update(initial_balance_cny=2000000, daily_loss_stop_new_entries_cny=500)
        account = self.make("large.sqlite3")
        self.assertIn("超过5000", account.execute(opening(distance=15), self.quote())["reason"])
        self.assertTrue(account.execute(opening(), self.quote())["executed"])
        self.advance()
        self.assertTrue(account.on_quote(self.quote(3998))["account"]["entry_blocked"])
        self.advance()
        self.assertGreater(account.execute(closing(), self.quote(4005))["trade"]["net_pnl"], 0)
        self.advance(601)
        self.assertFalse(account.execute(opening(), self.quote())["executed"])

    def test_reverse_and_roll_wait_for_real_old_contract_liquidity(self):
        for code in ("reverse", "roll"):
            with self.subTest(code=code):
                account = self.make(code + ".sqlite3")
                self.assertTrue(account.execute(opening(), self.quote())["executed"])
                self.advance()
                blocked = account.execute(closing(code), self.quote(bid_volume1=0))
                self.assertEqual(blocked["status"], "blocked")
                self.assertEqual(blocked["position"]["pending_exit"], code)
                account.close()
                restored = self.make(code + ".sqlite3")
                self.advance()
                wrong = restored.on_quote(self.quote(4100, symbol="CFFEX.IF2703"))
                self.assertFalse(wrong["quote_accepted"])
                self.assertEqual(wrong["position"]["pending_exit"], code)
                self.advance()
                result = restored.on_quote(self.quote(4001))
                self.assertIsNone(result["position"])
                trade = result["risk_action"]["trade"]
                self.assertEqual((trade["exit_code"], trade["origin"]), (code, "theory_exit"))
                self.assertEqual(trade["price"], 4000.4)
                self.assertIsNone(restored.on_quote(self.quote(4001))["risk_action"])
                self.assertEqual(len(restored.history()["trades"]), 2)

    def test_invalid_exit_cannot_install_pending_or_modify_protection(self):
        self.broker.execute(opening(), self.quote())
        self.advance()
        for bad in (closing("other"), dict(closing(), limit_price=4001),
                    dict(closing(), strategy_version="wrong"), dict(closing(), origin="manual"),
                    dict(action="hold", strategy_version=THEORY_VERSION, take_profit=4019)):
            result = self.broker.execute(bad, self.quote(bid_volume1=0))
            self.assertEqual(result["status"], "blocked")
            self.assertIsNone(result["position"]["pending_exit"])
        manual = dict(action="close", origin="manual", strategy_version=THEORY_VERSION)
        self.assertTrue(self.broker.execute(manual, self.quote())["executed"])

    def test_same_tick_roll_never_fills_twice_but_keeps_the_exit(self):
        self.broker.execute(opening(), self.quote())
        blocked = self.broker.execute(closing("roll"), self.quote())
        self.assertFalse(blocked["executed"])
        self.assertEqual(blocked["position"]["pending_exit"], "roll")
        self.assertEqual(len(self.broker.history()["trades"]), 1)
        self.advance()
        filled = self.broker.on_quote(self.quote())
        self.assertEqual(filled["risk_action"]["trade"]["exit_code"], "roll")
        self.assertEqual(len(self.broker.history()["trades"]), 2)

    def test_flat_deadline_ignores_pre_deadline_tick_and_survives_overnight(self):
        self.now = self.now.replace(hour=14, minute=54, second=59)
        self.assertTrue(self.broker.execute(opening(), self.quote())["executed"])
        previous = self.quote()
        self.advance()
        delayed = self.broker.on_quote(previous)
        self.assertEqual(delayed["position"]["pending_exit"], "flat")
        self.assertIsNone(delayed["risk_action"])
        self.assertEqual(self.broker.on_quote(self.quote(bid_volume1=0))["position"]["pending_exit"], "flat")
        self.assertIn("14:55", self.make("empty.sqlite3").execute(opening(), self.quote())["reason"])
        self.broker.close()
        self.now = (self.now + timedelta(days=1)).replace(hour=9, minute=30)
        account = self.make()
        wrong = account.on_quote(self.quote(symbol="CFFEX.IF2703", pre_settlement=4050))
        self.assertFalse(wrong["quote_accepted"])
        self.assertEqual(account.history()["settlements"], [])
        closed = account.on_quote(self.quote(4005, pre_settlement=4002))
        trade = closed["risk_action"]["trade"]
        self.assertEqual(trade["exit_code"], "flat")
        self.assertEqual(trade["fees"]["fee_kind"], "close_previous")
        self.assertAlmostEqual(closed["account"]["equity"], 1000000 + trade["net_pnl"])
