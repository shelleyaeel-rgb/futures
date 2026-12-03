"""Decode observations from the public alternatives to the Yahoo chart feed."""
from __future__ import annotations

import datetime as dt
import json
import math
import re
from zoneinfo import ZoneInfo

from .common import CHINA


_SINA_URL = "https://hq.sinajs.cn/list="
SECONDARY_SOURCES = {
    "sp500": ("sina", "hf_ES", _SINA_URL + "hf_ES"),
    "nasdaq100": ("sina", "hf_NQ", _SINA_URL + "hf_NQ"),
    "china_hshares": ("sina", "rt_hkHSCEI", _SINA_URL + "rt_hkHSCEI"),
    "usdcnh": ("sina", "fx_susdcnh", _SINA_URL + "fx_susdcnh"),
    "dollar_index": ("sina", "DINIW", _SINA_URL + "DINIW"),
    "vix": ("cboe", "^VIX", "https://cdn.cboe.com/api/global/delayed_quotes/quotes/_VIX.json"),
    "us10y": ("eastmoney", "171.US10Y",
              "https://push2.eastmoney.com/api/qt/stock/get?secid=171.US10Y&fields=f43,f58,f59,f57,f60,f86"),
}

_SINA_FUTURES = {
    "hf_CHA50CFD": ("富时中国A50期货", "Asia/Singapore"),
    "hf_ES": ("标普500指数期货", "America/Chicago"),
    "hf_NQ": ("纳斯达克指数期货", "America/Chicago"),
}


def _number(value) -> float:
    if isinstance(value, bool) or not isinstance(value, (str, float, int)):
        raise ValueError("Invalid numeric field")
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("Non-finite market observation")
    return number


def _positive(value) -> float:
    number = _number(value)
    if number <= 0:
        raise ValueError("Non-positive market observation")
    return number


def _observation(name, timezone, stamp, value, previous=None) -> dict:
    price = _positive(value)
    change = (price / _positive(previous) - 1) * 100 if previous is not None else None
    return {"instrument_name": name, "exchange_timezone": timezone,
            "observed_at": stamp.astimezone(CHINA).isoformat(), "value": price,
            "change_pct": change, "five_session_change_pct": None}


def _sina_fields(text: str, symbol: str, minimum: int) -> list[str]:
    lines = re.findall(r'^\s*var\s+hq_str_' + re.escape(symbol) + r'="([^"\r\n]+)";\s*$', text, re.M)
    if len(lines) != 1:
        raise ValueError("Missing or ambiguous Sina symbol")
    fields = lines[0].split(",")
    if len(fields) < minimum:
        raise ValueError("Incomplete Sina quote")
    return fields


def _sina_time(date: str, time: str, date_format="%Y-%m-%d") -> dt.datetime:
    return dt.datetime.strptime(f"{date} {time}", date_format + " %H:%M:%S").replace(tzinfo=CHINA)


def parse_sina_future(text: str, symbol: str) -> dict:
    name, timezone = _SINA_FUTURES[symbol]
    fields = _sina_fields(text, symbol, 14)
    if fields[13] != name:
        raise ValueError("Sina futures instrument mismatch")
    return _observation(name, timezone, _sina_time(fields[12], fields[6]), fields[0], fields[7])


def _parse_sina(identifier: str, symbol: str, text: str) -> dict:
    if symbol in _SINA_FUTURES:
        return parse_sina_future(text, symbol)
    if identifier == "china_hshares":
        fields = _sina_fields(text, symbol, 19)
        if fields[:2] != ["HSCEI", "恒生中国企业指数"]:
            raise ValueError("Sina Hong Kong index mismatch")
        stamp = _sina_time(fields[17], fields[18], "%Y/%m/%d")
        return _observation(fields[1], "Asia/Hong_Kong", stamp, fields[6], fields[3])
    if identifier == "usdcnh":
        name, timezone, date_index = "离岸人民币（香港）", "Asia/Hong_Kong", 17
    else:
        name, timezone, date_index = "美元指数", "America/New_York", 10
    fields = _sina_fields(text, symbol, date_index + 1)
    if fields[9] != name:
        raise ValueError("Sina currency instrument mismatch")
    return _observation(name, timezone, _sina_time(fields[date_index], fields[0]), fields[8], fields[3])


def _parse_vix(payload: dict) -> dict:
    quote = payload["data"]
    if payload["symbol"] != "_VIX" or quote["symbol"] != "^VIX" or quote["security_type"] != "index":
        raise ValueError("Cboe instrument mismatch")
    stamp = dt.datetime.strptime(quote["last_trade_time"], "%Y-%m-%dT%H:%M:%S")
    timezone = "America/New_York"
    price = _positive(quote["current_price"])
    previous = None
    # After the close this endpoint can roll prev_day_close to the latest price
    # while price_change still describes the preceding session.
    if quote.get("prev_day_close") is not None and quote.get("price_change") is not None:
        prior = _positive(quote["prev_day_close"])
        if math.isclose(price - prior, _number(quote["price_change"]), rel_tol=0, abs_tol=0.005):
            previous = prior
    return _observation("Cboe Volatility Index", timezone, stamp.replace(tzinfo=ZoneInfo(timezone)), price, previous)


def _parse_treasury_yield(payload: dict) -> dict:
    quote = payload["data"]
    if payload["rc"] != 0 or quote["f57"] != "US10Y" or quote["f58"] != "美国10年期国债收益率":
        raise ValueError("Eastmoney instrument mismatch")
    decimals, epoch = quote["f59"], quote["f86"]
    if type(decimals) is not int or not 0 <= decimals <= 8 or type(epoch) is not int or epoch <= 0:
        raise ValueError("Invalid Eastmoney scaling or timestamp")
    stamp = dt.datetime.fromtimestamp(epoch, CHINA)
    scale = 10 ** decimals
    return _observation(quote["f58"], "America/New_York", stamp,
                        _positive(quote["f43"]) / scale, _positive(quote["f60"]) / scale)


def parse_secondary(identifier: str, body: bytes) -> dict:
    provider, symbol, _ = SECONDARY_SOURCES[identifier]
    if provider == "sina":
        return _parse_sina(identifier, symbol, body.decode("gb18030"))
    payload = json.loads(body)
    if not isinstance(payload, dict) or not isinstance(payload.get("data"), dict):
        raise ValueError("Missing quote data")
    return _parse_vix(payload) if identifier == "vix" else _parse_treasury_yield(payload)
