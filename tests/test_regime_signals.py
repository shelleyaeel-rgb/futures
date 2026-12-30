"""Public signal interface, tested with deterministic synthetic IF minutes."""
from datetime import datetime
import unittest

from futures_app.regime_signals import latest_signal, prepare_signals
from futures_app.strategy import CHINA


START = datetime(2026, 12, 7, 9, 30, tzinfo=CHINA).timestamp()


def bar(i, price, width=0.1):
    day, minute = divmod(i, 240)
    stamp = START + (day + 2 * (day // 5)) * 86400 + (minute + (90 if minute >= 120 else 0)) * 60
    return dict(datetime=stamp, open=price, high=price + width, low=price - width,
                close=price, volume=1)


def ramp(length, sign=1):
    return [bar(i, 4000 + i * sign * 0.2) for i in range(length)]


def pullback(sign):
    bars = ramp(981, sign)
    # Last 16 closed 15m moves are five against and eleven with the trend.
    for k in range(17):
        i = 734 + 15 * k
        level = 176 - 3 * min(k, 5) + 3 * max(k - 5, 0)
        bars[i] = bar(i, 4000 + sign * level)
    for i, level in enumerate([193.7, 193.4, 193, 192.7, 193], 975):
        bars[i] = bar(i, 4000 + sign * level)
    return bars


class RegimeSignalsTests(unittest.TestCase):
    def test_ready_requires_thirty_complete_half_hours_and_new_session_data(self):
        signals = prepare_signals(ramp(1090))
        self.assertEqual(next(i for i, s in enumerate(signals) if s.ready), 900)
        for i in (960, 1080):  # New day and first minute after the lunch break.
            self.assertTrue(all(s.regime == "cold" for s in signals[i:i + 5]))
            self.assertTrue(signals[i + 5].ready)
        self.assertFalse(prepare_signals([]))

    def test_no_current_bar_or_later_bar_affects_a_signal(self):
        bars = ramp(1001)
        expected = prepare_signals(bars[:981])[-1]
        for i in range(980, len(bars)):
            bars[i] = bar(i, 3000 + i % 2 * 2000)
        self.assertEqual(prepare_signals(bars)[980], expected)
        self.assertEqual(latest_signal(bars, bars[980]["datetime"] + 59.9), expected)

    def test_full_history_and_short_rolling_iso_feed_agree_for_all_sensitivities(self):
        bars = ramp(1530)
        feed = [{**b, "datetime": datetime.fromtimestamp(b["datetime"], CHINA).isoformat()}
                for b in bars]
        for sensitivity in (0.9, 1.0, 1.1):
            history = prepare_signals(bars, sensitivity=sensitivity)
            for i in (1219, 1220, 1319, 1320, 1325, 1330, 1441, 1445, 1485, 1528):
                actual = latest_signal(feed[i - 1199:i + 1], bars[i]["datetime"] + 3,
                                       sensitivity=sensitivity)
                self.assertEqual(actual, history[i])

    def test_missing_incomplete_or_stale_minutes_cannot_trigger(self):
        bars = ramp(981)
        at = bars[-1]["datetime"]
        self.assertTrue(latest_signal(bars, at).ready)
        self.assertFalse(latest_signal(bars[:-2], at).ready)
        self.assertFalse(latest_signal(bars[:901] + bars[902:], at).ready)
        bars[-2]["completed"] = False
        self.assertFalse(latest_signal(bars, at).ready)
        self.assertFalse(prepare_signals(bars)[-1].ready)
        self.assertFalse(latest_signal([], at).ready)

    def test_breakout_requires_new_close_and_opposite_channel_exits(self):
        for sign in (1, -1):
            signals = prepare_signals(ramp(982, sign))
            event, later = signals[-2:]
            self.assertEqual(event.regime, "strong_up" if sign == 1 else "strong_down")
            entry = event.entries["breakout"]
            self.assertEqual(entry.direction, sign)
            self.assertAlmostEqual(entry.distance, 2.2)
            self.assertEqual(entry.reward, 3)
            self.assertEqual(event.entries["switch"], entry)
            self.assertEqual(event.exits["breakout"], -sign)
            self.assertNotIn("breakout", later.entries)
            self.assertEqual(later.exits["breakout"], 0)

    def test_elder_trend_force_and_one_minute_trigger_in_both_directions(self):
        for sign in (1, -1):
            bars = pullback(sign)
            signal = prepare_signals(bars)[-1]
            self.assertEqual(signal.regime, "up" if sign == 1 else "down")
            entry = signal.entries["elder"]
            self.assertEqual((entry.direction, entry.reward), (sign, 2.5))
            self.assertEqual(signal.entries["switch"], entry)
            self.assertEqual(signal.exits["elder"], -sign)
            bars[979] = bar(979, bars[978]["close"])
            self.assertNotIn("elder", prepare_signals(bars)[-1].entries)
            bars = pullback(sign)
            bars[979] = bar(979, 4000 + sign * 196)
            self.assertNotIn("elder", prepare_signals(bars)[-1].entries)

    def test_bollinger_reentry_sets_frozen_middle_band_and_is_not_replayed(self):
        for sign in (1, -1):
            bars = [bar(i, 4000 + sign * ((i // 15) % 2), 5) for i in range(987)]
            bars[979] = bar(979, 4000 - sign * 20, 5)
            bars[984] = bar(984, 4000 - sign * 3, 5)
            signal, following = prepare_signals(bars)[-2:]
            self.assertEqual(signal.regime, "range")
            entry = signal.entries["range"]
            self.assertEqual(entry.direction, sign)
            self.assertAlmostEqual(entry.target, sum(b["close"] for b in bars[889:985:5]) / 20)
            self.assertGreater(entry.distance, 0)
            self.assertGreater(entry.reward, 0)
            self.assertEqual(signal.entries["switch"], entry)
            self.assertNotIn("range", following.entries)

    def test_zero_path_transition_and_shock_only_suppress_the_switch(self):
        still = prepare_signals([bar(i, 4000) for i in range(981)])[-1]
        self.assertEqual(still.regime, "transition")
        self.assertNotIn("switch", still.entries)
        bars = ramp(981)
        bars[979]["high"] += 20
        signal = prepare_signals(bars)[-1]
        self.assertEqual(signal.regime, "shock")
        self.assertIn("breakout", signal.entries)
        self.assertNotIn("switch", signal.entries)

    def test_neighbor_breakout_cannot_change_underlying_switch_rules(self):
        bars = ramp(981)
        bars[880]["high"] = 4220  # Within the last 20 but outside the last 18.
        self.assertNotIn("breakout", prepare_signals(bars)[-1].entries)
        neighbor = prepare_signals(bars, sensitivity=0.9)[-1]
        self.assertIn("breakout", neighbor.entries)
        self.assertNotIn("switch", neighbor.entries)
        self.assertEqual(neighbor.switch_regime, "strong_up")

    def test_switch_thresholds_are_varied_independently(self):
        bars = ramp(981)
        # Four falling changes and twelve rising ones give efficiency 0.5.
        for k in range(17):
            i = 734 + 15 * k
            bars[i] = bar(i, 4000 + 170 - 3 * min(k, 4) + 3 * max(k - 4, 0))
        base = prepare_signals(bars)[-1]
        neighbor = prepare_signals(bars, sensitivity=0.9)[-1]
        self.assertEqual(base.regime, "up")
        self.assertEqual(neighbor.regime, "up")
        self.assertEqual(neighbor.switch_regime, "strong_up")
        self.assertEqual(neighbor.entries["switch"], base.entries["breakout"])
        self.assertEqual(neighbor.switch_exits, base.exits)


if __name__ == "__main__":
    unittest.main()
