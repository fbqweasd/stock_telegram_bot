import json
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import database
import market_safeguards
from market_safeguards import MarketGuardMonitor
from scheduler import AlertScheduler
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
        report = market_safeguards.format_status_report({}, weekend, ET_NOW)
        self.assertIn("🇰🇷 한국 (휴장)", report)
        self.assertIn("🇺🇸 미국 (장 마감)", report)
        during = datetime(2026, 11, 20, 10, 0)
        self.assertIn("🇰🇷 한국 (장중)",
                      market_safeguards.format_status_report({}, during, ET_NOW))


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


if __name__ == "__main__":
    unittest.main()
