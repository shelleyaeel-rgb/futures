"""Dated public market snapshots used only to prepare the daily IF strategy."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import datetime as dt
import http.client
import json
import urllib.error
import urllib.parse
import urllib.request

from .common import CHINA, now_china
from .global_sources import SECONDARY_SOURCES, parse_secondary, parse_sina_future
from .strategy import finite_number


FACTORS = (
    ("china_a50", "富时中国A50连续报价", "hf_CHA50CFD", "sina", "指数点"),
    ("sp500", "标普500期货", "ES=F", "yahoo", "指数点"),
    ("nasdaq100", "纳斯达克100期货", "NQ=F", "yahoo", "指数点"),
    ("vix", "VIX波动率指数", "^VIX", "yahoo", "波动率点"),
    ("china_hshares", "恒生国企指数", "^HSCE", "yahoo", "指数点"),
    ("usdcnh", "美元兑离岸人民币", "CNH=X", "yahoo", "人民币/美元"),
    ("us10y", "美国10年期国债收益率", "^TNX", "yahoo", "%"),
    ("dollar_index", "美元指数", "DX-Y.NYB", "yahoo", "指数点"),
)


def parse_yahoo(data: dict, symbol: str) -> dict:
    result = data["chart"]["result"][0]
    meta = result["meta"]
    if meta["symbol"] != symbol:
        raise ValueError("Symbol mismatch")
    price, stamp = meta["regularMarketPrice"], meta["regularMarketTime"]
    if not finite_number(price) or price <= 0 or not finite_number(stamp) or stamp <= 0:
        raise ValueError("Invalid market observation")
    # chartPreviousClose can refer to the beginning of the requested month.
    # Use the provider's explicitly reported daily percentage instead.
    change = meta.get("regularMarketChangePercent")
    change = float(change) if finite_number(change) else None
    closes = result.get("indicators", {}).get("quote", [{}])[0].get("close", [])
    stamps = result.get("timestamp", [])
    observed = [float(close) for at, close in zip(stamps, closes)
                if finite_number(at) and at <= stamp and finite_number(close) and close > 0]
    five_session_change = (price / observed[-6] - 1) * 100 if len(observed) >= 6 else None
    return {"value": float(price), "observed_at": dt.datetime.fromtimestamp(stamp, CHINA).isoformat(),
            "change_pct": change, "five_session_change_pct": five_session_change,
            "exchange_timezone": meta.get("exchangeTimezoneName"),
            "instrument_name": meta.get("shortName", symbol)}


def parse_sina(text: str) -> dict:
    return parse_sina_future(text, "hf_CHA50CFD")


REFERERS = {"sina": "https://finance.sina.com.cn/", "yahoo": "https://finance.yahoo.com/",
            "cboe": "https://www.cboe.com/", "eastmoney": "https://quote.eastmoney.com/"}


def _sources(identifier: str, symbol: str, provider: str):
    if provider == "sina":
        yield provider, symbol, "https://hq.sinajs.cn/list=" + symbol
        return
    path = "/v8/finance/chart/" + urllib.parse.quote(symbol, safe="") + "?interval=1d&range=1mo"
    yield provider, symbol, "https://query1.finance.yahoo.com" + path
    yield SECONDARY_SOURCES[identifier]
    yield provider, symbol, "https://query2.finance.yahoo.com" + path


class GlobalMarketFeed:
    def __init__(self, settings: dict | None = None):
        self.settings = settings or {}

    def _read(self, identifier, source, symbol, url):
        request = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0", "Referer": REFERERS[source]})
        with urllib.request.urlopen(request, timeout=self.settings.get("request_timeout_seconds", 10)) as response:
            body = response.read(1_000_001)
        if len(body) > 1_000_000:
            raise ValueError("Response too large")
        if source == "yahoo":
            return parse_yahoo(json.loads(body), symbol)
        if identifier == "china_a50":
            return parse_sina(body.decode("gb18030"))
        return parse_secondary(identifier, body)

    def _fetch(self, factor: tuple, as_of: dt.datetime) -> dict:
        identifier, name, symbol, provider, unit = factor
        attempts = []
        best = None
        for source, ticker, url in _sources(identifier, symbol, provider):
            item = {"id": identifier, "name": name, "symbol": ticker, "provider": source,
                    "source_url": url, "unit": unit, "status": "unavailable"}
            try:
                value = self._read(identifier, source, ticker, url)
                observed = dt.datetime.fromisoformat(value["observed_at"])
                age = (as_of - observed).total_seconds()
                if age < -300:
                    raise ValueError("Future observation")
                item.update(value, age_hours=round(max(0, age) / 3600, 2))
                if age <= self.settings.get("max_observation_age_hours", 120) * 3600:
                    item["status"] = "available"
                    if attempts:
                        item["source_attempts"] = attempts
                    return item
                item["status"] = "stale"
            except urllib.error.HTTPError as exc:
                item["error_code"] = f"HTTP_{exc.code}"
                exc.close()
            except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError, IndexError, AttributeError, OverflowError) as exc:
                cause = exc.reason if isinstance(exc, urllib.error.URLError) else exc
                item["error_code"] = type(cause).__name__ if isinstance(cause, Exception) else type(exc).__name__
            attempts.append({"provider": source, "source_url": url, "result": item.get("error_code", item["status"])})
            if (best is None or (item["status"] == "stale" and
                    (best["status"] == "unavailable" or item["observed_at"] > best["observed_at"]))):
                best = item
        best["source_attempts"] = attempts
        return best

    def collect(self) -> dict:
        as_of = now_china()
        with ThreadPoolExecutor(max_workers=4, thread_name_prefix="global-market") as pool:
            factors = list(pool.map(lambda factor: self._fetch(factor, as_of), FACTORS))
        missing = [factor["name"] for factor in factors if factor["status"] != "available"]
        return {"as_of": as_of.isoformat(), "factors": factors,
                "available_count": sum(factor["status"] == "available" for factor in factors),
                "limitations": ["公共行情可能延迟，报价时间与当地交易时段一并提供。",
                                "期货连续合约可能发生换月，部分备用来源只提供当次报价及日变动。",
                                "新闻及宏观事件日历尚待接入。"] + (["缺失或过时指标：" + "、".join(missing)] if missing else [])}
