import datetime as dt
import json
import unittest

from futures_app.common import CHINA
from futures_app.global_sources import parse_secondary, parse_sina_future


def sina(symbol, fields):
    return f'var hq_str_{symbol}="{fields}";\n'.encode("gb18030")


class SecondaryMarketSourceTests(unittest.TestCase):
    def test_sina_uses_the_reported_trade_and_previous_reference(self):
        records = [
            ("sp500", "hf_ES", "7418.22,,7417.75,7418,7420.75,7375.5,11:08:32,7414.75,7405.75,0,1,8,2026-12-03,标普500指数期货,0", 7418.22, 7414.75),
            ("nasdaq100", "hf_NQ", "27496.17,,27492,27493,27529,27193,11:08:32,27415,27373,0,2,1,2026-12-03,纳斯达克指数期货,0", 27496.17, 27415),
            ("china_hshares", "rt_hkHSCEI", "HSCEI,恒生中国企业指数,7601.88,7605.91,7611.49,7515.7,7520.68,-85.23,-1.12,0,0,20205067,734909759,0,0,9585.82,7366.65,2026/12/03,11:08:32", 7520.68, 7605.91),
            ("usdcnh", "fx_susdcnh", "11:08:32,6.6625,6.6628,6.6632,69,6.6634,6.6646,6.6577,6.6625,离岸人民币（香港）,-0.01,-0.0007,0.001036,,6.9957,6.6427,,2026-12-03", 6.6625, 6.6632),
            ("dollar_index", "DINIW", "11:08:32,104.9527,104.9527,104.8439,1996,104.8492,104.9729,104.7733,104.9527,美元指数,2026-12-03", 104.9527, 104.8439),
        ]
        for factor, symbol, fields, price, previous in records:
            with self.subTest(factor=factor):
                observation = parse_secondary(factor, sina(symbol, fields))
                self.assertEqual(observation["observed_at"], "2026-12-03T11:08:32+08:00")
                self.assertEqual(observation["value"], price)
                self.assertAlmostEqual(observation["change_pct"], (price / previous - 1) * 100)
                self.assertIsNone(observation["five_session_change_pct"])

    def test_futures_parser_rejects_wrong_symbol_name_date_and_invalid_prices(self):
        fields = "7418.22,,7417.75,7418,7420.75,7375.5,11:08:32,7414.75,7405.75,0,1,8,2026-12-03,标普500指数期货,0"
        for body in (sina("hf_NQ", fields), sina("hf_ES", fields.replace("标普500指数期货", "VIX恐慌指数期货")),
                     sina("hf_ES", fields.replace("12-03", "11-31")), sina("hf_ES", fields.replace("7418.22", "NaN")),
                     sina("hf_ES", fields.replace("7414.75", "0")), sina("hf_ES", fields) * 2):
            with self.subTest(body=body), self.assertRaises(ValueError):
                parse_secondary("sp500", body)
        a50 = sina("hf_CHA50CFD", fields.replace("标普500指数期货", "富时中国A50期货")).decode("gb18030")
        self.assertEqual(parse_sina_future(a50, "hf_CHA50CFD")["instrument_name"], "富时中国A50期货")

    def test_cboe_uses_trade_time_in_eastern_time_across_dst(self):
        record = {"symbol": "_VIX", "timestamp": "2026-12-03 03:08:17", "data": {
            "symbol": "^VIX", "security_type": "index", "current_price": 18.38,
            "price_change": -0.88, "prev_day_close": 18.38, "price_change_percent": -4.7878}}
        for trade_time, shanghai_time in (("2026-12-02T16:15:01", "2026-12-03T05:15:01+08:00"),
                                          ("2026-07-02T16:15:01", "2026-07-03T04:15:01+08:00")):
            record["data"]["last_trade_time"] = trade_time
            quote = parse_secondary("vix", json.dumps(record).encode())
            self.assertEqual(quote["value"], 18.38)
            self.assertEqual(quote["observed_at"], shanghai_time)
            self.assertIsNone(quote["change_pct"])
        record["data"]["prev_day_close"] = 19.26
        quote = parse_secondary("vix", json.dumps(record).encode())
        self.assertAlmostEqual(quote["change_pct"], (18.38 / 19.26 - 1) * 100)
        record["data"]["symbol"] = "VX"
        with self.assertRaises(ValueError):
            parse_secondary("vix", json.dumps(record).encode())

    def test_eastmoney_yield_scale_and_unix_seconds(self):
        stamp = dt.datetime(2026, 12, 3, 11, 9, 3, tzinfo=CHINA)
        data = {"f57": "US10Y", "f58": "美国10年期国债收益率", "f43": 50784,
                "f60": 50683, "f59": 4, "f86": int(stamp.timestamp())}
        quote = parse_secondary("us10y", json.dumps({"rc": 0, "data": data}).encode())
        self.assertEqual(quote["value"], 5.0784)
        self.assertEqual(quote["observed_at"], stamp.isoformat())
        self.assertAlmostEqual(quote["change_pct"], (5.0784 / 5.0683 - 1) * 100)
        for bad in ({"f57": "US2Y"}, {"f58": "美国国债期货"}, {"f59": False},
                    {"f59": -1}, {"f86": "11:09:03"}, {"f43": "-"}, {"f43": True}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                parse_secondary("us10y", json.dumps({"rc": 0, "data": data | bad}).encode())
