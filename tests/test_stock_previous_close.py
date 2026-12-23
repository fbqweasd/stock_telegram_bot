import calendar
import json
import math
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import backtest
import market_indices
import predictor
import stock_api
from telegram_bot import TelegramBot


KST = timezone(timedelta(hours=9))
EDT = timezone(timedelta(hours=-4))


def chart(tz, last_day, regular_start):
    dates = [datetime(2026, 8, day, 12, tzinfo=tz) for day in range(1, 20)]
    dates += [datetime(2026, 9, 23, 12, tzinfo=tz)]
    if last_day == 24:
        dates += [datetime(2026, 9, 24, 12, tzinfo=tz)]
        closes = [100.0] * (len(dates) - 2) + [105.0, 110.0]
    else:
        closes = [100.0] * (len(dates) - 1) + [105.0]
    return {"chart": {"result": [{
        "meta": {
            "currency": "KRW" if tz == KST else "USD",
            "instrumentType": "EQUITY",
            "currentTradingPeriod": {"regular": {"start": regular_start.timestamp()}},
            "previousClose": 99.0,
        },
        "timestamp": [int(day.timestamp()) for day in dates],
        "indicators": {"quote": [{
            "open": closes, "high": closes, "low": closes,
            "close": closes, "volume": [100] * len(closes),
        }]},
    }]}}


class PreviousCloseTests(unittest.TestCase):
    def check_daily(self, ticker, tz, now, last_day, regular_start, expected):
        with patch("stock_api._make_request", return_value=chart(tz, last_day, regular_start)), \
             patch("stock_api._get_nasdaq_previous_close", return_value=None), \
             patch("toss_api.time.time", return_value=now.timestamp()):
            daily = stock_api._get_daily_data(ticker)
        self.assertEqual(daily["previous_close"], expected)

    def test_us_after_close_when_trading_period_points_to_tomorrow(self):
        self.check_daily(
            "AAPL", EDT, datetime(2026, 9, 24, 17, tzinfo=EDT), 24,
            datetime(2026, 9, 25, 9, 30, tzinfo=EDT), 105.0,
        )

    def test_korea_after_close_when_trading_period_points_to_tomorrow(self):
        self.check_daily(
            "005930.KS", KST, datetime(2026, 9, 24, 16, tzinfo=KST), 24,
            datetime(2026, 9, 25, 9, tzinfo=KST), 105.0,
        )

    def test_during_market_with_today_candle(self):
        self.check_daily(
            "AAPL", EDT, datetime(2026, 9, 24, 12, 30, tzinfo=EDT), 24,
            datetime(2026, 9, 24, 9, 30, tzinfo=EDT), 105.0,
        )

    def test_before_market_without_today_candle(self):
        self.check_daily(
            "AAPL", EDT, datetime(2026, 9, 24, 8, tzinfo=EDT), 23,
            datetime(2026, 9, 24, 9, 30, tzinfo=EDT), 105.0,
        )

    def test_missing_yahoo_close_uses_nasdaq(self):
        now = datetime(2026, 9, 23, 12, tzinfo=EDT)
        data = chart(EDT, 24, datetime(2026, 9, 23, 9, 30, tzinfo=EDT))
        result = data["chart"]["result"][0]
        result["meta"]["instrumentType"] = "ETF"
        result["timestamp"][-2:] = [
            int(datetime(2026, 9, 22, 9, 30, tzinfo=EDT).timestamp()),
            int(datetime(2026, 9, 23, 9, 30, tzinfo=EDT).timestamp()),
        ]
        for field in ("open", "high", "low", "close"):
            result["indicators"]["quote"][0][field][-2] = None
        with patch("stock_api._make_request", return_value=data), \
             patch("stock_api._get_nasdaq_previous_close", return_value=151.95) as nasdaq, \
             patch("toss_api.time.time", return_value=now.timestamp()):
            daily = stock_api._get_daily_data("SOXL")
        self.assertEqual(daily["previous_close"], 151.95)
        nasdaq.assert_called_once_with("SOXL", "ETF", "2026-09-22")

    def test_missing_yahoo_close_is_not_replaced_with_older_day(self):
        now = datetime(2026, 9, 23, 12, tzinfo=EDT)
        data = chart(EDT, 24, datetime(2026, 9, 23, 9, 30, tzinfo=EDT))
        result = data["chart"]["result"][0]
        result["timestamp"][-2:] = [
            int(datetime(2026, 9, 22, 9, 30, tzinfo=EDT).timestamp()),
            int(datetime(2026, 9, 23, 9, 30, tzinfo=EDT).timestamp()),
        ]
        result["indicators"]["quote"][0]["close"][-2] = None
        with patch("stock_api._make_request", return_value=data), \
             patch("stock_api._get_nasdaq_previous_close", return_value=None), \
             patch("toss_api.time.time", return_value=now.timestamp()):
            daily = stock_api._get_daily_data("ASTS")
        self.assertIsNone(daily["previous_close"])

    def test_missing_last_yahoo_close_is_filled_from_meta_regular_market_price(self):
        now = datetime(2026, 9, 24, 8, tzinfo=EDT)
        data = chart(EDT, 23, datetime(2026, 9, 24, 9, 30, tzinfo=EDT))
        result = data["chart"]["result"][0]
        quote = result["indicators"]["quote"][0]
        quote["close"] = list(quote["close"])
        quote["close"][-1] = None
        result["meta"]["regularMarketPrice"] = 106.0
        result["meta"]["regularMarketTime"] = int(datetime(2026, 9, 23, 16, 0, tzinfo=EDT).timestamp())
        with patch("stock_api._make_request", return_value=data), \
             patch("stock_api._get_nasdaq_previous_close") as nasdaq, \
             patch("toss_api.time.time", return_value=now.timestamp()):
            daily = stock_api._get_daily_data("AAPL")
        self.assertEqual(daily["closes"][-1], 106.0)
        self.assertEqual(daily["previous_close"], 106.0)
        nasdaq.assert_not_called()

    def test_nasdaq_close_parses_stock_and_etf_prices(self):
        rows = [{"date": "09/22/2026", "close": "$63.69"}]
        payload = {"status": {"rCode": 200}, "data": {"tradesTable": {"rows": rows}}}
        with patch.dict(stock_api._nasdaq_close_cache, {}, clear=True), \
             patch("stock_api._make_request", return_value=payload) as request:
            self.assertEqual(stock_api._get_nasdaq_previous_close("ASTS", "EQUITY", "2026-09-22"), 63.69)
            self.assertIn("assetclass=stocks", request.call_args.args[0])
            rows[0]["close"] = "151.95"
            self.assertEqual(stock_api._get_nasdaq_previous_close("SOXL", "ETF", "2026-09-22"), 151.95)
            self.assertIn("assetclass=etf", request.call_args.args[0])

    def test_nasdaq_tries_etf_when_toss_has_no_instrument_type(self):
        missing = {"status": {"rCode": 400}}
        found = {"status": {"rCode": 200}, "data": {"tradesTable": {
            "rows": [{"date": "09/22/2026", "close": "151.95"}],
        }}}
        with patch.dict(stock_api._nasdaq_close_cache, {}, clear=True), \
             patch("stock_api._make_request", side_effect=[missing, found]) as request:
            self.assertEqual(stock_api._get_nasdaq_previous_close("SOXL", None, "2026-09-22"), 151.95)
        self.assertIn("assetclass=stocks", request.call_args_list[0].args[0])
        self.assertIn("assetclass=etf", request.call_args_list[1].args[0])

    def test_nasdaq_failure_sets_backoff_and_skips_retry(self):
        with patch.dict(stock_api._nasdaq_close_cache, {}, clear=True), \
             patch.object(stock_api, "_nasdaq_fail_until", 0.0), \
             patch("stock_api.time.time", return_value=1000.0), \
             patch("stock_api._make_request", return_value=None) as request:
            self.assertIsNone(stock_api._get_nasdaq_previous_close("NVDA", "EQUITY", "2026-09-22"))
            self.assertGreaterEqual(stock_api._nasdaq_fail_until, 1000.0 + 300)
            self.assertEqual(request.call_count, 1)
            self.assertIsNone(stock_api._get_nasdaq_previous_close("NVDA", "EQUITY", "2026-09-22"))
            self.assertEqual(request.call_count, 1)

    def test_toss_prices_use_verified_us_previous_close(self):
        daily = {
            "timestamps": [1, 2], "closes": [141.93, 143.0],
            "highs": [142.0, 144.0], "lows": [140.0, 142.0],
            "opens": [141.0, 142.0], "volumes": [100, 200],
            "currency": "USD", "previous_close": 141.93,
        }
        price_cache = {"SOXL": {"price": 143.5, "currency": "USD"}}
        with patch("stock_api.toss_api.build_daily_data", return_value=daily), \
             patch("stock_api._get_us_previous_close", return_value=151.95), \
             patch("stock_api.fetch_stock_name", return_value="SOXL"):
            full = stock_api._fetch_stock_data_toss("SOXL", price_cache)
            light = stock_api._fetch_current_price_only_toss("SOXL", price_cache)
        self.assertEqual(full["current_price"], 143.5)
        self.assertEqual(full["previous_close"], 151.95)
        self.assertEqual(light["previous_close"], 151.95)

    def test_price_alert_uses_nasdaq_when_yahoo_day_is_missing(self):
        now = datetime(2026, 9, 23, 12, tzinfo=EDT)
        yesterday = datetime(2026, 9, 22, 9, 30, tzinfo=EDT)
        minute = datetime(2026, 9, 23, 11, 59, tzinfo=EDT)
        daily = {"chart": {"result": [{
            "meta": {"instrumentType": "EQUITY"},
            "timestamp": [int(yesterday.timestamp())],
            "indicators": {"quote": [{"close": [None]}]},
        }]}}
        intraday = {"chart": {"result": [{
            "meta": {"currency": "USD"},
            "timestamp": [int(minute.timestamp())],
            "indicators": {"quote": [{"close": [61.58], "high": [61.6], "low": [61.5]}]},
        }]}}
        with patch("stock_api._make_request", side_effect=[daily, intraday]), \
             patch("stock_api._get_nasdaq_previous_close", return_value=63.69), \
             patch("toss_api.time.time", return_value=now.timestamp()):
            snapshot = stock_api.fetch_price_alert_snapshot("ASTS")
        self.assertEqual(snapshot["previous_close"], 63.69)
        self.assertEqual(snapshot["current_price"], 61.58)

    def test_previous_day_missing_close_filled_from_fullday_change(self):
        now = datetime(2026, 9, 23, 12, tzinfo=EDT)
        days = [datetime(2026, 9, d, 9, 30, tzinfo=EDT) for d in range(1, 19)]
        days += [datetime(2026, 9, 21, 9, 30, tzinfo=EDT),
                 datetime(2026, 9, 22, 9, 30, tzinfo=EDT),
                 datetime(2026, 9, 23, 9, 30, tzinfo=EDT)]
        timestamps = [int(day.timestamp()) for day in days]
        n = len(days)
        payload = {"chart": {"result": [{
            "meta": {
                "currency": "USD", "instrumentType": "EQUITY",
                "regularMarketPrice": 110.0,
                "regularMarketTime": timestamps[-1],
                "fulldayPrice": 110.0, "fulldayChange": 5.0,
            },
            "timestamp": timestamps,
            "indicators": {"quote": [{
                "open": [100.0] * (n - 3) + [100.0, 103.0, 108.0],
                "high": [101.0] * (n - 3) + [101.0, 108.0, 111.0],
                "low": [99.0] * (n - 3) + [99.0, 98.0, 107.0],
                "close": [100.0] * (n - 3) + [100.0, None, 110.0],
                "volume": [100] * n,
            }]},
        }]}}
        with patch("stock_api._make_request", return_value=payload), \
             patch("stock_api._get_nasdaq_previous_close") as nasdaq, \
             patch("toss_api.time.time", return_value=now.timestamp()):
            daily = stock_api._get_daily_data("NVDA")
        self.assertEqual(daily["closes"][-3:], [100.0, 105.0, 110.0])
        self.assertEqual(daily["previous_close"], 105.0)
        nasdaq.assert_not_called()


def _synthetic_stock(closes):
    return {
        "ticker": "TEST",
        "currency": "USD",
        "current_price": closes[-1],
        "closes": closes,
        "highs": [price * 1.01 for price in closes],
        "lows": [price * 0.99 for price in closes],
        "opens": closes,
        "volumes": [1000] * len(closes),
    }


class PredictorReliabilityTests(unittest.TestCase):
    def test_counter_trend_signals_are_suppressed(self):
        uptrend = _synthetic_stock([100 * (1.004 ** i) for i in range(200)])
        downtrend = _synthetic_stock([200 * (0.997 ** i) for i in range(200)])
        up = predictor.predict_buy_sell_prices(uptrend)
        down = predictor.predict_buy_sell_prices(downtrend)
        self.assertNotIn(up["recommendation"], ("SELL", "STRONG SELL"))
        self.assertNotIn(down["recommendation"], ("BUY", "STRONG BUY"))

    def test_recommendation_agreement_and_confidence_caps(self):
        pullback = [100 * (1.003 ** i) for i in range(180)]
        for _ in range(12):
            pullback.append(pullback[-1] * 0.99)
        cases = [
            _synthetic_stock(pullback),
            _synthetic_stock([100 * (1.004 ** i) for i in range(200)]),
            _synthetic_stock([200 * (0.997 ** i) for i in range(200)]),
        ]
        for stock in cases:
            analysis = predictor.predict_buy_sell_prices(stock)
            rec = analysis["recommendation"]
            pos = analysis["positive_signals"]
            neg = analysis["negative_signals"]
            conf = analysis["confidence"]
            if rec == "STRONG BUY":
                self.assertGreaterEqual(pos, 4)
                self.assertEqual(neg, 0)
                self.assertLessEqual(conf, 68)
            elif rec == "BUY":
                self.assertGreaterEqual(pos, 2)
                self.assertGreater(pos, neg)
                self.assertLessEqual(conf, 65)
            elif rec == "STRONG SELL":
                self.assertGreaterEqual(neg, 3)
                self.assertEqual(pos, 0)
                self.assertLessEqual(conf, 75)
            elif rec == "SELL":
                self.assertGreaterEqual(neg, 2)
                self.assertGreater(neg, pos)
                self.assertLessEqual(conf, 65)
            else:
                self.assertEqual(conf, 50)

    def test_report_separates_basis_price_from_live_price(self):
        pullback = [100 * (1.003 ** i) for i in range(180)]
        for _ in range(12):
            pullback.append(pullback[-1] * 0.99)
        stock = _synthetic_stock(pullback)
        analysis = predictor.predict_buy_sell_prices(stock)
        report = TelegramBot._format_prediction_report(
            TelegramBot.__new__(TelegramBot), analysis, "daily",
            stock_name="Test", live_price=analysis["current_price"] + 1.5)
        self.assertIn("기준 일봉 종가", report)
        self.assertIn("현재가(참고)", report)
        self.assertIn("기준가 대비", report)

    def test_intraday_uses_regular_session_bars_only(self):
        with patch("stock_api._make_request", return_value=None) as request:
            stock_api._get_intraday_data("NVDA")
        self.assertIn("includePrePost=false", request.call_args.args[0])


def _index_epoch(year, month, day, hour=21):
    return calendar.timegm((year, month, day, hour, 0, 0))


def _index_chart_payload(meta, timestamps=None, closes=None, opens=None):
    if timestamps is None:
        timestamps = [_index_epoch(2026, 12, 18), _index_epoch(2026, 12, 21), _index_epoch(2026, 12, 22)]
    if closes is None:
        closes = [7301.33, 7349.16, None]
    if opens is None:
        opens = closes
    return json.dumps({
        "chart": {
            "result": [{
                "meta": meta,
                "timestamp": timestamps,
                "indicators": {"quote": [{"open": opens, "close": closes}]},
            }]
        }
    })


class IndexYahooQuoteTests(unittest.TestCase):
    def fetch(self, payload, **kwargs):
        with patch.object(market_indices, "_make_request", return_value=payload):
            return market_indices._fetch_yahoo_quote("^GSPC", "S&P 500", **kwargs)

    def test_uses_fullday_price_and_change_when_daily_close_is_missing(self):
        meta = {
            "fulldayPrice": 7318.07,
            "fulldayChange": -31.09,
            "regularMarketPrice": 7318.07,
            "regularMarketTime": _index_epoch(2026, 12, 22, 21),
            "regularMarketDayHigh": 7350.0,
        }
        quote = self.fetch(_index_chart_payload(meta))
        self.assertEqual(quote["value"], 7318.07)
        self.assertEqual(quote["previous_close"], 7349.16)
        self.assertEqual(quote["change"], -31.09)
        self.assertEqual(quote["change_pct"], -0.42)
        self.assertEqual(quote["quote_time"], meta["regularMarketTime"])

    def test_kospi_like_fullday_change(self):
        timestamps = [_index_epoch(2026, 12, 18, 6), _index_epoch(2026, 12, 21, 6),
                      _index_epoch(2026, 12, 22, 6)]
        meta = {
            "fulldayPrice": 5223.44,
            "fulldayChange": 50.03,
            "regularMarketPrice": 5223.44,
            "regularMarketTime": _index_epoch(2026, 12, 22, 6),
        }
        quote = self.fetch(_index_chart_payload(
            meta, timestamps=timestamps, closes=[5290.34, None, 5223.44]))
        self.assertEqual(quote["previous_close"], 5173.41)
        self.assertEqual(quote["change_pct"], 0.97)

    def test_daily_extraction_fills_last_close_from_meta(self):
        meta = {
            "regularMarketPrice": 7318.07,
            "regularMarketTime": _index_epoch(2026, 12, 22, 21),
        }
        payload = json.loads(_index_chart_payload(meta))
        chart_result = payload["chart"]["result"][0]
        self.assertEqual(
            market_indices._extract_previous_close_from_daily(chart_result),
            7349.16)

    def test_falls_back_to_regular_market_change_percent(self):
        meta = {
            "regularMarketPrice": 7318.07,
            "regularMarketChangePercent": -0.423,
            "regularMarketTime": _index_epoch(2026, 12, 22, 21),
        }
        quote = self.fetch(_index_chart_payload(meta, timestamps=[], closes=[]))
        self.assertEqual(quote["previous_close"], 7349.16)
        self.assertEqual(quote["change_pct"], -0.42)


class BacktestValidationTests(unittest.TestCase):
    @staticmethod
    def synthetic_daily(bars=180):
        closes = [100.0 + i * 0.5 for i in range(162)]
        for _ in range(12):
            closes.append(closes[-1] * 0.99)
        for _ in range(6):
            closes.append(closes[-1])
        closes = closes[:bars]
        start = datetime(2024, 1, 2, 12, tzinfo=timezone.utc)
        timestamps = [int((start + timedelta(days=i)).timestamp()) for i in range(len(closes))]
        opens = [closes[0]] + closes[:-1]
        return {
            "currency": "USD",
            "timestamps": timestamps,
            "opens": opens,
            "highs": [max(o, c) * 1.005 for o, c in zip(opens, closes)],
            "lows": [min(o, c) * 0.995 for o, c in zip(opens, closes)],
            "closes": closes,
            "volumes": [1_000_000] * len(closes),
        }

    def test_cost_is_applied_only_to_directional_recommendations(self):
        data = self.synthetic_daily()
        free = backtest.run_backtest("AAPL", data=data, cost_bps=0)
        costly = backtest.run_backtest("AAPL", data=data, cost_bps=100)
        self.assertTrue(free["evaluations"])
        self.assertTrue(any(row["recommendation"] != "HOLD"
                            for row in free["evaluations"]))
        self.assertEqual(len(free["evaluations"]), len(costly["evaluations"]))
        for gross_row, net_row in zip(free["evaluations"], costly["evaluations"]):
            self.assertEqual(gross_row["index"], net_row["index"])
            self.assertEqual(gross_row["recommendation"], net_row["recommendation"])
            self.assertEqual(gross_row["gross_forward_return"],
                             net_row["gross_forward_return"])
            self.assertEqual(gross_row["forward_return"],
                             gross_row["gross_forward_return"])
            expected = (gross_row["gross_forward_return"]
                        if gross_row["recommendation"] == "HOLD"
                        else round(gross_row["gross_forward_return"] - 1.0, 4))
            self.assertAlmostEqual(net_row["forward_return"], expected, places=4)

    def test_split_folds_is_contiguous_and_complete(self):
        evaluations = [{"index": i, "date": f"2024-01-{i + 1:02d}"} for i in range(10)]
        folds = backtest.split_folds(evaluations, 4)
        self.assertEqual([len(group) for group in folds], [3, 3, 2, 2])
        flat = [row for group in folds for row in group]
        self.assertEqual(flat, evaluations)
        for group in folds:
            indices = [row["index"] for row in group]
            self.assertEqual(indices, list(range(indices[0], indices[0] + len(indices))))
        self.assertEqual(backtest.split_folds(evaluations, 1), [evaluations])

    def test_summarize_uses_net_forward_return(self):
        evaluations = [{
            "recommendation": "BUY",
            "confidence": 60,
            "forward_return": -0.05,
            "gross_forward_return": 0.05,
        }]
        summary = backtest.summarize(evaluations)
        self.assertEqual(summary["recommendations"]["BUY"]["count"], 1)
        self.assertEqual(summary["recommendations"]["BUY"]["hit_rate"], 0.0)
        self.assertEqual(summary["recommendations"]["BUY"]["avg_forward_return"], -0.05)

    def test_run_backtest_returns_fold_results(self):
        result = backtest.run_backtest("AAPL", data=self.synthetic_daily(), folds=4)
        fold_results = result["fold_results"]
        self.assertEqual(len(fold_results), 4)
        for index, fold in enumerate(fold_results, start=1):
            self.assertEqual(fold["fold"], index)
            self.assertTrue(fold["start_date"])
            self.assertTrue(fold["end_date"])
            self.assertLessEqual(fold["start_date"], fold["end_date"])
            self.assertIn("results", fold)
            self.assertIn("baseline", fold["results"])


if __name__ == "__main__":
    unittest.main()
