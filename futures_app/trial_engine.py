"""Isolated IF v2 trial books. No I/O, delegation to a broker, or changes to live rules.

Bars are stamped at their start. Historical signals only see earlier, closed
bars. The historical spread is two ticks; bid and ask are one tick either
side of the reference. Quotes for forward trials use the actual book instead.
"""
from __future__ import annotations

from datetime import datetime
from decimal import Decimal, ROUND_CEILING
from functools import lru_cache
from math import ceil, floor
from typing import NamedTuple

from .strategy import (CHINA, _atr, _mean, aggregate_five_minute, base_strategy_v2,
                       build_context, finite_number, protection_prices, timestamp)


_BASE = base_strategy_v2()
_PARAMS = _BASE["parameters"]
_EXEC = _BASE["execution"]
_TICK = 0.2
_MULT = 300


def new_book() -> dict:
    """One independent, JSON-safe ledger per variant and test period."""
    return {"trades": [], "days": [], "position": None, "net_pnl": 0.0,
            "realized_net": 0.0, "peak": 0.0, "max_drawdown": 0.0,
            "day_start": 0.0, "blocked": False, "last_signal_minute": None,
            "last_signal_bar": None, "last_quote": None}


class _Rules(NamedTuple):
    rates: tuple[float, float, float]
    commission: float
    slip: float
    margin: float
    balance: float
    loss_limit: float
    trade_limit: float
    expiry_block: int
    expiry_close: int


def _rules(config):
    costs = config["simulation_policy"]
    rates = costs["fee_rates"]
    account = config["account"]
    expiry = config.get("risk_policy", {}).get("contract_expiry", {})
    return _Rules(tuple(rates[k] for k in ("open", "close_today", "close_previous")),
                  costs["broker_commission_cny_per_side"], costs["slippage_ticks"] * _TICK,
                  costs["margin_rate"], account.get("initial_balance_cny", 1_000_000),
                  account.get("daily_loss_stop_new_entries_cny", 20_000),
                  account.get("planned_risk_per_trade_cny", 5_000),
                  expiry.get("block_new_entries_minutes_before_expiry", 1440) * 60,
                  expiry.get("close_position_minutes_before_expiry", 60) * 60)


class _Tick(NamedTuple):
    at: float
    day: str
    minute: int
    last: float
    bid: float
    ask: float
    live: dict | None = None


class _Frame(NamedTuple):
    tick: _Tick
    high: float
    low: float
    close: float
    signal: int
    atr: float


def _history_tick(at, day, minute, price):
    return _Tick(at, day, minute, price, round(price - _TICK, 8), round(price + _TICK, 8))


def prepare_history(bars: list[dict]) -> list[_Frame]:
    """Precompute v2 signals once for all variants, keeping the input indices.

    Input is cleaned, chronological one-minute OHLC with epoch seconds. Five
    minute trend updates only after a complete group has closed. The bounded
    windows match build_context without sorting and copying all earlier bars.
    """
    five = aggregate_five_minute(bars)
    p = _PARAMS
    length = p["atr_period"]
    need_one = max(p["entry_ma"] + 1, length + 1, 4)
    need_five = max(p["trend_slow"] + 1, length + 1)
    end = trend = 0
    trend_at = None
    result = []
    for i, bar in enumerate(bars):
        at = bar["datetime"]
        dt = datetime.fromtimestamp(at, CHINA)
        tick = _history_tick(at, dt.date().isoformat(), dt.hour * 60 + dt.minute, bar["open"])
        while end < len(five) and five[end]["datetime"] + 300 <= at:
            trend_at = five[end]["datetime"] + 300
            end += 1
            if end >= need_five:
                values = [r["close"] for r in five[end - need_five:end]]
                fast = _mean(values, p["trend_fast"])
                previous = _mean(values[:-1], p["trend_fast"])
                gap = fast - _mean(values, p["trend_slow"])
                atr5 = _atr(five[end - length - 1:end], length)
                minimum = p["min_trend_atr"] * atr5
                trend = 0
                if atr5 > 0:
                    if gap > minimum and fast > previous:
                        trend = 1
                    elif gap < -minimum and fast < previous:
                        trend = -1
        signal, atr = 0, 0.0
        if (trend and i >= need_one and at - trend_at <= 300
                and 60 <= at - bars[i - 1]["datetime"] <= 120):
            atr = _atr(bars[i - length - 1:i], length)
            entry = _mean([r["close"] for r in bars[i - p["entry_ma"]:i]], p["entry_ma"])
            pullback = atr * p["pullback_atr"]
            close = bars[i - 1]["close"]
            if atr > 0 and trend == 1 and close > entry:
                if min(r["low"] for r in bars[i - 3:i]) <= entry + pullback:
                    signal = 1
            elif atr > 0 and trend == -1 and close < entry:
                if max(r["high"] for r in bars[i - 3:i]) >= entry - pullback:
                    signal = -1
        result.append(_Frame(tick, bar["high"], bar["low"], bar["close"], signal, atr))
    return result


def _live_tick(quote):
    at = timestamp(quote.get("datetime"))
    last = quote.get("last_price")
    if at is None or not finite_number(last) or last <= 0 or quote.get("expired"):
        return None
    expiry = timestamp(quote.get("expire_datetime"))
    if expiry is not None and expiry <= at:
        return None
    dt = datetime.fromtimestamp(at, CHINA)
    return _Tick(at, dt.date().isoformat(), dt.hour * 60 + dt.minute,
                 last, quote.get("bid_price1"), quote.get("ask_price1"), quote)


def _fill(tick, buy, rules):
    touch = tick.ask if buy else tick.bid
    if not finite_number(touch) or touch <= 0:
        return None
    if finite_number(tick.bid) and finite_number(tick.ask) and tick.bid > tick.ask > 0:
        return None
    ticks = ceil((touch + rules.slip) * 5 - 1e-8) if buy else floor((touch - rules.slip) * 5 + 1e-8)
    price = ticks / 5
    if tick.live is not None:
        q = tick.live
        size = q.get("ask_volume1" if buy else "bid_volume1")
        lower, upper = q.get("lower_limit"), q.get("upper_limit")
        if not finite_number(size) or size < 1 or not finite_number(lower) or not finite_number(upper):
            return None
        if not (0 < lower <= price <= upper and lower <= touch <= upper):
            return None
    return price if price > 0 else None


@lru_cache(maxsize=8192)
def _fee(price, rate, commission):
    # Round exchange and commission separately upwards as in PaperBroker.
    exchange = Decimal(str(price)) * _MULT * Decimal(str(rate))
    return float(exchange.quantize(Decimal("0.01"), rounding=ROUND_CEILING)
                 + Decimal(str(commission)).quantize(Decimal("0.01"), rounding=ROUND_CEILING))


@lru_cache(maxsize=32768)
def _plan(price, direction, atr, spread, rules):
    stop, target = protection_prices(price, _TICK, direction, atr, _PARAMS)
    return _costed_plan(price, direction, stop, target, spread, rules)


def _costed_plan(price, direction, stop, target, spread, rules, *, study=None):
    """Value the actual rounded levels, using the more expensive closing side."""
    allowance = spread + rules.slip
    stop_fill = round(stop - direction * allowance, 8)
    target_fill = round(target - direction * allowance, 8)
    if min(stop, target, stop_fill, target_fill) <= 0:
        return None
    fee = _fee(price, rules.rates[0], rules.commission)
    exit_rate = max(rules.rates[1:])
    risk = round(abs(price - stop_fill) * _MULT + fee + _fee(stop_fill, exit_rate, rules.commission), 2)
    reward = round((target_fill - price) * direction * _MULT - fee
                   - _fee(target_fill, exit_rate, rules.commission), 2)
    limit = rules.trade_limit
    if study is not None:
        limit = min(limit, (rules.balance + study["realized_net"]) * 0.005)
        study["min_risk"] = min(study.get("min_risk") or risk, risk)
        if risk > limit:
            study["risk_rejected"] += 1
        elif reward < risk * _EXEC["minimum_net_reward_risk"] - 1e-8:
            study["ratio_rejected"] += 1
    if risk > limit or reward < risk * _EXEC["minimum_net_reward_risk"] - 1e-8:
        return None
    return stop, target, fee, risk


def _equity_pnl(book, price):
    pos = book["position"]
    net = book["realized_net"]
    if pos:
        net += (price - pos["entry_price"]) * pos["direction"] * _MULT - pos["entry_fee"]
    return round(net, 2)


def _mark(book, price, rules):
    net = _equity_pnl(book, price)
    book["net_pnl"] = net
    book["peak"] = max(book["peak"], net)
    book["max_drawdown"] = max(book["max_drawdown"], round(book["peak"] - net, 2))
    if round(net - book["day_start"], 2) <= -rules.loss_limit:
        book["blocked"] = True


def _begin_day(book, tick):
    if not book["days"] or book["days"][-1] != tick.day:
        book["days"].append(tick.day)
        settlement = (tick.live or {}).get("pre_settlement")
        book["day_start"] = (_equity_pnl(book, settlement) if finite_number(settlement) and settlement > 0
                             else book["net_pnl"])
        book["blocked"] = False


def _enter(book, tick, direction, atr, variant, rules, *, entry=None):
    kind, value = variant["kind"], variant.get("value", 0)
    if book["blocked"] or (kind in ("cutoff", "flat") and tick.minute >= value):
        return
    expiry = timestamp((tick.live or {}).get("expire_datetime"))
    if expiry and expiry - tick.at <= rules.expiry_block:
        return
    if book["trades"]:
        prev = book["trades"][-1]
        elapsed = tick.at - prev["closed_at"]
        if prev["net"] < 0 and elapsed < _EXEC["loss_cooldown_minutes"] * 60:
            return
        if prev["net"] > 0 and kind == "cooldown" and elapsed < value * 60:
            return
    if not (finite_number(tick.bid) and finite_number(tick.ask) and 0 < tick.bid <= tick.ask):
        return
    price = _fill(tick, direction == 1, rules)
    if price is None:
        return
    spread = round(tick.ask - tick.bid, 8)
    if entry is None:
        plan = _plan(price, direction, atr, spread, rules)
    else:
        # Round the stop away from entry and the target towards entry, never
        # inflating expected return or shrinking the risk to fit the limit.
        round_tick = floor if direction > 0 else ceil
        stop = round_tick((price - direction * entry.distance) * 5 + direction * 1e-8) / 5
        raw = entry.target if entry.target is not None else price + direction * entry.distance * entry.reward
        target = round_tick(raw * 5 + direction * 1e-8) / 5
        plan = _costed_plan(price, direction, stop, target, spread, rules, study=book)
    if plan is None:
        return
    stop, target, fee, risk = plan
    if direction * (tick.last - stop) <= 0 or (entry is not None and direction * (target - tick.last) <= 0):
        return
    net_after = round(book["realized_net"] - fee + (tick.last - price) * direction * _MULT, 2)
    if (rules.balance + net_after < tick.last * _MULT * rules.margin
            or round(net_after - book["day_start"], 2) <= -rules.loss_limit):
        return
    book["position"] = {
        "side": "long" if direction == 1 else "short", "direction": direction,
        "symbol": (tick.live or {}).get("symbol"), "opened_at": tick.at, "opened_day": tick.day,
        "entry_price": price, "entry_fee": fee, "planned_risk": risk, "best_price": price,
        "stop_loss": stop, "initial_risk_distance": round(abs(price - stop), 8),
        "take_profit": target, "pending_exit": None,
    }
    _mark(book, tick.last, rules)


def _exit(book, tick, rules, reason, *, pending=True):
    pos = book["position"]
    direction = pos["direction"]
    price = _fill(tick, direction == -1, rules)
    if price is None:
        if pending:
            pos["pending_exit"] = reason
        return False
    _begin_day(book, tick)
    fee = _fee(price, rules.rates[1 if tick.day == pos["opened_day"] else 2], rules.commission)
    fees = round(pos["entry_fee"] + fee, 2)
    gross = round((price - pos["entry_price"]) * direction * _MULT, 2)
    net = round(gross - fees, 2)
    book["trades"].append({
        "day": tick.day, "opened_at": pos["opened_at"], "closed_at": tick.at, "side": pos["side"],
        "symbol": pos["symbol"],
        "entry_price": pos["entry_price"], "price": price, "planned_risk": pos["planned_risk"],
        "net": net, "gross": gross, "fees": fees, "reason": reason,
        **{key: pos[key] for key in ("regime", "rule", "initial_stop", "target") if key in pos},
    })
    book["realized_net"] = round(book["realized_net"] + net, 2)
    book["position"] = None
    _mark(book, price, rules)
    return True


def _trail(pos, last, variant):
    d = pos["direction"]
    best = max(pos["best_price"], last) if d > 0 else min(pos["best_price"], last)
    pos["best_price"] = best
    distance = pos["initial_risk_distance"]
    if round((best - pos["entry_price"]) * d, 8) < distance:
        return
    factor = variant["value"] if variant["kind"] == "trail" else 1
    level = best - d * distance * factor
    candidate = (floor(level * 5 + 1e-8) if d > 0 else ceil(level * 5 - 1e-8)) / 5
    if d * (candidate - pos["stop_loss"]) > 0:
        pos["stop_loss"] = candidate


def _step(book, tick, variant, rules, signal, atr, allow_entry, *, entry=None):
    _begin_day(book, tick)
    pos = book["position"]
    if not pos:
        if allow_entry and signal:
            _enter(book, tick, signal, atr, variant, rules, entry=entry)
        return
    _mark(book, tick.last, rules)
    d = pos["direction"]
    expiry = timestamp((tick.live or {}).get("expire_datetime"))
    reason = pos["pending_exit"]
    if d * (tick.last - pos["stop_loss"]) <= 0:
        reason = "stop_loss"
    elif rules.balance + book["net_pnl"] < tick.last * _MULT * rules.margin:
        reason = "margin"
    elif not reason:
        if d * (tick.last - pos["take_profit"]) >= 0:
            reason = "take_profit"
        elif expiry and expiry - tick.at <= rules.expiry_close:
            reason = "expiry"
        elif variant["kind"] == "flat" and (tick.minute >= variant["value"] or tick.day != pos["opened_day"]):
            reason = "flat"
        elif signal == -d:
            reason = "reverse"
    if reason:
        _exit(book, tick, rules, reason)
    else:
        _trail(pos, tick.last, variant)


def _finish_bar(book, frame, variant, rules):
    pos = book["position"]
    if not pos:
        return
    tick = frame.tick
    long = pos["direction"] == 1
    stop, target = pos["stop_loss"], pos["take_profit"]
    stopped = frame.low <= stop if long else frame.high >= stop
    targeted = frame.high >= target if long else frame.low <= target
    if stopped or targeted:
        exit_tick = _history_tick(tick.at + 59.999, tick.day, tick.minute, stop if stopped else target)
        _exit(book, exit_tick, rules, "stop_loss" if stopped else "take_profit")
    else:
        _mark(book, frame.close, rules)
        _trail(pos, frame.close, variant)


def run_history(prepared_slice, variant: dict, config: dict, *, book=None) -> dict:
    """Start flat. Apply the opening tick first, then the bar range and close.

    Intrabar order is unknown. A stop beats a target, fills at a touched level
    include spread and slippage, and trailing updates only use open and close.
    An intrabar exit is timed at the end of its minute for cooldown purposes.
    Do not consult the current bar's final volume when filling at its open.
    Carry a flat book across contract segments to preserve equity and drawdown.
    """
    if book is None:
        book = new_book()
    elif book["position"] is not None:
        raise ValueError("历史分段回放前必须先平掉旧合约。")
    rules = _rules(config)
    for frame in prepared_slice:
        tick = frame.tick
        _step(book, tick, variant, rules, frame.signal, frame.atr, True)
        _finish_bar(book, frame, variant, rules)
    if book["position"]:
        end = _history_tick(tick.at + 60, tick.day, tick.minute, frame.close)
        _exit(book, end, rules, "end")
    return book


def live_step(book, variant, config, quote, bars1, bars5, *, allow_entry=True) -> None:
    """Caller supplies fresh in-session, contract-matched IF quotes in order."""
    tick = _live_tick(quote)
    if tick is None or (book["last_quote"] is not None and tick.at <= book["last_quote"]):
        return
    pos = book["position"]
    if pos and pos["symbol"] != quote.get("symbol"):
        return
    book["last_quote"] = tick.at
    signal, atr = 0, 0.0
    minute = int(tick.at // 60)
    if minute != book["last_signal_minute"]:
        book["last_signal_minute"] = minute
        context = build_context(quote, bars1, bars5, {}, {}, _BASE)
        if context["data_ready"]:
            ind = context["indicators"]
            bar_at = ind["last_closed_1m"]["datetime"]
            if bar_at != book["last_signal_bar"]:
                book["last_signal_bar"] = bar_at
                signal = {"long": 1, "short": -1}.get(context["signal"], 0)
                atr = ind["atr1"]
    _step(book, tick, variant, _rules(config), signal, atr, allow_entry)


def force_close(book, config, quote) -> bool:
    """Close a contract before switching, never substituting a new symbol or price."""
    pos = book["position"]
    if not pos:
        return True
    tick = _live_tick(quote)
    if (tick is None or tick.at <= pos["opened_at"] or pos["symbol"] != quote.get("symbol")
            or (book["last_quote"] is not None and tick.at < book["last_quote"])):
        return False
    if not _exit(book, tick, _rules(config), "roll", pending=False):
        return False
    book["last_quote"] = tick.at
    return True
