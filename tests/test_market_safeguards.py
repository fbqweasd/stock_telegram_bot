import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import database
import market_calendar
import market_safeguards
import stock_api
import toss_api
from market_safeguards import MarketGuardMonitor
from scheduler import AlertScheduler, _prediction_hit
from telegram_bot import TelegramBot


KST_NOW = datetime(2026, 11, 20, 10, 0)
ET_NOW = datetime(2026, 11, 19, 20, 0)


def korea_payload(items=None):
    if items is None:
        items = [
            {"cd": "KOSPI", "nv": 488553, "cr": -4.91, "ms": "OPEN"},
            {"cd": "KOSDAQ", "nv": 65293, "cr": -4.66, "ms": "OPEN"},
            {"cd": "KPI200", "nv": 75746, "cr": -5.27, "ms": "OPEN"},
            {"cd": "FUT", "nv": 75525, "cr": -5.12, "ms": "OPEN"},
            {"cd": "KOSPI200", "nv": 1, "cr": 0.0, "ms": "OPEN"},
        ]
    return json.dumps({"result": {"areas": [{"datas": items}]}})


def korea_quotes(**overrides):
    quotes = {
        "KOSPI": {"value": 4885.53, "change_pct": -4.91, "status": "OPEN"},
        "KOSDAQ": {"value": 650.0, "change_pct": -4.0, "status": "OPEN"},
        "KPI200": {"value": 780.0, "change_pct": -2.0, "status": "OPEN"},
        "FUT": {"value": 775.0, "change_pct": -2.0, "status": "OPEN"},
    }
    quotes.update(overrides)
    return quotes


def cb_quotes(**overrides):
    quotes = korea_quotes(
        KOSPI={"value": 2300.0, "change_pct": -8.2, "status": "OPEN"})
    quotes.update(overrides)
    return quotes


class KoreaFetchTests(unittest.TestCase):
    def test_compact_values_are_restored(self):
        with patch("market_safeguards.market_indices._make_request",
                   return_value=korea_payload()) as fetch:
            quotes = market_safeguards.fetch_korea_guard_quotes()

        self.assertEqual(set(quotes), {"KOSPI", "KOSDAQ", "KPI200", "FUT"})
        self.assertEqual(quotes["KOSPI"]["value"], 4885.53)
        self.assertEqual(quotes["KOSPI"]["change_pct"], -4.91)
        self.assertEqual(quotes["KOSPI"]["status"], "OPEN")
        self.assertAlmostEqual(quotes["FUT"]["value"], 755.25)
        fetch.assert_called_once()

    def test_failures_return_empty(self):
        for response in (None, "", "not json", json.dumps({"result": {}}),
                         json.dumps({"result": {"areas": []}})):
            with self.subTest(response=response):
                with patch("market_safeguards.market_indices._make_request",
                           return_value=response):
                    self.assertEqual(market_safeguards.fetch_korea_guard_quotes(), {})

    def test_broken_item_is_skipped(self):
        items = [{"cd": "KOSPI", "cr": -4.91, "ms": "OPEN"},
                 {"cd": "KOSDAQ", "nv": "x", "cr": -4.66}]
        with patch("market_safeguards.market_indices._make_request",
                   return_value=korea_payload(items)):
            self.assertEqual(market_safeguards.fetch_korea_guard_quotes(), {})


class USFetchTests(unittest.TestCase):
    def test_wraps_yahoo_quote(self):
        quote = {"value": 7175.83, "change_pct": -2.02, "previous_close": 7323.63}
        with patch("market_safeguards.market_indices._fetch_yahoo_quote",
                   return_value=quote) as fetch:
            self.assertEqual(market_safeguards.fetch_us_guard_quote(), {"SP500": quote})
        fetch.assert_called_once_with("^GSPC", "S&P 500")

    def test_failure_returns_empty(self):
        with patch("market_safeguards.market_indices._fetch_yahoo_quote",
                   return_value=None):
            self.assertEqual(market_safeguards.fetch_us_guard_quote(), {})


class KoreaMonitorTests(unittest.TestCase):
    def test_circuit_breaker_requires_one_minute_and_repeats(self):
        monitor = MarketGuardMonitor()
        quotes = cb_quotes()
        self.assertEqual(monitor.poll(quotes, KST_NOW, ET_NOW, monotonic_now=0), [])

        events = monitor.poll(quotes, KST_NOW, ET_NOW, monotonic_now=61)
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["key"], "2026-11-20:KR:CB:KOSPI:1")
        self.assertEqual(events[0]["threshold"], 8.0)
        self.assertFalse(events[0]["cutoff"])

        again = monitor.poll(quotes, KST_NOW, ET_NOW, monotonic_now=62)
        self.assertEqual([e["key"] for e in again], ["2026-11-20:KR:CB:KOSPI:1"])

    def test_level_change_restarts_confirmation(self):
        monitor = MarketGuardMonitor()
        monitor.poll(cb_quotes(), KST_NOW, ET_NOW, monotonic_now=0)
        monitor.poll(cb_quotes(), KST_NOW, ET_NOW, monotonic_now=61)

        deeper = cb_quotes(KOSPI={"value": 2100.0, "change_pct": -15.2,
                                 "status": "OPEN"})
        self.assertEqual(monitor.poll(deeper, KST_NOW, ET_NOW, monotonic_now=61), [])
        events = monitor.poll(deeper, KST_NOW, ET_NOW, monotonic_now=122)
        self.assertEqual(events[0]["key"], "2026-11-20:KR:CB:KOSPI:2")
        self.assertEqual(events[0]["threshold"], 15.0)

    def test_closed_market_is_not_a_candidate(self):
        monitor = MarketGuardMonitor(confirm_seconds=0)
        closed = korea_quotes(KOSPI={"value": 2300.0, "change_pct": -8.2,
                                     "status": "CLOSE"})
        self.assertEqual(monitor.poll(closed, KST_NOW, ET_NOW, monotonic_now=0), [])

    def test_cutoff_after_1450_kst(self):
        monitor = MarketGuardMonitor(confirm_seconds=0)
        late = datetime(2026, 11, 20, 14, 55)
        events = monitor.poll(cb_quotes(), late, ET_NOW, monotonic_now=0)
        self.assertTrue(events[0]["cutoff"])
        alert = market_safeguards.format_event_alert(events[0])
        self.assertIn("장 종료 40분 전", alert)

    def test_level_three_keeps_acting_after_cutoff(self):
        monitor = MarketGuardMonitor(confirm_seconds=0)
        late = datetime(2026, 11, 20, 14, 55)
        quotes = korea_quotes(KOSPI={"value": 1800.0, "change_pct": -20.5,
                                    "status": "OPEN"})
        events = monitor.poll(quotes, late, ET_NOW, monotonic_now=0)
        self.assertEqual(events[0]["level"], 3)
        self.assertFalse(events[0]["cutoff"])

    def test_sidecar_directions(self):
        for change_pct, direction, word in ((-5.2, "DOWN", "매도"), (5.2, "UP", "매수")):
            with self.subTest(change_pct=change_pct):
                monitor = MarketGuardMonitor(confirm_seconds=0)
                quotes = korea_quotes(FUT={"value": 755.0, "change_pct": change_pct,
                                           "status": "OPEN"})
                events = monitor.poll(quotes, KST_NOW, ET_NOW, monotonic_now=0)
                self.assertEqual(events[0]["key"], f"2026-11-20:KR:SIDECAR:{direction}")
                self.assertEqual(events[0]["subject"], "FUT")
                alert = market_safeguards.format_event_alert(events[0])
                self.assertIn(f"{word} 사이드카", alert)

    def test_sidecar_below_threshold(self):
        monitor = MarketGuardMonitor(confirm_seconds=0)
        quotes = korea_quotes(FUT={"value": 755.0, "change_pct": -4.99,
                                   "status": "OPEN"})
        self.assertEqual(monitor.poll(quotes, KST_NOW, ET_NOW, monotonic_now=0), [])

    def test_missing_change_pct_is_skipped(self):
        monitor = MarketGuardMonitor(confirm_seconds=0)
        quotes = korea_quotes(KOSPI={"value": 2300.0, "status": "OPEN"})
        self.assertEqual(monitor.poll(quotes, KST_NOW, ET_NOW, monotonic_now=0), [])

    def test_pending_is_cleared_on_new_day(self):
        monitor = MarketGuardMonitor()
        monitor.poll(cb_quotes(), KST_NOW, ET_NOW, monotonic_now=0)
        next_day = datetime(2026, 11, 23, 10, 0)
        events = monitor.poll(cb_quotes(), next_day, ET_NOW, monotonic_now=61)
        self.assertEqual(events, [])


class USMonitorTests(unittest.TestCase):
    def poll(self, change_pct, now_et=ET_NOW, level=None):
        monitor = MarketGuardMonitor()
        quotes = {"SP500": {"value": 6000.0, "change_pct": change_pct}}
        return monitor.poll(quotes, KST_NOW, now_et, monotonic_now=0)

    def test_levels_alert_immediately(self):
        for change_pct, level in ((-7.1, 1), (-13.1, 2), (-20.1, 3)):
            with self.subTest(change_pct=change_pct):
                events = self.poll(change_pct)
                self.assertEqual(events[0]["level"], level)
                self.assertEqual(events[0]["key"], f"2026-11-19:US:MWCB:{level}")

    def test_below_threshold_is_silent(self):
        self.assertEqual(self.poll(-6.9), [])

    def test_cutoff_after_1525_et(self):
        late = datetime(2026, 11, 19, 15, 30)
        events = self.poll(-7.1, now_et=late)
        self.assertTrue(events[0]["cutoff"])
        self.assertIn("15:25 ET", market_safeguards.format_event_alert(events[0]))

        level3 = self.poll(-20.1, now_et=late)
        self.assertFalse(level3[0]["cutoff"])

    def test_early_close_session_and_cutoff(self):
        early_close_day = datetime(2026, 11, 27, 12, 30)
        self.assertTrue(market_safeguards.is_us_session(early_close_day))
        self.assertFalse(market_safeguards.is_us_session(
            datetime(2026, 11, 27, 13, 30)))
        self.assertFalse(market_safeguards.is_us_session(
            datetime(2026, 12, 24, 13, 30)))

        quotes = {"SP500": {"value": 6000.0, "change_pct": -7.1}}
        at_1230 = market_safeguards._candidates(
            quotes, KST_NOW, datetime(2026, 11, 27, 12, 30))
        self.assertTrue(at_1230["US:MWCB"]["cutoff"])
        at_1220 = market_safeguards._candidates(
            quotes, KST_NOW, datetime(2026, 11, 27, 12, 20))
        self.assertFalse(at_1220["US:MWCB"]["cutoff"])
        level3 = market_safeguards._candidates(
            {"SP500": {"value": 6000.0, "change_pct": -20.1}},
            KST_NOW, datetime(2026, 11, 27, 12, 30))
        self.assertFalse(level3["US:MWCB"]["cutoff"])


class FormatTests(unittest.TestCase):
    def test_circuit_breaker_alert_content(self):
        event = {
            "key": "2026-11-20:KR:CB:KOSPI:1", "market": "KR", "kind": "CB",
            "subject": "KOSPI", "level": 1, "threshold": 8.0, "direction": "DOWN",
            "value": 2300.0, "change_pct": -8.2, "detected_at": KST_NOW,
            "timezone": "KST", "cutoff": False,
        }
        alert = market_safeguards.format_event_alert(event)
        self.assertIn("한국 서킷브레이커 1단계 기준 도달", alert)
        self.assertIn("2,300.00 (-8.20%)", alert)
        self.assertIn("-8% 이상 하락", alert)
        self.assertIn("20분간 매매거래 중단", alert)
        self.assertIn("실제 발동·해제", alert)

    def test_us_alert_mentions_delay(self):
        event = {
            "key": "2026-11-19:US:MWCB:2", "market": "US", "kind": "MWCB",
            "subject": "SP500", "level": 2, "threshold": 13.0, "direction": "DOWN",
            "value": 6000.0, "change_pct": -13.1, "detected_at": ET_NOW,
            "timezone": "ET", "cutoff": False,
        }
        alert = market_safeguards.format_event_alert(event)
        self.assertIn("미국 서킷브레이커 2단계 기준 도달", alert)
        self.assertIn("15분 이상 거래 중단", alert)
        self.assertIn("지연 시세", alert)

    def test_status_report_distances_and_failures(self):
        quotes = {"KOSPI": {"value": 4885.53, "change_pct": -4.91, "status": "OPEN"},
                  "FUT": {"value": 755.25, "change_pct": -5.12, "status": "OPEN"},
                  "SP500": {"value": 7175.83, "change_pct": -2.02}}
        report = market_safeguards.format_status_report(quotes, KST_NOW, ET_NOW)
        self.assertIn("🛡️ 시장 안전장치 현황", report)
        self.assertIn("• KOSPI 4,885.53 (-4.91%) CB 1단계(-8%)까지 3.09%p", report)
        self.assertIn("• KOSDAQ: 조회 실패", report)
        self.assertIn("🔴 매도 사이드카 기준 도달", report)
        self.assertIn("• S&P 500 7,175.83 (-2.02%) CB 1단계(-7%)까지 4.98%p", report)

    def test_status_report_session_labels(self):
        weekend = datetime(2026, 11, 21, 10, 0)
        report = market_safeguards.format_status_report({}, weekend, weekend)
        self.assertIn("🇰🇷 한국 (휴장)", report)
        self.assertIn("🇺🇸 미국 (휴장)", report)
        during = datetime(2026, 11, 20, 10, 0)
        self.assertIn("🇰🇷 한국 (장중)",
                      market_safeguards.format_status_report({}, during, ET_NOW))
        self.assertIn("🇺🇸 미국 (데이장)",
                      market_safeguards.format_status_report({}, weekend, ET_NOW))


class SchedulerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_patch = patch.object(database, "DB_PATH",
                                     str(Path(self.temp.name) / "test.db"))
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        database.init_db()
        database.add_subscription(1, "AAPL")
        database.add_subscription(2, "MSFT")

        self.bot = Mock()
        self.bot.send_message.return_value = 123
        self.scheduler = AlertScheduler(self.bot)
        self.scheduler.safeguard_monitor = MarketGuardMonitor(confirm_seconds=0)

        self.patches = [
            patch("market_calendar.get_korea_now", return_value=KST_NOW),
            patch("market_calendar.get_us_eastern_now", return_value=ET_NOW),
            patch("market_safeguards.fetch_korea_guard_quotes",
                  return_value=cb_quotes()),
            patch("market_safeguards.fetch_us_guard_quote", return_value={}),
            patch("market_moves.fetch_fx_quote", return_value=None),
        ]
        self.mocks = [p.start() for p in self.patches]
        for p in self.patches:
            self.addCleanup(p.stop)
        self.kr_fetch, self.us_fetch = self.mocks[2], self.mocks[3]

    def test_once_per_chat_and_across_restart(self):
        self.scheduler._check_market_safeguards()
        self.assertEqual(self.bot.send_message.call_count, 2)
        self.scheduler._check_market_safeguards()
        self.assertEqual(self.bot.send_message.call_count, 2)
        for chat_id in (1, 2):
            self.assertTrue(database.has_sent_market_event(
                chat_id, "2026-11-20:KR:CB:KOSPI:1"))

        restarted = AlertScheduler(self.bot)
        restarted.safeguard_monitor = MarketGuardMonitor(confirm_seconds=0)
        restarted._check_market_safeguards()
        self.assertEqual(self.bot.send_message.call_count, 2)

    def test_off_chat_is_skipped(self):
        database.set_chat_alert_level(2, "OFF")
        self.scheduler._check_market_safeguards()
        self.assertEqual(self.bot.send_message.call_count, 1)
        self.assertFalse(database.has_sent_market_event(
            2, "2026-11-20:KR:CB:KOSPI:1"))

    def test_closed_sessions_skip_network(self):
        with patch("market_calendar.get_korea_now",
                   return_value=datetime(2026, 11, 21, 10, 0)), \
             patch("market_calendar.get_us_eastern_now",
                   return_value=datetime(2026, 11, 20, 20, 0)):
            self.scheduler._check_market_safeguards()
        self.kr_fetch.assert_not_called()
        self.us_fetch.assert_not_called()
        self.bot.send_message.assert_not_called()

    def test_send_failure_retries_next_poll(self):
        self.bot.send_message.return_value = None
        self.scheduler._check_market_safeguards()
        self.assertFalse(database.has_sent_market_event(
            1, "2026-11-20:KR:CB:KOSPI:1"))

        self.bot.send_message.return_value = 123
        self.scheduler.safeguard_monitor = MarketGuardMonitor(confirm_seconds=0)
        self.scheduler._check_market_safeguards()
        self.assertTrue(database.has_sent_market_event(
            1, "2026-11-20:KR:CB:KOSPI:1"))


class TelegramHandlerTests(unittest.TestCase):
    def test_events_command_sends_report_and_removes_loading(self):
        bot = TelegramBot()
        bot.send_message = Mock(return_value=999)
        bot.delete_message = Mock()
        quotes = korea_quotes(FUT={"value": 755.25, "change_pct": -5.12,
                                   "status": "OPEN"})
        with patch("market_safeguards.fetch_korea_guard_quotes", return_value=quotes), \
             patch("market_safeguards.fetch_us_guard_quote", return_value={}), \
             patch("market_calendar.get_korea_now", return_value=KST_NOW), \
             patch("market_calendar.get_us_eastern_now", return_value=ET_NOW):
            bot._handle_events(1)

        bot.delete_message.assert_called_once_with(1, 999)
        final_text = bot.send_message.call_args_list[-1].args[1]
        self.assertIn("시장 안전장치 현황", final_text)
        self.assertIn("매도 사이드카 기준 도달", final_text)


class HighBreakoutAlertTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_patch = patch.object(database, "DB_PATH",
                                     str(Path(self.temp.name) / "test.db"))
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        database.init_db()
        self.ticker = "005930.KS"
        database.add_subscription(1, self.ticker)
        self.bot = Mock()
        self.bot.send_message.return_value = 123
        self.scheduler = AlertScheduler(self.bot)

    def test_all_time_high_breakout_sends_alert(self):
        stock_data = {
            "current_price": 110.0,
            "name": "Samsung Electronics",
            "currency": "KRW",
        }
        highs = {
            "all_time_high": 100.0,
            "all_time_high_date": "2026-01-01",
            "week52_high": 100.0,
            "week52_high_date": "2026-01-01",
            "session_high": None,
        }
        with patch("stock_api.fetch_highs_data", return_value=highs), \
                patch.object(toss_api, "market_local_date_str",
                             return_value="2026-01-02"):
            self.scheduler._check_stock_high_breakouts(self.ticker, stock_data)

        self.bot.send_message.assert_called_once()
        message = self.bot.send_message.call_args.args[1]
        self.assertIn("역대 최고가 돌파", message)
        self.assertTrue(database.has_sent_high_breakout_alert(
            1, self.ticker, "ALL_TIME_HIGH", "2026-01-02"))


class USMarketCloseQuoteTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_patch = patch.object(database, "DB_PATH",
                                     str(Path(self.temp.name) / "test.db"))
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        database.init_db()
        database.add_subscription(1, "AAPL")
        self.bot = Mock()
        self.bot.send_message.return_value = 123
        self.scheduler = AlertScheduler(self.bot)
        self.now_et = datetime(2026, 11, 20, 16, 5)
        self.date_str = "2026-11-20"

    def _run_close_check(self, quote_time):
        data = {"indices": {
            "sp500": {"value": 5000.0, "quote_time": quote_time},
            "nasdaq": {"value": 16000.0, "quote_time": quote_time},
            "dow": {"value": 38000.0, "quote_time": quote_time},
        }}
        with patch.object(market_calendar, "get_us_eastern_now",
                          return_value=self.now_et), \
                patch.object(market_calendar, "is_us_trading_day",
                             return_value=True), \
                patch.object(market_calendar, "is_us_early_close_day",
                             return_value=False), \
                patch("market_indices.fetch_all_indices", return_value=data), \
                patch("market_indices.format_us_market_close_report",
                      return_value="US close report"):
            self.scheduler._check_us_market_close_alert()

    def test_pre_close_quote_is_rejected(self):
        pre_close = market_calendar._us_et_naive_to_epoch(
            datetime(2026, 11, 20, 15, 59))
        self._run_close_check(pre_close)

        self.bot.send_message.assert_not_called()
        self.assertFalse(database.has_sent_market_summary(
            1, "US_CLOSE", self.date_str))

    def test_post_close_quote_sends_summary(self):
        post_close = market_calendar._us_et_naive_to_epoch(
            datetime(2026, 11, 20, 16, 5))
        self._run_close_check(post_close)

        self.bot.send_message.assert_called_once()
        self.assertEqual(self.bot.send_message.call_args.args[1], "US close report")
        self.assertTrue(database.has_sent_market_summary(
            1, "US_CLOSE", self.date_str))


class SessionExtremesMergeTests(unittest.TestCase):
    def setUp(self):
        self.scheduler = AlertScheduler(Mock())

    def test_extremes_accumulate_without_mutating_input(self):
        first = {"alert_key_date": "2026-01-02", "alert_session": "DAY",
                 "session_high": 105.0, "session_low": 105.0}
        second = {"alert_key_date": "2026-01-02", "alert_session": "DAY",
                  "session_high": 98.0, "session_low": 98.0}
        third = {"alert_key_date": "2026-01-02", "alert_session": "DAY",
                 "session_high": 107.5, "session_low": 107.5}

        merged = self.scheduler._merge_session_extremes("AAPL", first)
        self.assertEqual((merged["session_high"], merged["session_low"]),
                         (105.0, 105.0))
        self.assertEqual((first["session_high"], first["session_low"]),
                         (105.0, 105.0))

        merged = self.scheduler._merge_session_extremes("AAPL", second)
        self.assertEqual((merged["session_high"], merged["session_low"]),
                         (105.0, 98.0))
        self.assertEqual((second["session_high"], second["session_low"]),
                         (98.0, 98.0))

        merged = self.scheduler._merge_session_extremes("AAPL", third)
        self.assertEqual((merged["session_high"], merged["session_low"]),
                         (107.5, 98.0))
        self.assertEqual((third["session_high"], third["session_low"]),
                         (107.5, 107.5))

    def test_new_date_or_session_starts_fresh(self):
        day = {"alert_key_date": "2026-01-02", "alert_session": "DAY",
               "session_high": 120.0, "session_low": 90.0}
        self.scheduler._merge_session_extremes("AAPL", day)

        next_day = {"alert_key_date": "2026-01-03", "alert_session": "DAY",
                    "session_high": 100.0, "session_low": 100.0}
        merged = self.scheduler._merge_session_extremes("AAPL", next_day)
        self.assertEqual((merged["session_high"], merged["session_low"]),
                         (100.0, 100.0))

        other_session = {"alert_key_date": "2026-01-03", "alert_session": "POST",
                         "session_high": 101.0, "session_low": 101.0}
        merged = self.scheduler._merge_session_extremes("AAPL", other_session)
        self.assertEqual((merged["session_high"], merged["session_low"]),
                         (101.0, 101.0))


class AddTradingDaysTests(unittest.TestCase):
    def test_us_christmas_holiday_and_weekend(self):
        self.assertEqual(
            market_calendar.add_trading_days("2026-12-24", 1, "US"),
            "2026-12-28")

    def test_kr_christmas_holiday_and_weekend(self):
        self.assertEqual(
            market_calendar.add_trading_days("2026-12-24", 1, "KR"),
            "2026-12-28")

    def test_weekend_skip_and_date_input(self):
        self.assertEqual(
            market_calendar.add_trading_days("2026-12-18", 1, "US"),
            "2026-12-21")
        self.assertEqual(
            market_calendar.add_trading_days(datetime(2026, 12, 18), 2, "US"),
            "2026-12-22")


class PredictionHistoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_patch = patch.object(database, "DB_PATH",
                                     str(Path(self.temp.name) / "test.db"))
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        database.init_db()

    def test_lifecycle_upsert_outcome_and_stats(self):
        self.assertTrue(database.record_prediction(
            " aapl ", "daily", "BUY", 70, 2.5, 100.0,
            "2026-01-02", 5, "2026-01-09", currency="USD"))
        pending = database.get_unevaluated_predictions()
        self.assertEqual(len(pending), 1)
        row = pending[0]
        self.assertEqual(row["ticker"], "AAPL")
        self.assertIsNone(row["evaluated_at"])
        self.assertIsNone(row["hit"])

        # Same (ticker, timeframe, basis_date) upserts instead of duplicating.
        self.assertTrue(database.record_prediction(
            "AAPL", "daily", "SELL", 55, -1.5, 101.0,
            "2026-01-02", 5, "2026-01-09", currency="USD"))
        pending = database.get_unevaluated_predictions()
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["id"], row["id"])
        self.assertEqual(pending[0]["recommendation"], "SELL")
        self.assertEqual(pending[0]["confidence"], 55)
        self.assertEqual(pending[0]["score"], -1.5)
        self.assertEqual(pending[0]["basis_price"], 101.0)

        self.assertTrue(database.record_prediction_outcome(
            row["id"], 95.0, -6.03, 1))
        self.assertEqual(database.get_unevaluated_predictions(), [])
        with database.get_connection() as conn:
            stored = conn.execute(
                "SELECT evaluated_at, outcome_price, forward_return_pct, hit "
                "FROM prediction_history WHERE id = ?", (row["id"],)).fetchone()
        self.assertTrue(stored[0])
        self.assertEqual(stored[1], 95.0)
        self.assertEqual(stored[2], -6.03)
        self.assertEqual(stored[3], 1)

        # Second row in the same group aggregates count/hit_rate/avg.
        database.record_prediction(
            "AAPL", "daily", "SELL", 60, -2.0, 100.0,
            "2026-01-03", 5, "2026-01-10", currency="USD")
        second = database.get_unevaluated_predictions()[0]
        database.record_prediction_outcome(second["id"], 90.0, -10.9, 0)

        # Pending row stays out of evaluated aggregates.
        database.record_prediction(
            "MSFT", "daily", "BUY", 65, 1.5, 200.0,
            "2026-01-05", 5, "2026-01-12", currency="USD")

        stats = database.get_prediction_stats(days=90)
        self.assertEqual(stats["pending"], 1)
        self.assertEqual(stats["evaluated"], 2)
        self.assertEqual(len(stats["rows"]), 1)
        summary = stats["rows"][0]
        self.assertEqual(summary["timeframe"], "daily")
        self.assertEqual(summary["recommendation"], "SELL")
        self.assertEqual(summary["count"], 2)
        self.assertEqual(summary["hit_count"], 1)
        self.assertEqual(summary["hit_rate"], 50.0)
        self.assertAlmostEqual(summary["avg_forward_return"], -8.465)


class PredictionHitTests(unittest.TestCase):
    def test_directional_and_hold_rules(self):
        self.assertTrue(_prediction_hit("BUY", 0.1))
        self.assertFalse(_prediction_hit("BUY", 0.0))
        self.assertTrue(_prediction_hit("STRONG BUY", 1.0))
        self.assertTrue(_prediction_hit("SELL", -0.1))
        self.assertFalse(_prediction_hit("STRONG SELL", 1.0))
        self.assertTrue(_prediction_hit("HOLD", 2.5))
        self.assertFalse(_prediction_hit("HOLD", -2.6))


class PredictionEvaluationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_patch = patch.object(database, "DB_PATH",
                                     str(Path(self.temp.name) / "test.db"))
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        database.init_db()
        self.bot = Mock()
        self.bot.send_message.return_value = 123
        self.scheduler = AlertScheduler(self.bot)

    def _insert(self, ticker="AAPL", due="2026-12-21", basis=100.0,
                recommendation="BUY", timeframe="daily"):
        database.record_prediction(
            ticker, timeframe, recommendation, 70, 2.0, basis,
            "2026-12-18", 5, due, currency="USD")
        return database.get_unevaluated_predictions()[0]["id"]

    def test_due_prediction_evaluated_with_cost_and_hit(self):
        pid = self._insert()
        with patch.object(
                toss_api, "market_local_date_str", return_value="2026-12-23"), \
                patch.object(stock_api, "_get_daily_data",
                             return_value={"timestamps": [0], "closes": [110.0]}) as fetch:
            self.scheduler._evaluate_due_predictions()

        fetch.assert_called_once_with("AAPL")
        self.assertEqual(database.get_unevaluated_predictions(), [])
        with database.get_connection() as conn:
            stored = conn.execute(
                "SELECT evaluated_at, outcome_price, forward_return_pct, hit "
                "FROM prediction_history WHERE id = ?", (pid,)).fetchone()
        self.assertTrue(stored[0])
        self.assertEqual(stored[1], 110.0)
        self.assertAlmostEqual(stored[2], 9.9)
        self.assertEqual(stored[3], 1)

    def test_future_due_date_is_skipped(self):
        self._insert(due="2026-12-30")
        with patch.object(toss_api, "market_local_date_str",
                          return_value="2026-12-23"), \
                patch.object(stock_api, "_get_daily_data") as fetch:
            self.scheduler._evaluate_due_predictions()

        fetch.assert_not_called()
        self.assertEqual(len(database.get_unevaluated_predictions()), 1)

    def test_due_today_skipped_while_us_session_open(self):
        self._insert(due="2026-12-23")
        with patch.object(toss_api, "market_local_date_str",
                          return_value="2026-12-23"), \
                patch.object(market_calendar, "get_us_eastern_now",
                             return_value=datetime(2026, 12, 23, 12, 0)), \
                patch.object(stock_api, "_get_daily_data") as fetch:
            self.scheduler._evaluate_due_predictions()

        fetch.assert_not_called()
        self.assertEqual(len(database.get_unevaluated_predictions()), 1)

    def test_due_today_evaluated_after_us_close(self):
        self._insert(due="2026-12-23")
        with patch.object(toss_api, "market_local_date_str",
                          return_value="2026-12-23"), \
                patch.object(market_calendar, "get_us_eastern_now",
                             return_value=datetime(2026, 12, 23, 17, 0)), \
                patch.object(stock_api, "_get_daily_data",
                             return_value={"timestamps": [0], "closes": [105.0]}) as fetch:
            self.scheduler._evaluate_due_predictions()

        fetch.assert_called_once_with("AAPL")
        self.assertEqual(database.get_unevaluated_predictions(), [])

    def test_falls_back_to_live_price_when_daily_data_missing(self):
        pid = self._insert(due="2026-12-23")
        with patch.object(toss_api, "market_local_date_str",
                          return_value="2026-12-23"), \
                patch.object(market_calendar, "get_us_eastern_now",
                             return_value=datetime(2026, 12, 23, 17, 0)), \
                patch.object(stock_api, "_get_daily_data", return_value=None), \
                patch.object(stock_api, "fetch_current_price_only",
                             return_value={"price": 105.0}):
            self.scheduler._evaluate_due_predictions()

        self.assertEqual(database.get_unevaluated_predictions(), [])
        with database.get_connection() as conn:
            stored = conn.execute(
                "SELECT outcome_price, hit FROM prediction_history WHERE id = ?",
                (pid,)).fetchone()
        self.assertEqual(stored[0], 105.0)
        self.assertEqual(stored[1], 1)


class AccuracyHandlerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.db_patch = patch.object(database, "DB_PATH",
                                     str(Path(self.temp.name) / "test.db"))
        self.db_patch.start()
        self.addCleanup(self.db_patch.stop)
        database.init_db()

    def test_report_lists_timeframes_recommendations_and_hit_rates(self):
        database.record_prediction(
            "AAPL", "daily", "BUY", 70, 2.5, 100.0,
            "2026-12-01", 5, "2026-12-08", currency="USD")
        daily = database.get_unevaluated_predictions()[0]
        database.record_prediction_outcome(daily["id"], 110.0, 9.9, 1)
        database.record_prediction(
            "005930.KS", "short", "SELL", 60, -2.0, 70000.0,
            "2026-12-02", 1, "2026-12-03", currency="KRW")
        short = database.get_unevaluated_predictions()[0]
        database.record_prediction_outcome(short["id"], 71000.0, 1.33, 0)

        bot = TelegramBot()
        bot.send_message = Mock(return_value=1)
        bot._handle_accuracy(1)

        text = bot.send_message.call_args.args[1]
        self.assertIn("예측 적중률 (최근 90일 · 거래비용 0.10% 반영)", text)
        self.assertIn("평가 완료: <b>2건</b>", text)
        self.assertIn("평가 대기: <b>0건</b>", text)
        self.assertIn("일봉", text)
        self.assertIn("5분봉", text)
        self.assertIn("BUY", text)
        self.assertIn("SELL", text)
        self.assertIn("100.0%", text)
        self.assertIn("0.0%", text)
        self.assertIn("평균 수익률", text)

    def test_report_with_no_evaluated_rows(self):
        bot = TelegramBot()
        bot.send_message = Mock(return_value=1)
        bot._handle_accuracy(1)

        text = bot.send_message.call_args.args[1]
        self.assertIn("아직 평가된 예측이 없습니다", text)
        self.assertIn("평가 대기", text)


if __name__ == "__main__":
    unittest.main()
