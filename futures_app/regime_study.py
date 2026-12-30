"""IF market-regime research. All accounts, including the v2 control, are isolated."""
from __future__ import annotations

from collections import defaultdict
import hashlib
import json
from pathlib import Path

from .common import ROOT, iso_now
from .regime_signals import prepare_signals
from .trial_engine import (_exit, _finish_bar, _history_tick, _rules, _step,
                           new_book, prepare_history, run_history)
from .trial_history import _input, _periods, _save, fingerprint
from .trial_metrics import summarize
from .trial_specs import SPECS
from .turtle_daily import run_daily


REPORT = "if-regime-report.json"
FILLS = "if-regime-fills.json.gz"
VERSION = "if-regimes-v1"
INTRADAY = (
    dict(id="breakout", name="海龟 · 日内突破", neighbors=("18 根", "22 根"),
         description="5 分钟收盘突破此前 20 根高低点。止损距离为 20 根平均真实波幅的 2 倍，目标为止损距离的 3 倍。反向突破前 10 根时退出。"),
    dict(id="elder", name="埃尔德 · 顺势回调", neighbors=("EMA 12", "EMA 14"),
         description="30 分钟 EMA13 斜率定方向，5 分钟力度指数反向，1 分钟收盘顺势突破前一根。止损距离为 5 分钟 ATR14 的 1.5 倍，目标为止损距离的 2.5 倍。趋势反向退出。"),
    dict(id="range", name="区间回归 · 自设对照", neighbors=("1.8 倍", "2.2 倍"),
         description="5 分钟收盘从 20 根、2 倍标准差布林带外回到带内，反向交易至信号时的中轨。止损距离为 5 分钟 ATR14。单独回测时不筛行情。"),
    dict(id="switch", name="按行情切换", neighbors=("分界 × 0.9", "分界 × 1.1"),
         description="强趋势只做同向突破，普通趋势只做同向回调，震荡只做区间回归。过渡、冲击和预热时不开仓。持仓沿用入场规则，行情改变不换止损或目标。"),
)
DAILY = (
    dict(id="daily1", name="海龟日线 · 系统 1", system=1,
         description="20 日突破，10 日反向通道退出。跟踪上次突破，若盈利则跳过下一次，保留 55 日保险突破。止损 2N，限一手，不加仓。"),
    dict(id="daily2", name="海龟日线 · 系统 2", system=2,
         description="55 日突破，20 日反向通道退出，不过滤上次赢家。止损 2N，限一手，不加仓。换月后重新累计同合约日线。"),
)
FORWARD = (SPECS[0], *INTRADAY)
FLAT = {"kind": "flat", "value": 14 * 60 + 55}


def signature(config):
    return hashlib.sha256((VERSION + fingerprint(config)).encode()).hexdigest()


def study_book():
    return dict(new_book(), signals=0, risk_rejected=0, ratio_rejected=0,
                min_risk=None, ready_days=0, filtered=0)


def study_rules(config):
    rules = _rules(config)
    return rules._replace(trade_limit=min(rules.trade_limit, 5000), loss_limit=min(rules.loss_limit, 20000))


def advance(book, key, tick, signal, rules, allow_entry):
    """One decision per minute. Every intermediate quote still runs protection."""
    pos = book["position"]
    entry, direction = None, 0
    if signal and signal.ready:
        if book.get("ready_day") != tick.day:
            book["ready_day"] = tick.day
            book["ready_days"] += 1
        if pos:
            exits = signal.switch_exits if key == "switch" else signal.exits
            if exits.get(pos["rule"]) == pos["direction"]:
                direction = -pos["direction"]
        elif allow_entry:
            entry = signal.entries.get(key)
            if entry:
                book["signals"] += 1
                direction = entry.direction
    _step(book, tick, FLAT, rules, direction, 0, allow_entry, entry=entry)
    if entry and book["position"]:
        pos = book["position"]
        pos.update(regime=signal.switch_regime if key == "switch" else signal.regime,
                   rule=entry.rule, initial_stop=pos["stop_loss"], target=pos["take_profit"])


def run_intraday(book, key, frames, signals, rules, symbol):
    if book["position"] or len(frames) != len(signals):
        raise ValueError("日内回测需要空仓起跑，信号与行情必须逐分钟对应。")
    for frame, signal in zip(frames, signals):
        advance(book, key, frame.tick, signal, rules, True)
        if book["position"]:
            book["position"]["symbol"] = symbol
            _finish_bar(book, frame, FLAT, rules)
    if book["position"]:
        tick = frame.tick
        _exit(book, _history_tick(tick.at + 60, tick.day, tick.minute, frame.close), rules, "end")


def _mean_r(trades):
    return sum(t["net"] / t["planned_risk"] for t in trades) / len(trades) if trades else None


def _groups(trades, field):
    groups = defaultdict(list)
    for trade in trades:
        groups[trade[field]].append(trade)
    result = {}
    for name, rows in groups.items():
        net = sum(round(row["net"] * 100) for row in rows) / 100
        result[name] = dict(trades=len(rows), wins=sum(t["net"] > 0 for t in rows),
                            net=net, mean_r=_mean_r(rows), expectancy=net / len(rows))
    return result


def metrics(book, key):
    trades = book["trades"]
    counts = {k: book[k] for k in ("signals", "risk_rejected", "ratio_rejected", "min_risk",
              "ready_days", "filtered", "failsafe", "daily_rejected", "margin_rejected",
              "unit_rejected", "ambiguous", "invalid_price") if k in book}
    if key == "base":
        counts.clear()
    elif not key.startswith("daily"):
        counts["other_rejected"] = (counts["signals"] - counts["risk_rejected"] -
                                    counts["ratio_rejected"] - len(trades) - int(bool(book["position"])))
    return dict(summarize(book), **counts, mean_r=_mean_r(trades),
                by_regime=_groups(trades, "regime"), by_rule=_groups(trades, "rule"))


def _replay(days, fixed, config):
    segments, source, ranges = _periods(days, fixed)
    specs = (*FORWARD, *DAILY)
    books = {s["id"]: {k: study_book() for k in ranges} for s in specs}
    adjacent = {s["id"]: [study_book(), study_book()] for s in INTRADAY}
    rules = study_rules(config)
    offset = 0
    for symbol, bars in segments:
        frames = prepare_history(bars)
        signals = prepare_signals(bars)
        labels = {frame.tick.at: signal.regime for frame, signal in zip(frames, signals)}
        for phase, (a, b) in ranges.items():
            start, end = max(0, 240 * a - offset), min(len(bars), 240 * b - offset)
            if start >= end:
                continue
            sample, decisions = frames[start:end], signals[start:end]
            for spec in (SPECS[0], *DAILY):
                key = spec["id"]
                book = books[key][phase]
                before = len(book["trades"])
                if key == "base":
                    run_history(sample, spec, config, book=book)
                else:
                    run_daily(bars, config, start=start, end=end, system=spec["system"], book=book)
                for trade in book["trades"][before:]:
                    trade.update(symbol=symbol, rule=key, regime=labels[trade["opened_at"]])
            for key in adjacent:
                run_intraday(books[key][phase], key, sample, decisions, rules, symbol)
            if phase == "validation":
                for index, scale in enumerate((0.9, 1.1)):
                    nearby = prepare_signals(bars[:end], sensitivity=scale)[start:]
                    for key, pair in adjacent.items():
                        run_intraday(pair[index], key, sample, nearby, rules, symbol)
        offset += len(bars)
    results, fills = {}, {}
    for spec in specs:
        key = spec["id"]
        stages = books[key]
        results[key] = {
            "stages": {name: metrics(book, key) for name, book in stages.items()},
            "neighbors": [dict(summarize(other), name=name) for name, other in
                          zip(spec.get("neighbors", ()), adjacent.get(key, ()))],
        }
        fills[key] = {name: book["trades"] for name, book in stages.items()}
    return dict(signature=signature(config), source=source, results=results, as_of=iso_now()), fills


def replay(directory: Path, config: dict):
    report, fills = _replay(*_input(directory), config)
    return _save(directory, REPORT, FILLS, report, fills)


if __name__ == "__main__":
    result = replay(ROOT / "data", json.loads((ROOT / "config.json").read_text(encoding="utf8")))
    print(json.dumps(result["source"], ensure_ascii=False))
    for key, values in result["results"].items():
        print(key, {name: (row["trades"], row["net"]) for name, row in values["stages"].items()})
