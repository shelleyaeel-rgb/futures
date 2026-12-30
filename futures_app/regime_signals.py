"""IF intraday signals shared by the replay and forward trial.

The one-minute bar with timestamp t is only readable from t + 60 onwards.
Both paths use the same clock and finite windows so a rolling feed of 1,200
minutes and a long replay have identical EMA seeds. Feed one contract at a
time. A missing minute within a session invalidates the warm-up.
"""
from __future__ import annotations

from math import sqrt
from typing import NamedTuple

from .strategy import closed_bars, timestamp


class Entry(NamedTuple):
    direction: int
    distance: float
    reward: float
    target: float | None
    rule: str


class Signal(NamedTuple):
    regime: str
    entries: dict[str, Entry]
    exits: dict[str, int]
    ready: bool
    switch_regime: str
    switch_exits: dict[str, int]


class _Five(NamedTuple):
    end: float
    high: float
    low: float
    close: float
    volume: float


def _cold():
    return Signal("cold", {}, {}, False, "cold", {})


def _minute(t):
    return (int(t // 60) + 480) % 1440


def _session(t):
    m = _minute(t)
    return 570 <= m < 690 or 780 <= m < 900


def _break(previous, current):
    before, after = _minute(previous), _minute(current)
    return ((before == 689 and after == 780 and current - previous == 91 * 60)
            or (before == 899 and after == 570 and current > previous))


def _ema(values, period):
    """First period SMA seed, then EMA with alpha = 2 / (period + 1)."""
    result = sum(values[:period]) / period
    alpha = 2.0 / (period + 1)
    for value in values[period:]:
        result += alpha * (value - result)
    return result


def _slope(closes, period):
    # Compare consecutive EMA values within the same 30-bar seed window.
    delta = closes[-1] - _ema(closes[:-1], period)
    return 1 if delta > 1e-9 else -1 if delta < -1e-9 else 0


def _regime(closes, shock, sensitivity):
    if shock:
        return "shock"
    move = closes[-1] - closes[0]
    path = sum(abs(a - b) for a, b in zip(closes, closes[1:]))
    if not path:
        return "transition"
    efficiency = abs(move) / path
    if efficiency >= 0.55 * sensitivity:
        return "strong_up" if move > 0 else "strong_down"
    if efficiency >= 0.30 * sensitivity:
        return "up" if move > 0 else "down"
    if efficiency <= 0.20 * sensitivity:
        return "range"
    return "transition"


def _channel(five, length):
    """The close being tested is excluded from both channel boundaries."""
    prior = five[-length - 1:-1]
    if five[-1].close > max(b.high for b in prior):
        return 1
    if five[-1].close < min(b.low for b in prior):
        return -1
    return 0


def _bands(values):
    mid = sum(values) / len(values)
    sigma = sqrt(sum((v - mid) ** 2 for v in values) / len(values))
    return mid, sigma


def _range_entry(five, distance, width):
    previous, current = five[-2:]
    if previous.end + 300 != current.end or distance <= 0:
        return None
    values = [b.close for b in five[-21:]]
    before, prev_sigma = _bands(values[:-1])
    mid, sigma = _bands(values[1:])
    if abs(current.close - mid) > width * sigma:
        return None
    # The signal's middle band is frozen, not recomputed after the fill.
    if previous.close < before - width * prev_sigma and current.close < mid:
        direction = 1
    elif previous.close > before + width * prev_sigma and current.close > mid:
        direction = -1
    else:
        return None
    return Entry(direction, distance, abs(mid - current.close) / distance, mid, "range")


def _five_setup(five, fifteen, thirty, sensitivity):
    """Calculate once at a five-minute close. One-minute triggers are separate."""
    moves = [(b.close - a.close) * b.volume for a, b in zip(five[-21:-1], five[-20:])]
    force = _ema(moves, 2)
    tr = [max(b.high, a.close) - min(b.low, a.close) for a, b in zip(five[-22:-1], five[-21:])]
    atr14 = sum(tr[-14:]) / 14
    atr20 = sum(tr[-20:]) / 20
    shock = tr[-1] > 2.5 * sum(tr[:-1]) / 20
    regime = _regime(fifteen, shock, 1)
    switch_regime = _regime(fifteen, shock, sensitivity)
    channel_exit = -_channel(five, 10)

    def rules(scale):
        direction = _channel(five, round(20 * scale))
        slope = _slope(thirty, round(13 * scale))
        entries = {}
        if direction and atr20 > 0:
            entries["breakout"] = Entry(direction, 2 * atr20, 3, None, "breakout")
        reversal = _range_entry(five, atr14, 2 * scale)
        if reversal:
            entries["range"] = reversal
        elder = None
        if slope * force < 0 and atr14 > 0:
            elder = Entry(slope, 1.5 * atr14, 2.5, None, "elder")
        return entries, elder, {"breakout": channel_exit, "elder": -slope, "range": 0}

    base = rules(1)
    individual = base if sensitivity == 1 else rules(sensitivity)
    return regime, switch_regime, individual, base


def _trigger(setup, five_closed, one_break):
    entries, elder, exits = setup
    out = entries.copy() if five_closed else {}
    if elder and elder.direction == one_break:
        out["elder"] = elder
    return out, exits


def _switch(regime, entries):
    if regime == "range":
        return entries.get("range")
    if regime in ("strong_up", "strong_down", "up", "down"):
        entry = entries.get("breakout" if regime.startswith("strong") else "elder")
        if entry and entry.direction == (1 if regime.endswith("up") else -1):
            return entry
    return None


class _Window:
    """Aligned 5m OHLCV and completed 15m/30m closes for one contract."""
    def __init__(self, sensitivity):
        if sensitivity not in (0.9, 1.0, 1.1):
            raise ValueError("不支持的日内策略邻参。")
        self.sensitivity = sensitivity
        self.one, self.five, self.fifteen, self.thirty = [], [], [], []
        self.setup = None

    def add(self, bar):
        t = bar["datetime"]
        if not _session(t) or t % 60 or bar.get("completed") is False or bar.get("complete") is False:
            return
        if self.one:
            previous = self.one[-1]["datetime"]
            if previous + 60 != t and not _break(previous, t):
                self.__init__(self.sensitivity)
        self.one.append(bar)
        del self.one[:-5]
        end = t + 60
        if end % 300 or len(self.one) < 5 or self.one[0]["datetime"] != end - 300:
            return
        closes = bar["close"]
        self.five.append(_Five(end, max(b["high"] for b in self.one), min(b["low"] for b in self.one),
                               closes, sum(b.get("volume", 0) for b in self.one)))
        del self.five[:-23]
        if end % 900 == 0 and len(self.five) >= 3 and self.five[-3].end == end - 600:
            self.fifteen.append(closes)
            del self.fifteen[:-17]
        if end % 1800 == 0 and len(self.five) >= 6 and self.five[-6].end == end - 1500:
            self.thirty.append(closes)
            del self.thirty[:-30]
        self.setup = None

    def signal(self, at):
        if (len(self.thirty) < 30 or not _session(at) or self.one[-1]["datetime"] + 60 != at
                or not 0 <= at - self.five[-1].end < 300):
            return _cold()
        if self.setup is None:
            self.setup = _five_setup(self.five, self.fifteen, self.thirty, self.sensitivity)
        regime, switch_regime, individual, base = self.setup
        fresh = at == self.five[-1].end
        previous, current = self.one[-2:]
        one_break = (1 if current["close"] > previous["high"] else
                     -1 if current["close"] < previous["low"] else 0)
        entries, exits = _trigger(individual, fresh, one_break)
        switch_entries, switch_exits = _trigger(base, fresh, one_break)
        if not fresh:
            # Do not replay an old five-minute channel exit on a later entry.
            exits = {**exits, "breakout": 0}
            switch_exits = {**switch_exits, "breakout": 0}
        selected = _switch(switch_regime, switch_entries)
        if selected:
            entries["switch"] = selected
        return Signal(regime, entries, exits, True, switch_regime, switch_exits)


def prepare_signals(bars: list[dict], *, sensitivity=1.0) -> list[Signal]:
    """Aligned with each input open. Input is sorted, cleaned one-minute bars."""
    window = _Window(sensitivity)
    output = []
    for bar in bars:
        output.append(window.signal(bar["datetime"]))
        window.add(bar)
    return output


def latest_signal(bars: list[dict], at, *, sensitivity=1.0, since=None) -> Signal:
    """Raw feed bars may contain ISO timestamps or an unfinished last minute."""
    stamp = timestamp(at)
    if stamp is None:
        return _cold()
    decision_at = stamp // 60 * 60
    rows = closed_bars(bars, 60, stamp)
    if since is not None:
        rows = [row for row in rows if row["datetime"] >= since]
    if not rows or rows[-1]["datetime"] + 60 != decision_at:
        return _cold()
    window = _Window(sensitivity)
    for row in rows[-1200:]:
        window.add(row)
    return window.signal(decision_at)
