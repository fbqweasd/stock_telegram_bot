import html
import math
import time
import threading
from datetime import datetime, timedelta, time as dt_time
import price_alerts
from concurrent.futures import ThreadPoolExecutor, as_completed
from config import CHECK_INTERVAL, PRICE_CHECK_INTERVAL, MARKET_GUARD_INTERVAL
import database
import stock_api
import toss_api
import indicators
import predictor
import market_indices
import market_calendar
import weekly_report
import market_events
import market_safeguards

KOREA_CLOSE_RETRY_SECONDS = 300
MAX_KOREA_CLOSE_ATTEMPTS = 8
WEEKLY_REPORT_LAST_WEEKDAY = 1  # 월요일, 화요일까지 보정 전송
WEEKLY_REPORT_START_HOUR = 8
PREDICTION_COST_BPS = 10.0
PREDICTION_HORIZON_DAYS = {"daily": 5, "short": 1, "weekly": 20, "alert": 5}
DIRECTIONAL_RECOMMENDATIONS = ("BUY", "STRONG BUY", "SELL", "STRONG SELL")


def _prediction_hit(recommendation, forward_return_pct):
    """Whether a recommendation's evaluated return counts as a hit."""
    rec = str(recommendation or "").strip().upper()
    if rec in ("BUY", "STRONG BUY"):
        return forward_return_pct > 0
    if rec in ("SELL", "STRONG SELL"):
        return forward_return_pct < 0
    if rec == "HOLD":
        return abs(forward_return_pct) <= 2.5
    return False


class AlertScheduler:
    def __init__(self, bot_instance):
        self.bot = bot_instance
        self.is_running = False
        self.scheduler_thread = None
        self.price_thread = None
        self.korea_close_thread = None
        self.weekly_events_thread = None
        self.market_guard_thread = None
        self.safeguard_monitor = market_safeguards.MarketGuardMonitor()
        self._stop_event = threading.Event()
        self.last_korea_market_close_alert_date = None
        self._korea_close_attempt_date = None
        self._korea_close_attempts = 0
        self._korea_close_last_attempt = None
        self._last_prune_date = None
        self.weekly_report_thread = None
        self._session_extremes = {}

    def start(self):
        """Start the background alert scheduler thread."""
        if self.is_running:
            return
        self.is_running = True
        self._stop_event.clear()
        self.price_thread = threading.Thread(
            target=self._run_price_loop, daemon=True, name="price-alerts")
        self.price_thread.start()
        self.scheduler_thread = threading.Thread(target=self._run_loop, daemon=True)
        self.korea_close_thread = threading.Thread(
            target=self._run_korea_close_loop, daemon=True, name="korea-market-close"
        )
        self.korea_close_thread.start()
        self.weekly_events_thread = threading.Thread(
            target=self._run_weekly_events_loop, daemon=True, name="weekly-market-events"
        )
        self.weekly_events_thread.start()
        self.market_guard_thread = threading.Thread(
            target=self._run_market_guard_loop, daemon=True, name="market-safeguards")
        self.market_guard_thread.start()
        self.weekly_report_thread = threading.Thread(
            target=self._run_weekly_report_loop, daemon=True, name="weekly-report")
        self.weekly_report_thread.start()
        self.scheduler_thread.start()
        print("Alert Scheduler Thread Started.")

    def stop(self):
        """Stop the background alert scheduler."""
        self.is_running = False
        self._stop_event.set()
        print("Stopping Alert Scheduler...")

    def _run_loop(self):
        """Main loop for periodic stock indicator checks."""
        if self._stop_event.wait(10):
            return
        
        while self.is_running:
            try:
                self._maybe_prune_history()
                self._evaluate_due_predictions()
                self._check_us_market_close_alert()
                self._check_extreme_market_conditions()
                self._check_index_high_breakouts()
                
                print("⏳ Periodic stock check sequence initiated...")
                self._check_all_subscribed_stocks()
                print("✅ Periodic stock check complete.")
            except Exception as e:
                print(f"Error in Alert Scheduler Loop: {e}")
                
            self._stop_event.wait(CHECK_INTERVAL)

    def _run_price_loop(self):
        """Price alerts must not wait for slow reports or technical analysis."""
        while not self._stop_event.is_set():
            started = time.monotonic()
            try:
                self._check_price_alerts()
            except Exception as exc:
                print(f"Error in price alert scheduler: {exc}")
            self._stop_event.wait(max(1, PRICE_CHECK_INTERVAL - (time.monotonic() - started)))

    def _check_price_alerts(self):
        candidates = {}
        for ticker in database.get_unique_tickers():
            if not self._is_ticker_price_alert_active(ticker):
                continue
            subscribers = database.get_subscribers_for_ticker(ticker)
            if self._allowed_chats(subscribers, is_important=True):
                candidates[ticker] = subscribers
        if not candidates:
            return
        with ThreadPoolExecutor(max_workers=min(4, len(candidates))) as pool:
            futures = {pool.submit(stock_api.fetch_price_alert_snapshot, t): t for t in candidates}
            for future in as_completed(futures):
                if self._stop_event.is_set():
                    return
                ticker = futures[future]
                try:
                    data = future.result()
                    if data:
                        data = self._merge_session_extremes(ticker, data)
                        self._check_price_change_alerts(ticker, data["current_price"],
                            data["currency"], candidates[ticker], data)
                except Exception as exc:
                    print(f"Error fetching price alerts for {ticker}: {exc}")

    def _korea_close_wait_seconds(self):
        """KST 15:30까지 대기하되 시스템 시각을 최소 1분마다 재확인합니다."""
        now = market_calendar.get_korea_now()
        if (self.last_korea_market_close_alert_date == now.strftime("%Y-%m-%d")
                or not market_calendar.is_korea_trading_day(now)):
            return 60.0
        close_at = now.replace(hour=15, minute=30, second=0, microsecond=0)
        return min(60.0, max(0.0, (close_at - now).total_seconds()))

    def _run_korea_close_loop(self):
        """일반 종목 스캔과 독립적으로 15:30에 조회하고 미확인 시 10초 뒤 재시도."""
        while not self._stop_event.is_set():
            try:
                delay = self._korea_close_wait_seconds()
                if delay > 0:
                    self._stop_event.wait(delay)
                    continue
                self._check_korea_market_close_alert()
            except Exception as e:
                print(f"Error in Korea market close scheduler: {e}")
            # 네트워크 조회가 진행 중이면 겹쳐서 실행하지 않습니다.
            self._stop_event.wait(10)

    def _run_market_guard_loop(self):
        """시장 안전장치(사이드카·서킷브레이커)를 MARKET_GUARD_INTERVAL 주기로 감시합니다."""
        while not self._stop_event.is_set():
            started = time.monotonic()
            try:
                self._check_market_safeguards()
            except Exception as exc:
                print(f"Error in market safeguard scheduler: {exc}")
            self._stop_event.wait(
                max(1, MARKET_GUARD_INTERVAL - (time.monotonic() - started))
            )

    def _check_market_safeguards(self):
        now_kst = market_calendar.get_korea_now()
        now_et = market_calendar.get_us_eastern_now()
        kr_open = market_safeguards.is_korea_session(now_kst)
        us_open = market_safeguards.is_us_session(now_et)
        if not (kr_open or us_open):
            return

        subscriptions = database.get_all_subscriptions()
        if not subscriptions:
            return
        recipients = self._allowed_chats(
            {chat_id for chat_id, _ in subscriptions}, is_market_wide=True)
        if not recipients:
            return

        quotes = {}
        if kr_open:
            quotes.update(market_safeguards.fetch_korea_guard_quotes())
        if us_open:
            quotes.update(market_safeguards.fetch_us_guard_quote())
        if not quotes:
            return

        events = self.safeguard_monitor.poll(quotes, now_kst, now_et)
        if not events:
            return

        for event in events:
            text = market_safeguards.format_event_alert(event)
            for chat_id in recipients:
                if database.has_sent_market_event(chat_id, event["key"]):
                    continue
                try:
                    if self._send_alert_with_topic(chat_id, text) is not None:
                        database.record_market_event_send(chat_id, event["key"])
                except Exception as exc:
                    print(f"Error sending market safeguard alert to {chat_id}: {exc}")

    def _weekly_events_wait_seconds(self):
        now = market_calendar.get_korea_now()
        if now.weekday() == 0 and now.hour < 8:
            due = now.replace(hour=8, minute=0, second=0, microsecond=0)
            return min(60.0, (due - now).total_seconds())
        return 60.0

    def _run_weekly_events_loop(self):
        """Independent clock: send at Monday 08:00 KST; retry until midnight."""
        while not self._stop_event.is_set():
            try:
                self._check_weekly_events()
            except Exception as exc:
                print(f"Error in weekly market events scheduler: {exc}")
            self._stop_event.wait(self._weekly_events_wait_seconds())

    def _check_weekly_events(self):
        now = market_calendar.get_korea_now()
        if now.weekday() != 0 or now.hour < 8:
            return
        week_start = now.date().isoformat()
        recipients = [chat_id for chat_id in self._allowed_chats(
            {chat_id for chat_id, _ in database.get_all_subscriptions()}, is_market_wide=True)
            if not database.has_sent_weekly_events(chat_id, week_start)]
        if not recipients:
            return
        report = market_events.format_weekly_events(market_events.fetch_weekly_events(now))
        for chat_id in recipients:
            try:
                if self._send_alert_with_topic(chat_id, report) is not None:
                    database.record_weekly_events_send(chat_id, week_start)
            except Exception as exc:
                print(f"Error sending weekly events to {chat_id}: {exc}")

    def _allowed_chats(self, chat_ids, is_market_wide=False, is_important=False):
        """Filter chat ids by their alert level with a single DB round-trip."""
        chat_ids = list(dict.fromkeys(chat_ids))
        levels = database.get_alert_levels(chat_ids)
        return [chat_id for chat_id in chat_ids
                if database.level_allows(levels.get(chat_id, "ALL"),
                                         is_market_wide=is_market_wide,
                                         is_important=is_important)]

    def _send_alert_with_topic(self, chat_id, text):
        """
        Send message to saved topic, fallback to General if topic fails.
        Returns message_id on success, None on failure.
        """
        topic_id = database.get_chat_topic(chat_id)
        sent = self.bot.send_message(chat_id, text, message_thread_id=topic_id)
        if sent is None:
            if topic_id is not None:
                print(f"Topic {topic_id} failed; retrying without topic (chat: {chat_id})")
                sent = self.bot.send_message(chat_id, text)
            else:
                print(f"Alert delivery failed (chat: {chat_id})")
        return sent

    def _run_weekly_report_loop(self):
        """월요일 08:00 이후부터 화요일까지, 전송 기록이 없으면 재시도한다."""
        while not self._stop_event.is_set():
            try:
                self._check_weekly_report()
            except Exception as exc:
                print(f"Error in weekly report scheduler: {exc}")
            self._stop_event.wait(60)

    def _maybe_prune_history(self):
        today = market_calendar.get_korea_now().strftime("%Y-%m-%d")
        if self._last_prune_date == today:
            return
        self._last_prune_date = today
        deleted_before = database.prune_history()
        print(f"🧹 Alert history pruned (older than {deleted_before}).")

    def _is_evaluation_session_closed(self, ticker):
        """True once the ticker's market regular session has closed for the day."""
        if toss_api.is_korean_ticker(ticker):
            return market_calendar.get_korea_now().time() >= dt_time(15, 30)
        now_et = market_calendar.get_us_eastern_now()
        session = market_calendar.get_us_market_session(now_et).get("session")
        if session == "CLOSED":
            return True
        close_hour = 13 if market_calendar.is_us_early_close_day(now_et) else 16
        return now_et.time() >= dt_time(close_hour, 0)

    def _evaluate_due_predictions(self):
        """Evaluate predictions whose trading-day horizon has elapsed."""
        predictions = database.get_unevaluated_predictions(limit=100)
        if not predictions:
            return

        now = time.time()
        due_by_ticker = {}
        for row in predictions:
            ticker = row["ticker"]
            today = toss_api.market_local_date_str(now, ticker)
            due_date = row["due_date"]
            if not due_date or due_date > today:
                continue
            # On the due date itself, wait for that market's regular close.
            if due_date == today and not self._is_evaluation_session_closed(ticker):
                continue
            due_by_ticker.setdefault(ticker, []).append(row)
        if not due_by_ticker:
            return

        evaluated = 0
        for ticker, rows in due_by_ticker.items():
            today = toss_api.market_local_date_str(now, ticker)
            closes_by_date = {}
            daily = None
            try:
                daily = stock_api._get_daily_data(ticker)
            except Exception as exc:
                print(f"Prediction evaluation daily fetch failed for {ticker}: {exc}")
            if daily:
                for ts, close in zip(daily.get("timestamps", []), daily.get("closes", [])):
                    if (isinstance(close, (int, float)) and not isinstance(close, bool)
                            and close > 0):
                        closes_by_date[toss_api.market_local_date_str(ts, ticker)] = close
            fallback_price = None
            if not daily:
                try:
                    price_info = stock_api.fetch_current_price_only(ticker)
                except Exception as exc:
                    print(f"Prediction evaluation price fetch failed for {ticker}: {exc}")
                    price_info = None
                fallback_price = (price_info or {}).get("price")
                if (not isinstance(fallback_price, (int, float))
                        or isinstance(fallback_price, bool) or fallback_price <= 0):
                    fallback_price = None

            for row in rows:
                basis_price = row["basis_price"]
                if (not isinstance(basis_price, (int, float))
                        or isinstance(basis_price, bool) or basis_price <= 0):
                    continue
                due_date = row["due_date"]
                price = closes_by_date.get(due_date)
                if price is None and due_date < today and daily and daily.get("closes"):
                    # 기한 지난 예측만 최근 확정 종가로 보완합니다. 당일은 종가 확정을 기다립니다.
                    price = daily["closes"][-1]
                if price is None:
                    price = fallback_price
                if (not isinstance(price, (int, float)) or isinstance(price, bool)
                        or price <= 0):
                    continue
                forward_return_pct = (price / basis_price - 1) * 100
                recommendation = str(row["recommendation"] or "").strip().upper()
                if recommendation in DIRECTIONAL_RECOMMENDATIONS:
                    forward_return_pct -= PREDICTION_COST_BPS / 100.0
                hit = _prediction_hit(recommendation, forward_return_pct)
                database.record_prediction_outcome(
                    row["id"], price, round(forward_return_pct, 4), 1 if hit else 0)
                evaluated += 1

        if evaluated:
            print(f"📈 Evaluated {evaluated} due prediction(s).")

    def _check_weekly_report(self):
        """월요일 08:00부터 화요일까지, 아직 전송하지 않은 채팅에 리포트를 보낸다."""
        now_kst = market_calendar.get_korea_now()
        monday = now_kst.date() - timedelta(days=now_kst.weekday())
        if now_kst.weekday() > WEEKLY_REPORT_LAST_WEEKDAY:
            return
        if now_kst.weekday() == 0 and now_kst.hour < WEEKLY_REPORT_START_HOUR:
            return

        # 리포트는 지난주 월요일을 키로 저장합니다. 조회 전에 수신자를 확인합니다.
        week_start = (monday - timedelta(days=7)).isoformat()
        recipients = [chat_id for chat_id in self._allowed_chats(
            {chat_id for chat_id, _ in database.get_all_subscriptions()}, is_market_wide=True)
            if not database.has_sent_weekly_report(chat_id, week_start)]
        if not recipients:
            return

        try:
            print("📊 Sending weekly market report...")

            # 채팅과 무관한 데이터는 1회만 조회하고, 종목 목록은 채팅별로 분리
            base = weekly_report.fetch_weekly_report_base()
            if base.get("week_start") != week_start:
                print("Skipping weekly report with an unexpected week_start")
                return

            for chat_id in recipients:
                try:
                    data = weekly_report.fetch_weekly_report_data(chat_id, base=base)
                    report_text = weekly_report.format_weekly_report(data)
                    sent = self._send_alert_with_topic(chat_id, report_text)
                    if sent is not None:
                        database.record_weekly_report_send(chat_id, week_start)
                except Exception as exc:
                    print(f"Error sending weekly report to {chat_id}: {exc}")

            print(f"✅ Weekly market report sent successfully. (Week: {week_start})")

        except Exception as e:
            print(f"Error sending weekly market report: {e}")

    @staticmethod
    def _is_final_us_close_quote(quote, close_ts):
        """종가 확정 시각 이후의 유효한 지수 시세인지 확인합니다."""
        if not isinstance(quote, dict):
            return False
        value = quote.get("value")
        quote_time = quote.get("quote_time")
        if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
            return False
        if isinstance(quote_time, bool) or not isinstance(quote_time, (int, float)):
            return False
        return quote_time >= close_ts

    def _check_us_market_close_alert(self):
        """
        미국장 마감 후 (미국 동부 기준 16:00~23:59) 시장 요약 알림을 전송합니다.
        채팅별로 미국 거래일 1회만 전송하며, 휴장일에는 전송하지 않습니다.
        """
        now_et = market_calendar.get_us_eastern_now()
        today_str = now_et.strftime("%Y-%m-%d")
        hour = now_et.hour

        # 미국 동부 시간 16:00 이후에만 전송 (정규장 마감 이후 요약)
        if hour < 16:
            return

        # 휴장일(주말/미국 공휴일)에는 알림을 보내지 않음
        if not market_calendar.is_us_trading_day(now_et):
            print("📅 오늘은 미국 시장 휴장일입니다. 마감 요약 알림을 건너뜁니다.")
            return

        recipients = [chat_id for chat_id in self._allowed_chats(
            {chat_id for chat_id, _ in database.get_all_subscriptions()}, is_market_wide=True)
            if not database.has_sent_market_summary(chat_id, "US_CLOSE", today_str)]
        if not recipients:
            return

        try:
            print("🇺🇸 Sending US market close summary...")

            data = market_indices.fetch_all_indices()
            indices = data.get("indices") or {}
            close_hour = 13 if market_calendar.is_us_early_close_day(now_et) else 16
            close_ts = market_calendar._us_et_naive_to_epoch(
                datetime.strptime(today_str, "%Y-%m-%d").replace(hour=close_hour)
            )
            valid = sum(
                1 for key in ("sp500", "nasdaq", "dow")
                if self._is_final_us_close_quote(indices.get(key), close_ts)
            )
            if valid < 2:
                print("US index quotes are not final; retrying next cycle.")
                return

            report_text = market_indices.format_us_market_close_report(data)

            failed = False
            for chat_id in recipients:
                sent = self._send_alert_with_topic(chat_id, report_text)
                if sent is None:
                    failed = True
                    continue
                database.record_market_summary_send(chat_id, "US_CLOSE", today_str)

            print("✅ US market close summary sent successfully." if not failed
                  else "US market close summary partially sent; retrying failed chats.")

        except Exception as e:
            print(f"Error sending US market close summary: {e}")

    def _check_korea_market_close_alert(self):
        """
        한국장 마감 후 (한국 시간 15:30 이후) 종가 확인 시 시장 요약을 전송합니다.
        채팅별로 한국 거래일 1회만 전송하며, 실패한 채팅만 다음 주기에 재시도합니다.
        """
        now_kst = market_calendar.get_korea_now()
        today_str = now_kst.strftime("%Y-%m-%d")
        hour = now_kst.hour

        if today_str != self._korea_close_attempt_date:
            self._korea_close_attempt_date = today_str
            self._korea_close_attempts = 0

        # 종가 반영이 늦어져도 당일에는 다음 주기에 계속 재시도합니다.
        if hour == 15:
            if now_kst.minute < 30:
                return
        elif hour < 15:
            return

        if not market_calendar.is_korea_trading_day(now_kst):
            print("📅 오늘은 한국 시장 휴장일입니다. 마감 요약 알림을 건너뜁니다.")
            return

        recipients = [chat_id for chat_id in self._allowed_chats(
            {chat_id for chat_id, _ in database.get_all_subscriptions()}, is_market_wide=True)
            if not database.has_sent_market_summary(chat_id, "KR_CLOSE", today_str)]
        if not recipients:
            return

        try:
            print("🇰🇷 Sending Korea market close summary...")

            if self._korea_close_attempts >= MAX_KOREA_CLOSE_ATTEMPTS:
                return
            if (self._korea_close_last_attempt is not None
                    and now_kst - self._korea_close_last_attempt
                    < timedelta(seconds=KOREA_CLOSE_RETRY_SECONDS)):
                return
            self._korea_close_attempts += 1
            self._korea_close_last_attempt = now_kst

            data = market_indices.fetch_korea_market_close_data(today_str)
            if not data:
                print("Korea market closing prices are not ready; retrying next cycle.")
                return

            report_text = market_indices.format_korea_market_close_report(data)

            failed = False
            for chat_id in recipients:
                sent = self._send_alert_with_topic(chat_id, report_text)
                if sent is None:
                    failed = True
                    continue
                database.record_market_summary_send(chat_id, "KR_CLOSE", today_str)

            if failed:
                print("Korea market close summary partially sent; retrying failed chats.")
            else:
                self.last_korea_market_close_alert_date = today_str
                print("✅ Korea market close summary sent successfully.")

        except Exception as e:
            print(f"Error sending Korea market close summary: {e}")

    def _check_extreme_market_conditions(self):
        """
        극단적 시장 조건을 체크하고 알림을 전송합니다.
        - VIX 25 이상 경계 / 30 이상 공포, ±10% 급등락
        - 공포탐욕지수 15/25/75/85 경계
        - 미국·한국 주요 지수 ±2% 급등락
        - 환율 ±2%, 미국 10년물 ±0.1%p, 달러 인덱스 ±1%
        채팅별로 한국 거래일 1회만 전송합니다.
        """
        now_kst = market_calendar.get_korea_now()
        today_str = now_kst.strftime("%Y-%m-%d")
        hour = now_kst.hour

        # 장 시간 중에만 체크 (한국 시간 9:00~16:00)
        if hour < 9 or hour >= 16:
            return

        if not market_calendar.is_korea_trading_day(now_kst):
            return

        recipients = [chat_id for chat_id in self._allowed_chats(
            {chat_id for chat_id, _ in database.get_all_subscriptions()}, is_market_wide=True)
            if not database.has_sent_market_summary(chat_id, "EXTREME", today_str)]
        if not recipients:
            return

        try:
            data = market_indices.fetch_all_indices()
            data["indices"].update(market_indices.fetch_korea_market_indices())

            extreme_alerts = market_indices.check_extreme_conditions(data)
            if not extreme_alerts:
                return

            alert_text = "<b>🚨 극단적 시장 조건 감지</b>\n"
            alert_text += f"⏱ 시간: <code>{now_kst.strftime('%Y-%m-%d %H:%M')}</code>\n"
            alert_text += "━━━━━━━━━━━━━━━━━━━\n\n"
            for _alert_type, message in extreme_alerts:
                alert_text += f"{message}\n"

            sent_chats = 0
            for chat_id in recipients:
                sent = self._send_alert_with_topic(chat_id, alert_text)
                if sent is None:
                    continue
                database.record_market_summary_send(chat_id, "EXTREME", today_str)
                sent_chats += 1

            print(f"⚠️ Extreme market alert: {len(extreme_alerts)} conditions to {sent_chats} chats.")

        except Exception as e:
            print(f"Error checking extreme market conditions: {e}")

    def _check_index_high_breakouts(self):
        """
        주요 지수(S&P 500, NASDAQ, DOW, KOSPI, KOSDAQ)의
        역대 최고가 또는 52주 최고가 돌파를 감지하고 알림을 전송합니다.
        동일한 (지수, 유형) 조합은 시장 현지 날짜 기준 하루에 1번만 전송합니다.
        휴장일(주말/공휴일)에는 실시간 조회를 하지 않습니다.
        """
        # 구독자가 없으면 스킵
        if not database.get_all_subscriptions():
            return

        # 휴장일(주말/공휴일)에는 실시간 조회를 하지 않음
        now_kst = market_calendar.get_korea_now()
        now_et = market_calendar.get_us_eastern_now()
        if not market_calendar.is_korea_trading_day(now_kst) and not market_calendar.is_us_trading_day(now_et):
            print("📅 오늘은 한국/미국 시장 모두 휴장일입니다. 지수 최고치 조회를 건너뜁니다.")
            return

        today_kst = now_kst.strftime("%Y-%m-%d")
        today_et = now_et.strftime("%Y-%m-%d")

        try:
            # 지수 최고치 데이터 가져오기
            highs_data = market_indices.fetch_all_index_highs()
            if not highs_data:
                return

            # 현재가와 당일 고가 중 더 높은 값을 돌파 판정에 사용
            current_prices = {}
            for key, idx_data in market_indices.fetch_market_indices().items():
                values = [v for v in (idx_data.get("value"), idx_data.get("day_high"))
                          if isinstance(v, (int, float)) and v > 0]
                current_prices[key] = max(values) if values else None
            for key, idx_data in market_indices.fetch_korea_market_indices().items():
                values = [v for v in (idx_data.get("value"), idx_data.get("day_high"))
                          if isinstance(v, (int, float)) and v > 0]
                current_prices[key] = max(values) if values else None

            # 최고치 돌파 감지
            breakouts = market_indices.check_index_high_breakouts(highs_data, current_prices)
            if not breakouts:
                return

            def alert_date(breakout):
                return today_kst if breakout["key"] in ("kospi", "kosdaq") else today_et

            all_subscriptions = database.get_all_subscriptions()
            recipients = []
            for chat_id, _ticker in all_subscriptions:
                if chat_id not in recipients:
                    recipients.append(chat_id)

            sent_chats = 0
            allowed = set(self._allowed_chats(recipients, is_market_wide=True))
            for chat_id in recipients:
                if chat_id not in allowed:
                    continue

                pending = [
                    breakout for breakout in breakouts
                    if not database.has_sent_high_breakout_alert(
                        chat_id, f"INDEX:{breakout['key']}", breakout["type"], alert_date(breakout))
                ]
                if not pending:
                    continue

                alert_text = "<b>🏆 지수 최고치 돌파 알림</b>\n"
                alert_text += f"⏱ 시간: <code>{now_kst.strftime('%Y-%m-%d %H:%M')}</code>\n"
                alert_text += "━━━━━━━━━━━━━━━━━━━\n\n"
                for breakout in pending:
                    alert_text += f"{breakout['message']}\n"

                sent = self._send_alert_with_topic(chat_id, alert_text)
                if sent is None:
                    continue
                for breakout in pending:
                    database.record_high_breakout_alert(
                        chat_id, f"INDEX:{breakout['key']}", breakout["type"],
                        alert_date(breakout), breakout["breakout_price"])
                sent_chats += 1

            print(f"🏆 Index high breakout alert sent: {len(breakouts)} breakouts to {sent_chats} chats.")

        except Exception as e:
            print(f"Error checking index high breakouts: {e}")

    def _check_stock_high_breakouts(self, ticker, stock_data):
        """
        개별 종목의 역대 최고가 또는 52주 최고가 돌파를 감지하고 알림을 전송합니다.
        당일 고가(session_high)를 현재가와 함께 돌파 판정에 사용하고,
        동일한 (티커, 유형) 조합은 시장 현지 날짜 기준 하루에 1번만 전송합니다.
        """
        current_price = stock_data.get("current_price")
        if current_price is None or current_price <= 0:
            return

        # 구독자 확인
        subscribers = database.get_subscribers_for_ticker(ticker)
        if not subscribers:
            return

        levels = database.get_alert_levels(subscribers)
        today_str = toss_api.market_local_date_str(time.time(), ticker)

        try:
            # 최고치 데이터 가져오기
            highs_data = stock_api.fetch_highs_data(ticker)
            if not highs_data:
                return

            session_high = highs_data.get("session_high")
            candidates = [v for v in (current_price, session_high)
                          if isinstance(v, (int, float)) and v > 0]
            breakout_price = max(candidates) if candidates else current_price

            stock_name = html.escape(str(stock_data.get("name", ticker)))
            ticker_safe = html.escape(str(ticker))
            currency = html.escape(str(stock_data.get("currency", "USD")))
            session_line = (
                f"📊 당일 고가: {session_high:.2f} {currency}\n"
                if isinstance(session_high, (int, float)) and session_high > 0 else ""
            )

            # 역대 최고가 돌파 체크
            all_time_high = highs_data.get("all_time_high")
            all_time_high_date = highs_data.get("all_time_high_date")

            if all_time_high is not None and breakout_price > all_time_high:
                pct_above = ((breakout_price - all_time_high) / all_time_high) * 100
                alert_text = (
                    f"<b>🏆 [{stock_name}] ({ticker_safe}) 역대 최고가 돌파!</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━\n"
                    f"💵 최근 확인가: <b>{current_price:.2f} {currency}</b>\n"
                    f"{session_line}"
                    f"📈 기존 역대 최고가: {all_time_high:.2f} {currency} ({all_time_high_date or 'N/A'})\n"
                    f"📊 돌파 폭: <b>+{pct_above:.2f}%</b>"
                )

                for chat_id in subscribers:
                    # 알람 수신 수준 확인 (개별 종목 중요 알림)
                    if not database.level_allows(levels.get(chat_id, "ALL"), is_important=True):
                        continue
                    if database.has_sent_high_breakout_alert(chat_id, ticker, "ALL_TIME_HIGH", today_str):
                        continue

                    sent = self._send_alert_with_topic(chat_id, alert_text)
                    if sent is None:
                        continue
                    database.record_high_breakout_alert(
                        chat_id, ticker, "ALL_TIME_HIGH", today_str, breakout_price)

            # 52주 최고가 돌파 체크 (역대 최고가와 다를 때만)
            week52_high = highs_data.get("week52_high")
            week52_high_date = highs_data.get("week52_high_date")

            if week52_high is not None and breakout_price > week52_high:
                # 역대 최고가도 돌파한 경우에는 52주 알림은 생략 (중복 방지)
                if all_time_high is not None and breakout_price > all_time_high:
                    return

                pct_above = ((breakout_price - week52_high) / week52_high) * 100
                alert_text = (
                    f"<b>📈 [{stock_name}] ({ticker_safe}) 52주 최고가 돌파!</b>\n"
                    f"━━━━━━━━━━━━━━━━━━━\n"
                    f"💵 최근 확인가: <b>{current_price:.2f} {currency}</b>\n"
                    f"{session_line}"
                    f"📈 기존 52주 최고가: {week52_high:.2f} {currency} ({week52_high_date or 'N/A'})\n"
                    f"📊 돌파 폭: <b>+{pct_above:.2f}%</b>"
                )

                for chat_id in subscribers:
                    # 알람 수신 수준 확인 (개별 종목 중요 알림)
                    if not database.level_allows(levels.get(chat_id, "ALL"), is_important=True):
                        continue
                    if database.has_sent_high_breakout_alert(chat_id, ticker, "WEEK52_HIGH", today_str):
                        continue

                    sent = self._send_alert_with_topic(chat_id, alert_text)
                    if sent is None:
                        continue
                    database.record_high_breakout_alert(
                        chat_id, ticker, "WEEK52_HIGH", today_str, breakout_price)

        except Exception as e:
            print(f"Error checking high breakouts for {ticker}: {e}")

    def _is_ticker_session_started(self, ticker):
        """정규장이 시작된 뒤인지 확인합니다 (마감 후에도 True)."""
        ticker_upper = ticker.upper()
        if ticker_upper.endswith(".KS") or ticker_upper.endswith(".KQ"):
            now = market_calendar.get_korea_now()
            return (now.hour, now.minute) >= (9, 0)
        now = market_calendar.get_us_eastern_now()
        return (now.hour, now.minute) >= (9, 30)

    def _is_ticker_price_alert_active(self, ticker):
        """
        가격 변동 알림을 감시할 활성 시간대인지 확인합니다.
        - 한국 주식: 한국 거래일
        - 미국 주식: 데이장(전날 20:00 ET~04:00 ET)·프리·정규·애프터마켓
          (일요일 20:00 ET = 월요일 낮 한국 시간 데이장 포함)
        """
        ticker_upper = ticker.upper()
        if ticker_upper.endswith(".KS") or ticker_upper.endswith(".KQ"):
            return market_calendar.is_korea_trading_day()
        return market_calendar.is_us_price_alert_active()

    def _is_ticker_trading_day(self, ticker):
        """
        티커가 한국 주식(.KS/.KQ)인지 미국 주식인지 판별하여
        해당 시장의 거래일(휴장일 아님)인지 확인합니다.
        """
        ticker_upper = ticker.upper()
        if ticker_upper.endswith(".KS") or ticker_upper.endswith(".KQ"):
            # 한국 주식 → 한국 시장 거래일 확인
            return market_calendar.is_korea_trading_day()
        # 미국 주식 (기본) → 미국 시장 거래일 확인
        return market_calendar.is_us_trading_day()

    def _check_all_subscribed_stocks(self):
        """
        Gathers unique tickers, processes indicators, and sends alerts if events trigger.
        휴장일(주말/공휴일)에는 실시간 조회를 하지 않습니다.
        """
        # Get all tickers subscribed by at least one user
        tickers = database.get_unique_tickers()
        if not tickers:
            print("No subscriptions active. Skipping market scan.")
            return

        # Filter before the batch request so closed markets never trigger a quote fetch.
        tickers = [ticker for ticker in tickers if self._is_ticker_trading_day(ticker)]
        if not tickers:
            return

        # 토스증권 Open API 설정 시: 전체 종목의 현재가를 배치 요청 1회로 미리 조회 (속도 최적화)
        price_cache = None
        if toss_api.is_configured():
            price_cache = stock_api.fetch_current_prices_batch(tickers)
            print(f"⚡ Toss OpenAPI: 현재가 {len(price_cache)}/{len(tickers)} 종목 배치 조회 완료")

        for ticker in tickers:
            try:
                stock_data = stock_api.fetch_stock_data(ticker, price_cache=price_cache)
                if not stock_data:
                    print(f"Skipping {ticker} scan - could not retrieve stock data.")
                    continue

                # 신고가 알림은 직전 완료 세션 기준이므로 장전에도 유효합니다.
                self._check_stock_high_breakouts(ticker, stock_data)

                # 일봉 기술 신호는 정규장 시작 전에는 보내지 않습니다.
                if self._is_ticker_session_started(ticker):
                    self._process_ticker_alerts(ticker, stock_data)
                # Yahoo Finance 사용 시에만 API 요청 제한을 피하기 위한 쿨다운 유지
                # (토스 Open API는 초당 15~20회 허용이라 종목 간 대기가 불필요함)
                if not toss_api.is_configured():
                    time.sleep(1)
            except Exception as e:
                print(f"Error processing scan for {ticker}: {e}")

    def _process_ticker_alerts(self, ticker, stock_data):
        """
        Evaluates technical criteria for a single ticker and alerts subscribers.
        Also checks price change % alerts.
        """
        # 시장 현지 날짜 - 기술적 신호 하루 1회 제한에 사용
        today_str = toss_api.market_local_date_str(time.time(), ticker)

        closes = stock_data["closes"]
        current_price = stock_data["current_price"]
        currency = html.escape(str(stock_data["currency"]))

        # Get all users subscribed to this specific ticker
        subscribers = database.get_subscribers_for_ticker(ticker)
        if not subscribers:
            return

        # --- 1. Price Change % Alerts (works even with minimal data) ---
        # Price alerts are handled exclusively by the independent price worker.
        if len(closes) < 21:
            return

        # Basic validation for technical indicators
        # 121개 이상 필요: 120일 이평선 계산 가능
        # 그보다 적으면 60일/120일 이평선 알림은 건너뛰고 20일선 알림만 처리
        has_long_sma_data = len(closes) >= 121

        # Calculate indicators
        upper_bands, middle_bands, lower_bands = indicators.calculate_bollinger_bands(closes, period=20)
        rsi_list = indicators.calculate_rsi(closes, period=14)
        sma_60_list = indicators.calculate_sma(closes, period=60) if has_long_sma_data else None
        sma_120_list = indicators.calculate_sma(closes, period=120) if has_long_sma_data else None

        # Get latest and previous data points
        price_now = current_price
        price_prev = closes[-2]

        bb_upper_now, bb_middle_now, bb_lower_now = upper_bands[-1], middle_bands[-1], lower_bands[-1]
        bb_upper_prev, bb_middle_prev, bb_lower_prev = upper_bands[-2], middle_bands[-2], lower_bands[-2]

        rsi_now = rsi_list[-1]
        rsi_prev = rsi_list[-2]

        # 60일/120일 이평선 최신값 (데이터 충분할 때만)
        sma60_now = sma_60_list[-1] if sma_60_list else None
        sma60_prev = sma_60_list[-2] if sma_60_list and len(sma_60_list) >= 2 else None
        sma120_now = sma_120_list[-1] if sma_120_list else None
        sma120_prev = sma_120_list[-2] if sma_120_list and len(sma_120_list) >= 2 else None

        # Verify no calculated values are None
        if None in (bb_upper_now, bb_middle_now, bb_lower_now, bb_upper_prev, bb_middle_prev, bb_lower_prev, rsi_now, rsi_prev):
            return

        # Define alert event conditions
        events = {}

        # 1. Bollinger Band Lower Breach (Strong Buy Potential)
        if price_prev > bb_lower_prev and price_now <= bb_lower_now:
            events["BB_LOWER_BREACH"] = {
                "title": "⚡ 볼린저 밴드 하단 이탈 (매수 찬스)",
                "msg": f"현재가(<b>{price_now:.2f} {currency}</b>)가 볼린저 밴드 하단선(<b>{bb_lower_now:.2f}</b>)을 하향 돌파했습니다. 과매도 반등 가능성이 있습니다.",
                "type": "BB_LOWER"
            }
        # Clear signal when it returns inside bands
        elif price_now > bb_lower_now:
            self._clear_event_for_all(subscribers, ticker, "BB_LOWER")

        # 2. Bollinger Band Upper Breach (Strong Sell Potential)
        if price_prev < bb_upper_prev and price_now >= bb_upper_now:
            events["BB_UPPER_BREACH"] = {
                "title": "⚠️ 볼린저 밴드 상단 돌파 (과열 경보)",
                "msg": f"현재가(<b>{price_now:.2f} {currency}</b>)가 볼린저 밴드 상단선(<b>{bb_upper_now:.2f}</b>)을 상향 돌파했습니다. 단기 과열로 조정 가능성이 있습니다.",
                "type": "BB_UPPER"
            }
        elif price_now < bb_upper_now:
            self._clear_event_for_all(subscribers, ticker, "BB_UPPER")

        # 3. SMA 20 Cross Under (SMA 20 이탈 - 하향 돌파)
        if price_prev >= bb_middle_prev and price_now < bb_middle_now:
            events["SMA_20_CROSS_UNDER"] = {
                "title": "📉 20일 이동평균선 이탈 (추세 하락 우려)",
                "msg": f"현재가(<b>{price_now:.2f} {currency}</b>)가 20일선(<b>{bb_middle_now:.2f}</b>)을 아래로 뚫고 내려왔습니다. 지지선 하향 이탈에 주의하세요.",
                "type": "SMA_20_UNDER"
            }
        elif price_now >= bb_middle_now:
            self._clear_event_for_all(subscribers, ticker, "SMA_20_UNDER")

        # 4. SMA 20 Cross Over (20일선 돌파 - 상향 돌파)
        if price_prev <= bb_middle_prev and price_now > bb_middle_now:
            events["SMA_20_CROSS_OVER"] = {
                "title": "📈 20일 이동평균선 회복 (추세 상승 전환)",
                "msg": f"현재가(<b>{price_now:.2f} {currency}</b>)가 20일선(<b>{bb_middle_now:.2f}</b>) 위로 올라섰습니다. 단기 상승 추세로 전환될 수 있습니다.",
                "type": "SMA_20_OVER"
            }
        elif price_now <= bb_middle_now:
            self._clear_event_for_all(subscribers, ticker, "SMA_20_OVER")

        # 5. RSI Oversold Entrance (RSI 30 이하 과매도 진입)
        if rsi_prev > 30 and rsi_now <= 30:
            events["RSI_OVERSOLD"] = {
                "title": "⚡ RSI 과매도 진입 (반등 대기)",
                "msg": f"RSI 지표가 <b>{rsi_now:.1f}</b>로 과매도 기준선(30 이하)에 진입했습니다. 기술적 반등 유입을 기대해 볼 수 있습니다.",
                "type": "RSI_OVERSOLD"
            }
        elif rsi_now > 30:
            self._clear_event_for_all(subscribers, ticker, "RSI_OVERSOLD")

        # 6. RSI Overbought Entrance (RSI 70 이상 과매수 진입)
        if rsi_prev < 70 and rsi_now >= 70:
            events["RSI_OVERBOUGHT"] = {
                "title": "⚠️ RSI 과매수 진입 (추가 상승 주의)",
                "msg": f"RSI 지표가 <b>{rsi_now:.1f}</b>로 과매수 기준선(70 이상)에 진입했습니다. 고점 매도 매물이 출현할 위험이 큽니다.",
                "type": "RSI_OVERBOUGHT"
            }
        elif rsi_now < 70:
            self._clear_event_for_all(subscribers, ticker, "RSI_OVERBOUGHT")

        # 7. SMA 60 Cross Under (60일 이평선 이탈 - 중기 하락 신호)
        if sma60_now is not None and sma60_prev is not None:
            if price_prev >= sma60_prev and price_now < sma60_now:
                events["SMA_60_CROSS_UNDER"] = {
                    "title": "📉 60일 이동평균선 이탈 (중기 추세 약화)",
                    "msg": f"현재가(<b>{price_now:.2f} {currency}</b>)가 60일선(<b>{sma60_now:.2f}</b>)을 아래로 뚫고 내려왔습니다. 중기 지지선 이탈로 추세가 약화될 수 있습니다.",
                    "type": "SMA_60_UNDER"
                }
            elif price_now >= sma60_now:
                self._clear_event_for_all(subscribers, ticker, "SMA_60_UNDER")

        # 8. SMA 60 Cross Over (60일 이평선 회복 - 중기 상승 신호)
        if sma60_now is not None and sma60_prev is not None:
            if price_prev <= sma60_prev and price_now > sma60_now:
                events["SMA_60_CROSS_OVER"] = {
                    "title": "📈 60일 이동평균선 회복 (중기 추세 강화)",
                    "msg": f"현재가(<b>{price_now:.2f} {currency}</b>)가 60일선(<b>{sma60_now:.2f}</b>) 위로 올라섰습니다. 중기 상승 추세로 전환될 수 있습니다.",
                    "type": "SMA_60_OVER"
                }
            elif price_now <= sma60_now:
                self._clear_event_for_all(subscribers, ticker, "SMA_60_OVER")

        # 9. SMA 120 Cross Under (120일 이평선 이탈 - 장기 하락 신호)
        if sma120_now is not None and sma120_prev is not None:
            if price_prev >= sma120_prev and price_now < sma120_now:
                events["SMA_120_CROSS_UNDER"] = {
                    "title": "📉 120일 이동평균선 이탈 (장기 추세 약화)",
                    "msg": f"현재가(<b>{price_now:.2f} {currency}</b>)가 120일선(<b>{sma120_now:.2f}</b>)을 아래로 뚫고 내려왔습니다. 장기 지지선 이탈로 큰 조정이 올 수 있습니다.",
                    "type": "SMA_120_UNDER"
                }
            elif price_now >= sma120_now:
                self._clear_event_for_all(subscribers, ticker, "SMA_120_UNDER")

        # 10. SMA 120 Cross Over (120일 이평선 회복 - 장기 상승 신호)
        if sma120_now is not None and sma120_prev is not None:
            if price_prev <= sma120_prev and price_now > sma120_now:
                events["SMA_120_CROSS_OVER"] = {
                    "title": "📈 120일 이동평균선 회복 (장기 추세 강화)",
                    "msg": f"현재가(<b>{price_now:.2f} {currency}</b>)가 120일선(<b>{sma120_now:.2f}</b>) 위로 올라섰습니다. 장기 상승 추세로 전환될 수 있습니다.",
                    "type": "SMA_120_OVER"
                }
            elif price_now <= sma120_now:
                self._clear_event_for_all(subscribers, ticker, "SMA_120_OVER")

        # Process and dispatch each triggered event to users
        stock_name = html.escape(str(stock_data.get("name", ticker)))
        ticker_safe = html.escape(str(ticker))
        
        levels = database.get_alert_levels(subscribers)
        for event_info in events.values():
            sig_type = event_info["type"]
            for chat_id in subscribers:
                # 알람 수신 수준 확인 (일반 기술적 신호: '모든 알람' 수준에서만 수신)
                if not database.level_allows(levels.get(chat_id, "ALL")):
                    continue

                # 하루 1회 제한: 동일 신호 유형은 같은 날짜에 1번만 전송
                # (이탈→회복→재이탈처럼 상태가 반복돼도 하루 1번만 알림)
                if database.has_sent_signal_alert(chat_id, ticker, sig_type, today_str):
                    continue

                # Check database to see if we already notified this user about this specific signal
                last_sig = database.get_last_signal(chat_id, ticker, sig_type)
                
                if last_sig is None:
                    # User hasn't been alerted about this current signal cycle yet
                    alert_text = (
                        f"<b>🔔 {event_info['title']}</b>\n"
                        f"종목: <b>{stock_name}</b> ({ticker_safe})\n"
                        f"시간: <code>{time.strftime('%Y-%m-%d %H:%M:%S')}</code>\n\n"
                        f"{event_info['msg']}"
                    )
                    
                    sent = self._send_alert_with_topic(chat_id, alert_text)
                    if sent is None:
                        continue
                    # Register that we notified the user
                    database.set_last_signal(chat_id, ticker, sig_type, price_now)
                    # 하루 1회 제한 기록
                    database.record_signal_alert(chat_id, ticker, sig_type, today_str, price_now)

        # --- 매수/매도 참고 알림 (STRONG BUY / STRONG SELL) ---
        # 기술적 지표가 강한 방향성을 보일 때 참고 가격을 제시하며 알림
        # 유형(STRONG_BUY/STRONG_SELL)당 하루 1회만 전송
        self._check_recommendation_alerts(ticker, stock_data, subscribers)

    def _check_recommendation_alerts(self, ticker, stock_data, subscribers):
        """
        STRONG BUY / STRONG SELL 신호를 감지하여 참고 가격과 함께 알림을 전송합니다.
        - STRONG BUY: 강한 매수 신호 → 참고 매수 가격 제시
        - STRONG SELL: 강한 매도 신호 → 참고 매도 가격 제시
        유형(STRONG_BUY/STRONG_SELL)별로 하루 1회만 전송됩니다.
        """
        try:
            # predictor를 사용하여 기술적 분석 수행
            analysis = predictor.predict_buy_sell_prices(stock_data)
            if "error" in analysis:
                return

            recommendation = analysis["recommendation"]
            # STRONG BUY / STRONG SELL 만 권장 알림 대상
            if recommendation not in ("STRONG BUY", "STRONG SELL"):
                return

            current_price = analysis["current_price"]
            buy_target = analysis["buy_target"]
            sell_target = analysis["sell_target"]
            stop_loss = analysis.get("stop_loss", 0)
            confidence = analysis["confidence"]
            currency = html.escape(str(analysis["currency"]))
            stock_name = html.escape(str(stock_data.get("name", ticker)))
            ticker_safe = html.escape(str(ticker))

            # 시장 현지 날짜
            today_str = toss_api.market_local_date_str(time.time(), ticker)

            # 알림 유형 결정
            if recommendation == "STRONG BUY":
                alert_type = "STRONG_BUY"
                emoji = "🟢🔥"
                title = "강한 매수 신호"
                action_desc = (
                    f"🎯 <b>참고 매수 가격:</b> <code>{buy_target:.2f} {currency}</code> 이하\n"
                    f"<i>(현재가 {current_price:.2f} {currency} 대비 {(current_price - buy_target) / current_price * 100:.1f}% 하락 시 매수 기회)</i>\n"
                )
                if stop_loss > 0:
                    action_desc += f"🛑 <b>손절가:</b> <code>{stop_loss:.2f} {currency}</code>\n"
            else:  # STRONG SELL
                alert_type = "STRONG_SELL"
                emoji = "🔴🔥"
                title = "강한 매도 신호"
                action_desc = (
                    f"🎯 <b>참고 매도 가격:</b> <code>{sell_target:.2f} {currency}</code> 이상\n"
                    f"<i>(현재가 {current_price:.2f} {currency} 대비 {(sell_target - current_price) / current_price * 100:.1f}% 상승 시 매도 기회)</i>\n"
                )

            # 신호 요약 (최대 3개)
            signals = analysis.get("signals", [])
            signal_summary = ""
            if signals:
                signal_summary = "\n".join(f"• {sig}" for sig in signals[:3])

            alert_text = (
                f"<b>{emoji} [{stock_name}] ({ticker_safe}) {title}</b>\n"
                f"━━━━━━━━━━━━━━━━━━━\n"
                f"💵 현재가: <b>{current_price:.2f} {currency}</b>\n"
                f"📢 추천 등급: <b>{emoji} {recommendation}</b>\n"
                f"🎯 점수 기반 신뢰도 (확률 아님): <b>{confidence}%</b>\n"
                f"━━━━━━━━━━━━━━━━━━━\n"
                f"{action_desc}"
            )

            if signal_summary:
                alert_text += (
                    f"━━━━━━━━━━━━━━━━━━━\n"
                    f"<b>🔍 판단 근거</b>\n"
                    f"{signal_summary}\n"
                )
            alert_text += "\n<i>기술적 지표 기반 참고 신호이며 수익을 보장하지 않습니다.</i>"

            # 각 구독자에게 전송 (유형당 하루 1회 제한)
            levels = database.get_alert_levels(subscribers)
            sent_any = False
            for chat_id in subscribers:
                # 알람 수신 수준 확인 (개별 종목 중요 알림)
                if not database.level_allows(levels.get(chat_id, "ALL"), is_important=True):
                    continue

                # 같은 유형(STRONG_BUY/STRONG_SELL)을 오늘 이미 보냈으면 스킵 (하루 1회)
                if database.has_sent_recommendation_alert(chat_id, ticker, today_str, alert_type):
                    continue

                sent = self._send_alert_with_topic(chat_id, alert_text)
                if sent is None:
                    continue
                sent_any = True
                database.record_recommendation_alert(chat_id, ticker, today_str, alert_type, current_price)

            if sent_any:
                try:
                    market = "KR" if toss_api.is_korean_ticker(ticker) else "US"
                    horizon_days = PREDICTION_HORIZON_DAYS["alert"]
                    due_date = market_calendar.add_trading_days(today_str, horizon_days, market)
                    database.record_prediction(
                        ticker, "alert", recommendation, confidence, analysis.get("score"),
                        current_price, today_str, horizon_days, due_date,
                        currency=stock_data.get("currency"),
                    )
                except Exception as record_exc:
                    print(f"Error recording alert prediction for {ticker}: {record_exc}")

            print(f"📢 Recommendation alert sent for {ticker}: {recommendation}")

        except Exception as e:
            print(f"Error checking recommendation alerts for {ticker}: {e}")

    def _merge_session_extremes(self, ticker, data):
        """가격 알림 폴링에서 관측한 세션 고가/저가를 누적해 스냅샷에 반영합니다."""
        def positive(value):
            return (isinstance(value, (int, float)) and not isinstance(value, bool)
                    and math.isfinite(value) and value > 0)

        key = (ticker, data.get("alert_key_date"), data.get("alert_session"))
        high = data.get("session_high")
        low = data.get("session_low")
        high = high if positive(high) else None
        low = low if positive(low) else None

        previous = self._session_extremes.get(key)
        if previous is not None:
            prev_high, prev_low = previous
            high = prev_high if high is None else max(high, prev_high)
            low = prev_low if low is None else min(low, prev_low)

        if high is None or low is None:
            return data

        if len(self._session_extremes) > 512:
            self._session_extremes.clear()
        self._session_extremes[key] = (high, low)

        merged = dict(data)
        merged["session_high"] = high
        merged["session_low"] = low
        return merged

    def _check_price_change_alerts(self, ticker, current_price, currency, subscribers, stock_data):
        price_alerts.check_price_changes(self, ticker, current_price, currency, subscribers, stock_data)

    def _clear_event_for_all(self, subscribers, ticker, sig_type):
        """
        Clears the registered alert state for subscribers when conditions normalize.
        This enables them to receive alerts again when conditions are triggered in the future.
        """
        for chat_id in subscribers:
            database.clear_last_signal(chat_id, ticker, sig_type)
