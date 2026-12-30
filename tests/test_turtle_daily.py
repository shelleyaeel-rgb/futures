"""Daily breakout controls on synthetic IF sessions; never read live files."""
from copy import deepcopy
from datetime import datetime, timedelta
import json
import unittest

from futures_app.strategy import CHINA
from futures_app.trial_engine import new_book
from futures_app.trial_metrics import summarize
from futures_app.turtle_daily import run_daily
from test_trial_engine import CONFIG


QUIET = (4000, 4001, 3999, 4000)
RISING = (4000, 4002, 3999, 4002)
HIGH = (4010, 4011, 4009, 4010)
PULLBACK = (4008, 4009, 4007, 4008)


def series(days, offset=0):
    """Put the daily range in minute one, then stay flat at its close."""
    rows = []
    date = datetime(2025, 1, 6, 9, 30, tzinfo=CHINA) + timedelta(days=offset)
    for opening, high, low, close in days:
        while date.weekday() >= 5:
            date += timedelta(days=1)
        stamp = date.timestamp()
        for minute in range(240):
            rows.append({"datetime": stamp + (minute + 90 * (minute >= 120)) * 60,
                         "open": opening if minute == 0 else close, "high": high if minute == 0 else close,
                         "low": low if minute == 0 else close, "close": close, "volume": 5})
        date += timedelta(days=1)
    return rows


class TurtleDailyTests(unittest.TestCase):
    def test_warmup_only_counts_prior_complete_sessions_and_one_tick_beyond(self):
        for system, window in ((1, 20), (2, 55)):
            bars = series([QUIET] * (window + 1) + [RISING])
            initial = run_daily(bars, CONFIG, system=system, end=window * 240)
            self.assertEqual(initial["ready_days"], 0)
            self.assertIsNone(initial["min_risk"])
            self.assertIsNone(summarize(initial)["expectancy"])
            sample = run_daily(bars, CONFIG, system=system, start=window * 240)
            self.assertEqual(len(sample["days"]), 2)
            self.assertEqual((sample["ready_days"], sample["signals"]), (2, 1))
            trade, = sample["trades"]
            self.assertEqual(trade["opened_at"], bars[(window + 1) * 240]["datetime"])
            self.assertEqual(trade["entry_price"], 4001.8)  # channel + tick, half spread and slip
            self.assertEqual(trade["n"], 2)
            self.assertEqual(trade["stop_loss"], 3997.8)
            self.assertEqual(trade["planned_risk"], 2139.58)
            self.assertEqual(trade["reason"], "end")
            self.assertAlmostEqual(trade["gross"] - trade["fees"], trade["net"])
            self.assertEqual(sample["net_pnl"], trade["net"])
            self.assertIsNone(sample["position"])

    def test_system_one_filter_tracks_a_winner_during_warmup_in_either_direction(self):
        prior = [QUIET] * 55
        prior[13] = (4000, 4015, 3985, 4000)
        prior += [RISING] + [HIGH] * 10 + [PULLBACK]
        first, = run_daily(series(prior), CONFIG)["trades"]
        self.assertEqual(first["reason"], "channel")
        self.assertGreater(first["net"], 0)
        # The previous long winner filters both the next long and the next short.
        for side, move, insurance, fill in (
            ("long", (4011, 4012, 4010, 4012), (4013, 4016, 4013, 4016), 4015.8),
            ("short", (3998, 3998, 3997, 3997), (3982, 3983, 3981, 3982), 3981.4),
        ):
            bars = series(prior + [move, insurance])
            start = len(prior) * 240
            skip = run_daily(bars, CONFIG, start=start, end=start + 240)
            self.assertEqual((skip["signals"], skip["filtered"], skip["trades"]), (0, 1, []))
            sample = run_daily(bars, CONFIG, start=start)
            self.assertEqual((sample["filtered"], sample["failsafe"], sample["signals"]), (1, 1, 1))
            trade, = sample["trades"]
            self.assertEqual((trade["entry_kind"], trade["side"], trade["entry_price"]),
                             ("failsafe", side, fill))

    def test_system_two_uses_twenty_day_exit_and_ignores_system_one_filter(self):
        prior = [QUIET] * 55 + [RISING] + [HIGH] * 10 + [PULLBACK]
        early, = run_daily(series(prior), CONFIG, system=2)["trades"]
        self.assertEqual(early["reason"], "end")
        later = prior + [HIGH] * 9 + [(4006, 4007, 4005, 4006)]
        book = run_daily(series(later), CONFIG, system=2)
        trade, = book["trades"]
        self.assertEqual((trade["reason"], trade["price"]), ("channel", 4005.4))
        self.assertEqual((book["filtered"], book["failsafe"]), (0, 0))

    def test_gap_true_range_smoothing_stop_rounding_and_overnight_execution(self):
        # First N = 2, next TR = 7 due to the gap, new N = (19*2+7)/20.
        days = [QUIET] * 54 + [(4006, 4007, 4005, 4006), HIGH, (3997, 4001, 3996, 4000)]
        trade, = run_daily(series(days), CONFIG, system=2)["trades"]
        self.assertEqual((trade["n"], trade["entry_price"], trade["stop_loss"]), (2.25, 4010.6, 4006))
        self.assertEqual((trade["reason"], trade["price"]), ("stop_loss", 3996.4))
        self.assertLess(trade["fees"], 200)
        self.assertGreater(-trade["net"], trade["planned_risk"])

    def test_ambiguous_both_sides_skipped_but_gap_then_stop_is_conservative(self):
        both = series([QUIET] * 20 + [(4000, 4008, 3992, 4005)])
        outcome = run_daily(both, CONFIG)
        self.assertEqual((outcome["ambiguous"], outcome["signals"], outcome["trades"]), (1, 0, []))
        both[-240]["open"] = 4005
        trade, = run_daily(both, CONFIG)["trades"]
        self.assertEqual((trade["reason"], trade["entry_price"], trade["price"]),
                         ("stop_loss", 4005.6, 4001))

    def test_high_risk_is_counted_once_per_breakout_without_fake_trades(self):
        for system, window in ((1, 20), (2, 55)):
            bars = series([(4000, 4040, 3960, 4000)] * window + [(4045, 4046, 4044, 4045)])
            book = run_daily(bars, CONFIG, system=system)
            self.assertEqual((book["signals"], book["risk_rejected"]), (1, 1))
            self.assertGreater(book["min_risk"], 48000)
            self.assertFalse(book["trades"])
            self.assertEqual(book["net_pnl"], 0)
            self.assertIsNone(summarize(book)["profit_factor"])
            json.dumps(book, allow_nan=False)

    def test_risk_cap_equity_margin_and_daily_limit_are_separate(self):
        bars = series([QUIET] * 20 + [RISING])
        for changes, reason in (
            (dict(planned_risk_per_trade_cny=2100), "risk_rejected"),
            (dict(initial_balance_cny=400000), "risk_rejected"),
            (dict(daily_loss_stop_new_entries_cny=100), "daily_rejected"),
            (dict(margin_rate=0.95), "margin_rejected"),
        ):
            config = deepcopy(CONFIG)
            config["simulation_policy" if "margin_rate" in changes else "account"].update(changes)
            result = run_daily(bars, config)
            self.assertEqual(result[reason], 1)
            self.assertFalse(result["trades"])

    def test_contract_change_resets_prior_prices_but_preserves_account(self):
        book = run_daily(series([QUIET] * 20 + [RISING]), CONFIG, book=new_book())
        cash = book["net_pnl"]
        shifted = series([(5000, 5001, 4999, 5000)] * 20, offset=60)
        self.assertIs(run_daily(shifted, CONFIG, book=book), book)
        self.assertEqual((len(book["days"]), book["ready_days"], book["signals"]), (41, 1, 1))
        self.assertEqual(book["net_pnl"], cash)
        with self.assertRaises(ValueError):
            run_daily(shifted, CONFIG, end=239)
        with self.assertRaises(ValueError):
            run_daily(shifted, CONFIG, book={**book, "position": {"side": "long"}})
