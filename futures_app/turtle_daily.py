"""Historical IF controls for the two daily Turtle breakout systems.

Use prior complete sessions of the same contract. S1 follows the last 20-day
breakout in either direction, including skipped ones, on a separate price-only
path. A profitable 10-day channel exit makes the next signal wait for the
55-day failsafe. The failsafe still belongs to S1. S2 always uses 55/20.

IF adaptations: at most one contract, no pyramiding or portfolio allocation,
the project's fees, margin and hard loss limits. Minute OHLC approximates
touches. An intraminute entry followed by a possible stop assumes the adverse
order. A segment ends flat at the last bar close, with spread and slippage.
"""
from __future__ import annotations

from datetime import datetime
from math import ceil
from typing import NamedTuple

from .strategy import CHINA
from .trial_engine import (_MULT, _TICK, _begin_day, _exit, _fee, _fill, _history_tick,
                           _mark, _rules, new_book)


class _Breakout(NamedTuple):
    direction: int
    entry: float
    stop: float
    skipped: bool


def _channel(sessions, length):
    if len(sessions) < length:
        return None
    recent = sessions[-length:]
    return (round(max(high for high, low in recent) + _TICK, 8),
            round(min(low for high, low in recent) - _TICK, 8))


def _trigger(row, levels, seen, book):
    """Count a channel touch at most once per side per session."""
    upper, lower = levels
    up, down = row["high"] >= upper, row["low"] <= lower
    if not up and not down:
        return None
    if up and down and lower < row["open"] < upper:
        if not seen and book is not None:
            book["ambiguous"] += 1
        seen.update((1, -1))
        return None
    direction = 1 if up and row["open"] > lower else -1
    if direction in seen:
        return None
    seen.add(direction)
    return direction, max(row["open"], upper) if direction == 1 else min(row["open"], lower)


def _hit(row, direction, stop, channel, entered=False):
    """A gap exits at the less favorable opening. Never reuse a pre-entry open."""
    if direction == 1:
        barrier = max(stop, channel[1])
        if row["low"] > barrier:
            return None
        price = barrier if entered else min(row["open"], barrier)
    else:
        barrier = min(stop, channel[0])
        if row["high"] < barrier:
            return None
        price = barrier if entered else max(row["open"], barrier)
    return price, "stop_loss" if barrier == stop else "channel"


def _tick(row, day, price, offset=0):
    at = row["datetime"]
    minute = int(at // 60 + 8 * 60) % 1440
    return _history_tick(at + offset, day, minute, price)


def _enter(book, row, day, direction, reference, n, distance, rules, kind):
    book["signals"] += 1
    if kind == "failsafe":
        book["failsafe"] += 1
    tick = _tick(row, day, reference)
    entry = _fill(tick, direction == 1, rules)
    if entry is None:
        book["invalid_price"] += 1
        return
    stop = round(entry - direction * distance, 8)
    # Same adverse stop allowance as the IF broker: full spread plus slip.
    stop_fill = round(stop - direction * (2 * _TICK + rules.slip), 8)
    if stop_fill <= 0:
        book["invalid_price"] += 1
        return
    fee = _fee(entry, rules.rates[0], rules.commission)
    risk = round(abs(entry - stop_fill) * _MULT + fee +
                 _fee(stop_fill, max(rules.rates[1:]), rules.commission), 2)
    if book["min_risk"] is None or risk < book["min_risk"]:
        book["min_risk"] = risk
    equity = rules.balance + book["realized_net"]
    after = round(book["realized_net"] - fee + direction * (reference - entry) * _MULT, 2)
    if risk > min(rules.trade_limit, equity * .005):
        book["risk_rejected"] += 1
    elif book["blocked"] or round(after - book["day_start"], 2) <= -rules.loss_limit:
        book["daily_rejected"] += 1
    elif rules.balance + after < reference * _MULT * rules.margin:
        book["margin_rejected"] += 1
    elif n * _MULT > equity * .01:
        book["unit_rejected"] += 1
    else:
        book["position"] = {
            "symbol": None, "side": "long" if direction == 1 else "short", "direction": direction,
            "entry_price": entry, "entry_fee": fee, "planned_risk": risk, "stop_loss": stop,
            "opened_at": tick.at, "opened_day": day, "entry_kind": kind, "n": n,
        }
        _mark(book, reference, rules)


def _close(book, tick, rules, reason):
    pos = book["position"]
    if not _exit(book, tick, rules, reason):
        raise ValueError("日线对照无法按历史盘口退出")
    book["trades"][-1].update(entry_kind=pos["entry_kind"], n=pos["n"], stop_loss=pos["stop_loss"])


def _protect(book, row, day, channel, rules, entered=False):
    pos = book["position"]
    if not entered:
        _mark(book, row["open"], rules)
        if rules.balance + book["net_pnl"] < row["open"] * _MULT * rules.margin:
            _close(book, _tick(row, day, row["open"]), rules, "margin")
            return
    hit = _hit(row, pos["direction"], pos["stop_loss"], channel, entered)
    if hit:
        price, reason = hit
        offset = 0 if not entered and price == row["open"] else 59.999
        _close(book, _tick(row, day, price, offset), rules, reason)
        return
    _mark(book, row["close"], rules)
    if rules.balance + book["net_pnl"] < row["close"] * _MULT * rules.margin:
        _close(book, _tick(row, day, row["close"], 59.999), rules, "margin")


def run_daily(bars, config, *, start=0, end=None, system=1, book=None):
    """Replay [start, end) on a cleaned, single-contract IF minute series.

    Each session has 240 bars. Earlier sessions warm the channels, N and S1
    breakout filter, never the account. Carry only a flat book between calls.
    """
    end = len(bars) if end is None else end
    if system not in (1, 2) or not 0 <= start <= end <= len(bars) or start % 240 or end % 240:
        raise ValueError("海龟日线对照需选系统1或2，并按完整交易日切分")
    if book is None:
        book = new_book()
    if book["position"] is not None:
        raise ValueError("更换合约前必须先平仓")
    for key in ("signals", "risk_rejected", "ready_days", "filtered", "failsafe", "ambiguous",
                "invalid_price", "margin_rejected", "daily_rejected", "unit_rejected"):
        book.setdefault(key, 0)
    book.setdefault("min_risk", None)
    rules = _rules(config)
    rules = rules._replace(trade_limit=min(rules.trade_limit, 5000), loss_limit=min(rules.loss_limit, 20000))
    sessions = []
    n = total_tr = 0.0
    previous_close = None
    shadow = None
    last_won = False
    for index in range(0, end, 240):
        rows = bars[index:index + 240]
        day = datetime.fromtimestamp(rows[0]["datetime"], CHINA).date().isoformat()
        active = index >= start
        if active:
            _begin_day(book, _tick(rows[0], day, rows[0]["open"]))
        entry = _channel(sessions, 20 if system == 1 else 55)
        if entry and n > 0 and (active or system == 1):
            if active:
                book["ready_days"] += 1
            exit_band = _channel(sessions, 10 if system == 1 else 20)
            insurance = _channel(sessions, 55) if system == 1 else None
            distance = ceil(2 * n / _TICK - 1e-8) * _TICK
            seen, insured = set(), set()
            for row in rows:
                held = book["position"] is not None
                if held:
                    _protect(book, row, day, exit_band, rules)
                if shadow:
                    hit = _hit(row, shadow.direction, shadow.stop, exit_band)
                    if hit:
                        last_won = (hit[0] - shadow.entry) * shadow.direction > 0
                        shadow = None
                        continue
                if held:
                    continue
                signal = None
                kind = "breakout"
                new_breakout = shadow is None
                if new_breakout:
                    signal = _trigger(row, entry, seen, book if active else None)
                    if signal and system == 1:
                        direction, price = signal
                        shadow = _Breakout(direction, price, round(price - direction * distance, 8), last_won)
                        if last_won:
                            if active:
                                book["filtered"] += 1
                            signal = None
                if shadow and shadow.skipped and insurance:
                    signal = _trigger(row, insurance, insured, book if active else None)
                    kind = "failsafe"
                if active and signal:
                    _enter(book, row, day, *signal, n, distance, rules, kind)
                    if book["position"]:
                        _protect(book, row, day, exit_band, rules, entered=True)
                if new_breakout and shadow and _hit(row, shadow.direction, shadow.stop, exit_band, entered=True):
                    last_won, shadow = False, None

        # The current day's high, low and close are unavailable for today's signals.
        high = max(row["high"] for row in rows)
        low = min(row["low"] for row in rows)
        tr = high - low if previous_close is None else max(high, previous_close) - min(low, previous_close)
        sessions.append((high, low))
        if len(sessions) <= 20:
            total_tr += tr
            n = total_tr / 20
        else:
            n = (19 * n + tr) / 20
        previous_close = rows[-1]["close"]
    if book["position"]:
        _close(book, _tick(rows[-1], day, rows[-1]["close"], 60), rules, "end")
    return book
