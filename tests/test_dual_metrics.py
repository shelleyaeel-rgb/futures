"""Period statistics on isolated paper databases only."""
from datetime import datetime, timedelta
import json
from pathlib import Path
import tempfile
import threading
import unittest
from unittest.mock import patch

from futures_app.broker import PaperBroker, THEORY_VERSION, TZ
from futures_app.dual_metrics import PeriodStats, capture
from test_paper_broker import configuration


class DualMetricsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "period.sqlite3"
        self.now = datetime(2026, 11, 2, 10, tzinfo=TZ)
        self.restart()
        self.addCleanup(lambda: self.broker.close())

    def restart(self):
        if hasattr(self, "broker"):
            self.broker.close()
        self.broker = PaperBroker(self.path, configuration())
        self.broker._clock = lambda: self.now

    def quote(self, price=4000, **changes):
        return {"symbol": "CFFEX.IF2612", "last_price": price, "datetime": self.now.isoformat(),
                "price_tick": 0.2, "volume_multiple": 300, "bid_price1": round(price - 0.2, 1),
                "ask_price1": price, "bid_volume1": 10, "ask_volume1": 10, "upper_limit": 6000,
                "lower_limit": 2000, "expire_datetime": datetime(2026, 12, 18, 15, tzinfo=TZ).timestamp(),
                "expired": False, "calendar_verified": True, "session_open": True, **changes}

    def fill(self, price=None):
        self.now += timedelta(seconds=1)
        action = "open_long" if price is None else "close"
        result = self.broker.execute({"action": action, "strategy_version": "trend-v2", "stop_loss": 3990},
                                     self.quote(price or 4000))
        self.assertTrue(result["executed"], result["reason"])
        return result["trade"]

    def test_flat_start_preserves_previous_ledger_but_excludes_its_activity(self):
        self.fill()
        self.assertIsNone(capture(self.broker))
        self.fill(4010)
        boundary = json.loads(json.dumps(capture(self.broker), allow_nan=False))
        self.assertEqual(boundary["equity"], 1001998.58)
        self.assertEqual(boundary["started_at"], self.now.isoformat())
        stats = PeriodStats(self.broker, boundary)
        before = stats.state()
        self.assertEqual(before["account"], self.broker.snapshot()["account"])
        self.assertEqual((before["pnl"], before["return_rate"], before["max_drawdown"]), (0, 0, 0))
        self.assertEqual((before["closed_net"], before["fees"], before["trades"]), (0, 0, 0))
        self.assertIsNone(before["win_rate"])
        self.assertEqual((before["orders"], before["fills"]), ([], []))
        # Same timestamp as the cutoff. This rejected order is new by ID.
        blocked = self.broker.execute({"action": "open_short", "strategy_version": "test"}, self.quote())
        self.assertFalse(blocked["executed"])
        order, = stats.state()["orders"]
        self.assertEqual((order["id"], order["status"]), (blocked["order_id"], "blocked"))
        self.assertEqual(len(self.broker.history()["trades"]), 2)

    def test_position_mark_and_open_fee_affect_pnl_before_close(self):
        boundary = capture(self.broker)
        stats = PeriodStats(self.broker, boundary)
        self.fill()
        held = stats.state()
        self.assertEqual(held["position"], self.broker.snapshot()["position"])
        self.assertEqual((held["pnl"], held["fees"], held["max_drawdown"]), (-200.01, 80.01, 200.01))
        self.assertEqual((held["closed_net"], held["trades"], held["wins"]), (0, 0, 0))
        self.assertIsNone(held["win_rate"])
        self.now += timedelta(seconds=1)
        self.broker.on_quote(self.quote(3997))  # The next 30s disk sample is not due yet.
        result = stats.state()
        self.assertEqual(result["pnl"], -1100.01)
        self.assertEqual(result["max_drawdown"], 1100.01)
        self.assertEqual(result["curve"][-1], {"time": self.now.isoformat(), "pnl": -1100.01})
        self.assertAlmostEqual(result["return_rate"], -1100.01 / boundary["equity"])
        self.assertEqual(result, PeriodStats(self.broker, boundary).state())

    def test_cross_day_settlement_and_open_close_costs_not_counted_twice(self):
        self.fill()
        self.fill(3999)
        boundary = capture(self.broker)
        stats = PeriodStats(self.broker, boundary)
        opening = self.fill()
        self.now += timedelta(days=1)
        self.broker.on_quote(self.quote(4008, pre_settlement=4004))
        self.assertEqual(stats.state()["pnl"], 2199.99)
        closing = self.fill(4002)
        result = stats.state()
        self.assertEqual(result["closed_net"], closing["net_pnl"])
        self.assertEqual(result["pnl"], closing["net_pnl"])
        self.assertAlmostEqual(result["fees"], opening["fees"]["total"] + closing["fees"]["total"])
        self.assertAlmostEqual(result["max_drawdown"], 2199.99 - closing["net_pnl"])
        self.assertEqual((result["wins"], result["trades"], result["win_rate"]), (1, 1, 1))
        self.assertEqual([t["action"] for t in result["fills"]], ["close", "open_long"])
        self.assertEqual(result["fills"][0]["fees"]["fee_kind"], "close_previous")
        self.assertAlmostEqual(result["return_rate"], closing["net_pnl"] / boundary["equity"])
        self.restart()
        self.assertEqual(result, PeriodStats(self.broker, boundary).state())

    def test_recent_fifty_records_do_not_limit_total_counts_or_get_duplicated(self):
        boundary = capture(self.broker)
        stats = PeriodStats(self.broker, boundary)
        for n in range(30):
            self.fill()
            self.fill(4010 if n % 3 else 3999)
        state = stats.state()
        recent = self.broker.history(limit=50)
        self.assertEqual(state["fills"], recent["trades"])
        self.assertEqual(state["orders"], recent["orders"])
        self.assertEqual((state["trades"], state["wins"], state["win_rate"]), (30, 20, 2 / 3))
        self.assertEqual(state, stats.state())
        state["fills"][0]["fees"]["total"] = "modified"
        state["orders"][0].clear()
        self.assertEqual(stats.state()["fills"], recent["trades"])
        self.assertEqual(stats.state()["orders"], recent["orders"])
        self.fill()
        self.fill(4010)
        fresh = stats.state()
        self.assertEqual((fresh["trades"], fresh["wins"]), (31, 21))
        self.assertEqual(fresh, PeriodStats(self.broker, boundary).state())
        json.dumps(fresh, allow_nan=False)

    def test_drawdown_includes_every_sample_while_plot_and_queries_stay_bounded(self):
        boundary = capture(self.broker)
        stats = PeriodStats(self.broker, boundary)
        with self.broker._transaction():
            for i in range(4100):
                self.now += timedelta(seconds=30)
                value = {12: 10000, 2813: -2500}.get(i, i % 10)
                row = {"time": self.now.isoformat(), "equity": str(1000000 + value)}
                self.broker._db.execute("INSERT INTO paper_equity(payload) VALUES(?)", (json.dumps(row),))
        self.now += timedelta(seconds=1)
        state = stats.state()
        self.assertEqual(state["max_drawdown"], 12500)
        self.assertLessEqual(len(state["curve"]), 200)
        self.assertEqual(state["curve"][0], {"time": boundary["started_at"], "pnl": 0})
        self.assertEqual(state["curve"][-1], {"time": self.now.isoformat(), "pnl": 0})
        values = [p["pnl"] for p in state["curve"]]
        self.assertEqual((min(values), max(values)), (-2500, 10000))
        with patch("futures_app.dual_metrics.json.loads", wraps=json.loads) as parse:
            self.assertEqual(stats.state(), state)
            self.assertLess(parse.call_count, 10)
        self.now += timedelta(seconds=1)
        self.broker._db.execute("INSERT INTO paper_equity(payload) VALUES(?)",
                                (json.dumps({"time": self.now.isoformat(), "equity": "995000"}),))
        self.assertEqual(stats.state()["max_drawdown"], 15000)
        self.assertEqual(stats.state(), PeriodStats(self.broker, boundary).state())

    def test_capture_waits_for_broker_and_does_not_close_outer_transaction(self):
        with self.broker._transaction():
            self.assertIsNotNone(capture(self.broker))
            self.assertTrue(self.broker._db.in_transaction)
        boundaries = []
        reader = threading.Thread(target=lambda: boundaries.append(capture(self.broker)))
        with self.broker._lock:
            reader.start()
            self.fill()
        reader.join(timeout=5)
        self.assertEqual(boundaries, [None])
        self.assertFalse(self.broker._db.in_transaction)

    def test_start_from_another_account_is_rejected(self):
        wrong = {**capture(self.broker), "created_at": "2000-01-01T00:00:00+08:00"}
        with self.assertRaises(ValueError):
            PeriodStats(self.broker, wrong).state()

    def test_same_starting_equity_and_fills_give_same_period_result_on_both_ledgers(self):
        self.fill()
        self.fill(3999)
        primary_start = capture(self.broker)
        config = configuration()
        config["account"]["initial_balance_cny"] = primary_start["equity"]
        theory = PaperBroker(self.path.with_name("theory.sqlite3"), config, theory=True)
        self.addCleanup(theory.close)
        theory._clock = lambda: self.now
        primary = PeriodStats(self.broker, primary_start)
        other = PeriodStats(theory, capture(theory))
        self.fill()
        decision = {"action": "open_long", "strategy_version": THEORY_VERSION,
                    "theory_plan": {"rule": "breakout", "regime": "strong_up",
                                    "distance": 9, "reward": 3, "target": None}}
        self.assertTrue(theory.execute(decision, self.quote())["executed"])
        self.assertIsNone(capture(theory))
        self.fill(4010)
        self.assertTrue(theory.execute({"action": "close", "strategy_version": THEORY_VERSION},
                                       self.quote(4010))["executed"])
        first, second = primary.state(), other.state()
        self.assertNotEqual(first["account"]["total_fees"], second["account"]["total_fees"])
        self.assertEqual(second["fills"][0]["rule"], "breakout")
        for key in ("pnl", "fees", "return_rate", "closed_net", "trades", "wins", "win_rate", "max_drawdown"):
            self.assertEqual(first[key], second[key], key)
        # A new account can have an extra pre-fill mark. Match the common
        # endpoints and trade marks, not the number of independent samples.
        self.assertEqual(first["curve"][0], second["curve"][0])
        self.assertEqual(first["curve"][-2:], second["curve"][-2:])
