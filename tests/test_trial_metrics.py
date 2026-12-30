from copy import deepcopy
import json
import unittest

from futures_app.trial_metrics import evaluate, summarize


def book(rows):
    return {"days": [day for day, *_ in rows], "max_drawdown": 1234.56, "position": None,
            "trades": [{"day": day, "net": net, "fees": fees, "gross": net + fees}
                       for day, net, fees in rows]}


class TrialSummaryTests(unittest.TestCase):
    def test_round_trip_costs_and_best_close_day(self):
        source = book([("2026-12-01", 1200, 350), ("2026-12-01", -1100, 150),
                       ("2026-12-02", 600, 500.01), ("2026-12-03", 0, 210)])
        source.update(net_pnl=5000, position={"side": "long"})
        source["days"].append("2026-12-04")  # observed day, no signals
        original = deepcopy(source)
        stats = summarize(source)
        self.assertEqual(source, original)
        self.assertEqual((stats["days"], stats["trades"], stats["wins"], stats["losses"]), (4, 4, 2, 1))
        self.assertEqual((stats["net"], stats["gross"], stats["fees"]), (700, 1910.01, 1210.01))
        self.assertEqual((stats["win_rate"], stats["avg_win"], stats["avg_loss"]), (.5, 900, 1100))
        self.assertEqual(stats["expectancy"], 175)
        self.assertAlmostEqual(stats["profit_factor"], 1800 / 1100)
        self.assertEqual(stats["max_drawdown"], 1234.56)
        self.assertTrue(stats["open"])
        self.assertEqual(stats["stress_net"], -385.01)  # 700 - 605.01 - 4 * 120
        self.assertEqual((stats["best_day"], stats["without_best"]), ("2026-12-02", 100))

    def test_empty_all_win_and_all_loss_books_are_json_safe(self):
        empty = summarize(book([]))
        self.assertEqual(empty["net"], 0)
        self.assertIsNone(empty["win_rate"])
        self.assertIsNone(empty["expectancy"])
        win = summarize(book([("2026-12-01", 120.01, .02)]))
        self.assertIsNone(win["profit_factor"])
        self.assertEqual(win["stress_net"], 0)
        self.assertEqual(win["without_best"], 0)
        loss = summarize(book([("2026-12-01", -100, 50)]))
        self.assertEqual(loss["profit_factor"], 0)
        self.assertIsNone(loss["best_day"])
        self.assertEqual(loss["without_best"], -100)
        json.dumps([empty, win, loss], allow_nan=False)

    def test_rejects_unknown_costs_instead_of_assuming_zero(self):
        source = book([("2026-12-01", 500, 50)])
        source["trades"][0]["fees"] = float("nan")
        with self.assertRaises(ValueError):
            summarize(source)


class TrialEvaluationTests(unittest.TestCase):
    def setUp(self):
        # Non-binding metrics are deliberately not required on train/history.
        sample = summarize(book([("2026-12-01", 12000, 700), ("2026-12-01", -10000, 700),
                                 ("2026-12-02", 12000, 700), ("2026-12-02", -10000, 700)]))
        self.candidate = {"train": {"trades": 292}, "validation": dict(sample),
                          "test": dict(sample), "history": {"trades": 300},
                          "forward": dict(sample, trades=50, days=60)}
        self.base = {key: dict(stats, net=3999.99) for key, stats in self.candidate.items()}
        self.neighbors = [dict(sample, net=2000), dict(sample, net=3000)]

    def statuses(self):
        return {row["label"]: row["status"] for row in evaluate(self.candidate, self.base, self.neighbors)}

    def test_all_thresholds_and_exact_equalities(self):
        self.assertEqual(set(self.statuses().values()), {"pass"})
        self.base["validation"]["net"] = 4000
        self.assertEqual(self.statuses()["选参段对比"], "fail")

    def test_incomplete_samples_are_pending(self):
        self.assertEqual({row["status"] for row in evaluate({}, {}, [])}, {"pending"})
        self.candidate["history"]["trades"] = 299
        self.assertEqual(self.statuses()["历史样本"], "pending")
        for days, trades in ((59, 50), (60, 49)):
            self.candidate["forward"].update(days=days, trades=trades)
            self.assertEqual(self.statuses()["并行模拟样本"], "pending")
            self.assertEqual(self.statuses()["并行模拟净利润"], "pending")

    def test_missing_control_and_unclosed_positions_cannot_pass(self):
        self.base["test"] = summarize(book([]))
        self.assertEqual(self.statuses()["独立检验对比"], "pending")
        self.assertEqual(self.statuses()["独立检验最大回撤"], "pending")
        self.candidate["validation"] = summarize(book([]))
        self.assertEqual(self.statuses()["选参段净利润"], "pending")
        self.candidate["forward"]["open"] = True
        self.assertEqual(self.statuses()["持仓检查"], "pending")
        self.assertEqual(self.statuses()["并行模拟净利润"], "pending")

    def test_neighbor_must_be_positive_and_retain_half_profit_on_both_sides(self):
        self.neighbors[1]["net"] = 1999.99
        self.assertEqual(self.statuses()["相邻参数稳健性"], "fail")
        self.neighbors.pop()
        self.assertEqual(self.statuses()["相邻参数稳健性"], "pending")

    def test_holdout_and_forward_each_require_all_gates(self):
        for phase, label in (("test", "独立检验"), ("forward", "并行模拟")):
            self.candidate[phase].update(net=0, profit_factor=1.199999, max_drawdown=1234.57,
                                         stress_net=0, without_best=0)
            checks = self.statuses()
            for suffix in ("净利润", "对比", "盈利因子", "最大回撤", "成本压力", "剔除最佳日"):
                self.assertEqual(checks[label + suffix], "fail")

    def test_infinite_factor_requires_positive_profits(self):
        key = "独立检验盈利因子"
        for net, expected in ((1, "pass"), (0, "fail")):
            self.candidate["test"] = summarize(book([("2026-12-01", net, 5)]))
            self.assertEqual(self.statuses()[key], expected)
        self.candidate["test"] = summarize(book([]))
        self.assertEqual(self.statuses()[key], "pending")
