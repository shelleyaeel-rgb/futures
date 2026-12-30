"""Synthetic IF bars and quotes only. No market, model or account access."""
from copy import deepcopy
from datetime import datetime
import json
import unittest

from futures_app.strategy import CHINA, aggregate_five_minute, base_strategy_v2, build_context
from futures_app.trial_engine import force_close, live_step, new_book, prepare_history, run_history


CONFIG = {
    "account": {"initial_balance_cny": 1_000_000, "planned_risk_per_trade_cny": 5000,
                "daily_loss_stop_new_entries_cny": 20_000},
    "simulation_policy": {"fee_rates": {"open": 0.00005, "close_today": 0.0005,
                                        "close_previous": 0.00005},
                          "broker_commission_cny_per_side": 20, "slippage_ticks": 2,
                          "margin_rate": 0.2},
}
BASE = {"kind": "base", "value": 0}
START = datetime(2026, 12, 8, 9, 30, tzinfo=CHINA).timestamp()


def make_day(direction=1, start=START):
    bars = []
    for i in range(240):
        price = 4000 + direction * i * 0.4
        bars.append({"datetime": start + (i + (90 if i >= 120 else 0)) * 60,
                     "open": price, "high": price + 3, "low": price - 3,
                     "close": price + direction * 0.2, "volume": 1})
    return bars


def quote(at, last):
    return {"datetime": at, "symbol": "CFFEX.IF2612", "last_price": last,
            "bid_price1": round(last - 0.2, 1), "ask_price1": round(last + 0.2, 1),
            "bid_volume1": 2, "ask_volume1": 2, "lower_limit": 3500, "upper_limit": 4500,
            "expire_datetime": at + 86400 * 6, "price_tick": 0.2, "volume_multiple": 300}


class TrialHistoryTests(unittest.TestCase):
    def test_prepared_signals_match_strategy_and_cannot_see_next_bar(self):
        for direction in (1, -1):
            bars = make_day(direction)
            frames = prepare_history(bars)
            five = aggregate_five_minute(bars)
            for i in (109, 110, 112, 119, 120, 124, 125, 239):
                context = build_context(quote(bars[i]["datetime"], bars[i]["open"]),
                                        bars, five, {}, {}, base_strategy_v2())
                expected = {"short": -1, "long": 1, "observe": 0}[context["signal"]]
                self.assertEqual(frames[i].signal, expected)
                if expected:
                    self.assertEqual(frames[i].atr, context["indicators"]["atr1"])
            self.assertEqual(frames[110].signal, direction)
            self.assertEqual([f.signal for f in frames[120:125]], [0] * 5)
            bars[110].update(high=4100, low=3700, close=3700)
            changed = prepare_history(bars[:111])[-1]
            self.assertEqual((changed.signal, changed.atr), (frames[110].signal, frames[110].atr))

    def test_next_open_double_hit_is_stop_first_in_both_directions(self):
        for direction in (1, -1):
            bars = make_day(direction)
            row = bars[110]
            row.update(high=row["open"] + 30, low=row["open"] - 30)
            book = run_history(prepare_history(bars)[110:111], BASE, CONFIG)
            trade, = book["trades"]
            self.assertEqual(trade["opened_at"], row["datetime"])
            self.assertEqual(trade["reason"], "stop_loss")
            self.assertAlmostEqual(trade["entry_price"], row["open"] + direction * 0.6)
            self.assertEqual(trade["gross"], -3420.0)
            self.assertAlmostEqual(trade["net"], trade["gross"] - trade["fees"])
            self.assertEqual(book["net_pnl"], trade["net"])
            self.assertEqual(book["max_drawdown"], -trade["net"])
            self.assertIsNone(book["position"])

    def test_lunch_gap_and_overnight_exit_use_open_and_correct_costs(self):
        for overnight in (False, True):
            bars = make_day()
            if overnight:
                bars += make_day(start=START + 86400)
            i = 240 if overnight else 120
            bars[i].update(open=4000, high=4001, low=3999, close=4000)
            frames = prepare_history(bars)
            self.assertEqual(frames[i].signal, 0)
            result = run_history(frames[i - 1:i + 1], BASE, CONFIG)
            trade, = result["trades"]
            self.assertEqual(trade["reason"], "stop_loss")
            self.assertEqual(trade["price"], 3999.4)
            self.assertEqual(trade["closed_at"], bars[i]["datetime"])
            self.assertLess(trade["net"], -trade["planned_risk"])
            self.assertEqual(trade["day"], "2026-12-09" if overnight else "2026-12-08")
            self.assertEqual(len(result["days"]), 2 if overnight else 1)
            self.assertEqual(trade["fees"] < 200, overnight)

    def test_cutoff_allows_holding_flat_exits_and_disallows_reentry(self):
        frames = prepare_history(make_day())[224:230]  # 14:44–14:49
        cutoff = {"kind": "cutoff", "value": 14 * 60 + 45}
        flat = {"kind": "flat", "value": 14 * 60 + 45}
        held, = run_history(frames, cutoff, CONFIG)["trades"]
        closed, = run_history(frames, flat, CONFIG)["trades"]
        self.assertEqual(held["reason"], "end")
        self.assertEqual(closed["reason"], "flat")
        self.assertEqual(closed["closed_at"] - closed["opened_at"], 60)
        self.assertFalse(run_history(frames[1:], cutoff, CONFIG)["trades"])
        self.assertFalse(run_history(frames[1:], flat, CONFIG)["trades"])
        self.assertTrue(run_history(frames[1:], BASE, CONFIG)["trades"])

    def test_profit_cooldown_is_independent_from_existing_loss_cooldown(self):
        for profit in (True, False):
            bars = make_day()
            row = bars[140]
            if profit:
                row["high"] = row["open"] + 22.2
            else:
                row["low"] = row["open"] - 11
            frames = prepare_history(bars)[140:153]
            base = run_history(frames, BASE, CONFIG)["trades"]
            trial = run_history(frames, {"kind": "cooldown", "value": 2}, CONFIG)["trades"]
            self.assertEqual(base[0], trial[0])
            self.assertEqual(base[0]["net"] > 0, profit)
            self.assertAlmostEqual(base[1]["opened_at"] - base[0]["closed_at"], 0 if profit else 600, places=2)
            self.assertAlmostEqual(trial[1]["opened_at"] - trial[0]["closed_at"], 120 if profit else 600, places=2)

    def test_independent_books_risk_ratio_margin_and_daily_limits(self):
        frames = prepare_history(make_day())[110:115]
        self.assertEqual(run_history([], BASE, CONFIG), new_book())
        for key, limit in (("planned_risk_per_trade_cny", 3000), ("initial_balance_cny", 200000),
                           ("daily_loss_stop_new_entries_cny", 200)):
            config = deepcopy(CONFIG)
            config["account"][key] = limit
            self.assertFalse(run_history(frames, BASE, config)["trades"])
        quiet = make_day()
        for bar in quiet:
            bar.update(low=bar["open"] - 1, high=bar["open"] + 1)
        self.assertFalse(run_history(prepare_history(quiet)[110:115], BASE, CONFIG)["trades"])
        trade, = run_history(frames, BASE, CONFIG)["trades"]
        self.assertEqual(trade["planned_risk"], 4185.62)

    def test_contract_segments_keep_capital_peak_and_peak_to_trough_loss(self):
        first = prepare_history(make_day())[110:119]
        book = run_history(first, BASE, CONFIG)
        peak, net = book["peak"], book["net_pnl"]
        second = prepare_history(make_day(start=START + 86400))[110:111]
        self.assertIs(run_history(second, BASE, CONFIG, book=book), book)
        self.assertEqual(len(book["days"]), 2)
        self.assertEqual(len(book["trades"]), 2)
        self.assertEqual(book["day_start"], net)
        self.assertAlmostEqual(book["net_pnl"], sum(t["net"] for t in book["trades"]))
        self.assertEqual(book["peak"], peak)
        self.assertAlmostEqual(book["max_drawdown"], peak - book["net_pnl"])


class TrialForwardTests(unittest.TestCase):
    def setUp(self):
        self.bars = make_day()
        self.five = aggregate_five_minute(self.bars)
        self.at = self.bars[110]["datetime"]

    def step(self, book, seconds, last, variant=BASE, *, allow_entry=True, **updates):
        live_step(book, variant, CONFIG, {**quote(self.at + seconds, last), **updates},
                  self.bars, self.five, allow_entry=allow_entry)

    def test_exits_while_entry_paused_and_no_repeat_within_minute(self):
        book = new_book()
        self.step(book, 0, 4044, allow_entry=False)
        self.step(book, 5, 4044)
        self.assertIsNone(book["position"])
        self.step(book, 60, 4044)
        self.assertEqual(book["position"]["entry_price"], 4044.6)
        self.assertEqual(book["net_pnl"], -260.67)
        self.step(book, 65, 4067, allow_entry=False)
        self.step(book, 68, 4068)
        self.assertEqual(book["trades"][0]["reason"], "take_profit")
        self.assertIsNone(book["position"])
        self.assertEqual(book, json.loads(json.dumps(book, allow_nan=False)))

    def test_stop_waits_for_liquidity_and_price_limits_even_after_recovery(self):
        book = new_book()
        self.step(book, 0, 4044)
        self.step(book, 1, 4032, bid_volume1=0)
        self.assertEqual(book["position"]["pending_exit"], "stop_loss")
        self.step(book, 2, 4033, lower_limit=4032.8)
        self.assertFalse(book["trades"])
        self.step(book, 3, 4039, allow_entry=False)
        trade, = book["trades"]
        self.assertEqual(trade["price"], 4038.4)
        self.assertEqual(trade["reason"], "stop_loss")

    def test_trail_changes_distance_only_after_one_risk_unit(self):
        for factor, stop in ((1, 4044.6), (0.75, 4047.2), (0.5, 4050.0)):
            variant = {"kind": "trail", "value": factor}
            book = new_book()
            self.step(book, 0, 4044, variant)
            self.step(book, 1, 4055.2, variant)
            self.assertEqual(book["position"]["stop_loss"], 4033.8)
            self.step(book, 2, 4055.4, variant)
            self.assertEqual(book["position"]["stop_loss"], stop)
            self.step(book, 3, 4047, variant)
            self.assertEqual(bool(book["position"]), factor == 1)

    def test_contract_change_never_fills_missing_or_wrong_quote(self):
        book = new_book()
        self.step(book, 0, 4044)
        saved = deepcopy(book)
        for updates in ({"symbol": "CFFEX.IF2701"}, {"bid_volume1": 0}, {"expired": True}):
            self.assertFalse(force_close(book, CONFIG, {**quote(self.at + 5, 4045), **updates}))
            self.assertEqual(book, saved)
        self.assertTrue(force_close(book, CONFIG, quote(self.at + 5, 4045)))
        self.assertTrue(force_close(book, CONFIG, quote(self.at + 5, 4045)))
        trade, = book["trades"]
        self.assertEqual(trade["reason"], "roll")
        self.assertEqual(trade["symbol"], "CFFEX.IF2612")
        self.assertAlmostEqual(trade["price"], 4044.4)

    def test_missed_flat_window_waits_for_tradable_quote_next_morning(self):
        flat = {"kind": "flat", "value": 14 * 60 + 55}
        book = new_book()
        self.step(book, 0, 4044, flat)
        with self.assertRaises(ValueError):
            run_history([], flat, CONFIG, book=book)
        opening = START + 86400 - self.at
        self.step(book, opening, 4046, flat, bid_volume1=0)
        self.assertEqual(book["position"]["pending_exit"], "flat")
        self.step(book, opening + 1, 4045, flat, allow_entry=False)
        trade, = book["trades"]
        self.assertEqual(trade["reason"], "flat")
        self.assertEqual(trade["day"], "2026-12-09")
        self.assertEqual(trade["symbol"], "CFFEX.IF2612")
        self.assertIsNone(book["position"])

    def test_forward_entry_requires_liquidity_and_unexpired_contract(self):
        for change in ({"ask_volume1": 0}, {"upper_limit": 4044.2}, {"bid_price1": 4044.4},
                       {"expire_datetime": self.at + 600}, {"ask_price1": None}):
            book = new_book()
            self.step(book, 0, 4044, **change)
            self.assertIsNone(book["position"])


if __name__ == "__main__":
    unittest.main()
