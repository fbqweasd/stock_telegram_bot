import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import Mock, patch

import database
import market_moves
from market_safeguards import MarketGuardMonitor
from scheduler import AlertScheduler

NOW = datetime(2026, 11, 20, 11, 20)
ET_NOW = datetime(2026, 11, 19, 21, 20)


def index(change_pct, status="OPEN"):
    return {"value": 2512.3, "change": -61.8, "change_pct": change_pct, "status": status}


def fx(change_pct, date="2026-11-20 11:19:00"):
    return {"value": 1452.0, "change": 8.7, "change_pct": change_pct, "quote_date": date}


class FindMovesTests(unittest.TestCase):
    def keys(self, **quotes):
        return [m["key"] for m in market_moves.find_moves(quotes, NOW).values()]

    def test_threshold_and_direction(self):
        self.assertEqual(self.keys(KOSPI=index(-2.0), KOSDAQ=index(2.1)),
                         ["2026-11-20:KR:MOVE:KOSPI:DOWN", "2026-11-20:KR:MOVE:KOSDAQ:UP"])
        self.assertEqual(self.keys(KOSPI=index(-1.99), USDKRW=fx(1.99)), [])

    def test_stale_quotes_are_ignored(self):
        self.assertEqual(self.keys(KOSPI=index(-3, "CLOSE"),
                                   USDKRW=fx(3, "2026-11-19 20:00:00")), [])

    def test_fx_move(self):
        self.assertEqual(self.keys(USDKRW=fx(2.3)), ["2026-11-20:KR:MOVE:USDKRW:UP"])

    def test_message(self):
        moves = market_moves.find_moves({"KOSPI": index(-2.4), "USDKRW": fx(0.6)}, NOW)
        self.assertEqual(
            market_moves.format_move_alert(moves["KR:MOVE:KOSPI"]),
            "📉 <b>한국장 급락 알림</b>\n"
            "<b>코스피</b>가 전일보다 <b>2.40%</b> 하락 중입니다.\n"
            "현재 2,512.30 (-61.80) · 11:20 기준\n"
            "원/달러 1,452원 (+0.60%)")


class SchedulerMoveTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.quotes = {}
        for p in (
            patch.object(database, "DB_PATH", str(Path(temp.name) / "test.db")),
            patch("market_calendar.get_korea_now", return_value=NOW),
            patch("market_calendar.get_us_eastern_now", return_value=ET_NOW),
            patch("market_safeguards.fetch_korea_guard_quotes",
                  side_effect=lambda: dict(self.quotes)),
            patch("market_moves.fetch_fx_quote", side_effect=lambda: self.fx),
        ):
            p.start()
            self.addCleanup(p.stop)
        self.fx = None
        database.init_db()
        database.add_subscription(1, "AAPL")
        self.bot = Mock()
        self.bot.send_message.return_value = 123
        self.scheduler = AlertScheduler(self.bot)

    def check(self, confirm_seconds=0):
        self.scheduler.move_monitor = MarketGuardMonitor(
            confirm_seconds, find_candidates=market_moves.find_moves)
        self.scheduler._check_market_safeguards()

    def test_each_subject_and_direction_once_a_day(self):
        self.quotes = {"KOSPI": index(-2.4)}
        self.check()
        self.check()
        self.assertEqual(self.bot.send_message.call_count, 1)

        # 이미 급락 알림이 나간 날에도 다른 대상·반대 방향은 알립니다.
        self.quotes = {"KOSPI": index(2.2), "KOSDAQ": index(-2.4)}
        self.check()
        self.assertEqual(self.bot.send_message.call_count, 3)

    def test_brief_spike_is_not_sent(self):
        self.quotes = {"KOSPI": index(-2.4)}
        self.check(confirm_seconds=60)
        self.bot.send_message.assert_not_called()

    def test_fx_alert_survives_index_fetch_failure(self):
        self.fx = fx(2.3)
        self.check()
        self.assertIn("원/달러 환율 급등", self.bot.send_message.call_args.args[1])


if __name__ == "__main__":
    unittest.main()
