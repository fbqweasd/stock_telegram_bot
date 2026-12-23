"""Session-scoped percentage alerts, independent from technical analysis."""
import html
import math
import time

import database
import toss_api

SESSION_LABELS = {
    "DAY": "데이장",
    "PRE": "프리마켓",
    "REGULAR": "정규장",
    "POST": "애프터마켓",
}

SESSION_FOOTNOTES = {
    "DAY": "<i>데이장(주간거래) 실시간 시세 기준 (전일 정규장 종가 대비).</i>",
    "PRE": "<i>프리마켓 분봉·실시간 시세 기준 (전일 정규장 종가 대비).</i>",
    "POST": "<i>애프터마켓 분봉·실시간 시세 기준 (당일 정규장 종가 대비).</i>",
}


def check_price_changes(scheduler, ticker, current_price, currency, subscribers, data):
    def positive(value):
        return isinstance(value, (int, float)) and math.isfinite(value) and value > 0

    previous = data.get("previous_close")
    if not positive(previous) or not positive(current_price):
        return
    session = data.get("session_date") or toss_api.market_local_date_str(time.time(), ticker)
    alert_key_date = data.get("alert_key_date") or session
    alert_session = data.get("alert_session")
    session_label = SESSION_LABELS.get(alert_session)
    baseline_label = data.get("baseline_label") or (
        "당일 정규장 종가" if alert_session == "POST" else "전일 정규장 종가"
    )
    current_change = (current_price / previous - 1) * 100
    extremes = {"up": data.get("session_high", current_price),
                "down": data.get("session_low", current_price)}
    levels = database.get_alert_levels(subscribers)
    for chat_id in subscribers:
        if not database.level_allows(levels.get(chat_id, "ALL"), is_important=True):
            continue
        try:
            sent = database.get_daily_alerts_for_date(chat_id, ticker, alert_key_date)
            for direction, extreme in extremes.items():
                if not positive(extreme):
                    continue
                change = (extreme / previous - 1) * 100
                magnitude = change if direction == "up" else -change
                threshold = next((t for t in (20, 10, 5) if magnitude >= t - 1e-9), None)
                already = max((a["threshold_pct"] for a in sent
                               if a["direction"] == direction), default=0)
                if threshold is None or threshold <= already:
                    continue
                label = "상승" if direction == "up" else "하락"
                point = "고가" if direction == "up" else "저가"
                name = html.escape(str(data.get("name", ticker)))
                unit = html.escape(str(currency))
                pct_str = f"{magnitude:.2f}".rstrip("0").rstrip(".")
                prefix = f"{session_label} " if alert_session in ("DAY", "PRE", "POST") else ""
                if alert_session in ("DAY", "PRE", "POST"):
                    range_scope = session_label
                elif alert_session == "REGULAR":
                    range_scope = "프리·정규장"
                else:
                    range_scope = "당일"
                footnote = SESSION_FOOTNOTES.get(
                    alert_session,
                    "<i>프리·정규장 분봉 기준. 조회 사이에 지나간 도달도 안내합니다.</i>",
                )
                text = (
                    f"<b>🔔 [{name}] {prefix}{label} {pct_str}% 도달</b>\n"
                    f"종목: {html.escape(ticker)} · 거래일: {session}\n"
                    f"📌 {baseline_label}: {previous:.2f} {unit}\n"
                    f"📊 {range_scope} {point}: <b>{extreme:.2f} {unit} ({change:+.2f}%)</b>\n"
                    f"💵 최근 확인가: <b>{current_price:.2f} {unit} ({current_change:+.2f}%)</b>\n"
                    f"{footnote}"
                )
                timestamp = data.get("quote_timestamp")
                if timestamp is not None:
                    checked = time.strftime('%m/%d %H:%M', time.gmtime(timestamp + 9 * 3600))
                    text += f"\n시세 시각: {checked} KST"
                if scheduler._send_alert_with_topic(chat_id, text) is None:
                    continue
                database.record_daily_alert(chat_id, ticker, alert_key_date, threshold, direction)
                database.set_last_price(chat_id, ticker, current_price)
        except Exception as exc:
            print(f"Error checking price change for {ticker} (chat {chat_id}): {exc}")
