"""한국장 장중 급등락 알림 (코스피·코스닥·원/달러 ±2%).

시세 확인 주기와 1분 지속 확인은 시장 안전장치 감시와 같은 구조를 사용합니다.
미국 지표(VIX·공포탐욕지수 등)는 한국 장중에 간밤 마감값이므로 다루지 않으며,
미국장 마감 요약에서 안내합니다.
"""

import market_indices

MOVE_THRESHOLD = 2.0
FX_TIMEOUT = 3

# 코드: (표시 이름 + 조사, 알림 제목, 단위)
SUBJECTS = {
    "KOSPI": ("<b>코스피</b>가", "한국장", ""),
    "KOSDAQ": ("<b>코스닥</b>이", "한국장", ""),
    "USDKRW": ("<b>원/달러 환율</b>이", "원/달러 환율", "원"),
}


def fetch_fx_quote():
    """원/달러 시세를 조회합니다. (60초 캐시, 감시 루프가 밀리지 않도록 재시도 없음)"""
    return market_indices._cached(
        "usd_krw_move",
        lambda: market_indices._fetch_daum_usd_krw(retries=1, timeout=FX_TIMEOUT))


def _is_live(code, quote, today):
    # 개장 직후 전 거래일 시세로 알리지 않도록 당일 시세만 사용합니다.
    if code == "USDKRW":
        return str(quote.get("quote_date") or "").startswith(today)
    return quote.get("status") == "OPEN"


def find_moves(quotes, now_kst, _now_et=None):
    """±2% 이상 움직인 대상을 MarketGuardMonitor 후보 형식으로 반환합니다."""
    today = now_kst.date().isoformat()
    fx = quotes.get("USDKRW")
    if fx and not _is_live("USDKRW", fx, today):
        fx = None

    moves = {}
    for code in SUBJECTS:
        quote = quotes.get(code)
        if not quote or not _is_live(code, quote, today):
            continue
        change_pct = quote.get("change_pct")
        if change_pct is None or abs(change_pct) < MOVE_THRESHOLD:
            continue
        direction = "UP" if change_pct > 0 else "DOWN"
        moves[f"KR:MOVE:{code}"] = {
            "key": f"{today}:KR:MOVE:{code}:{direction}",
            "kind": "MOVE",
            "subject": code,
            "level": None,
            "direction": direction,
            "value": quote["value"],
            "change": quote.get("change"),
            "change_pct": change_pct,
            "detected_at": now_kst,
            "fx": fx if code != "USDKRW" else None,
        }
    return moves


def format_move_alert(event):
    """급등락 알림 텍스트를 만듭니다. (HTML parse mode)"""
    subject, title, unit = SUBJECTS[event["subject"]]
    rising = event["direction"] == "UP"
    icon, move, verb = ("📈", "급등", "상승") if rising else ("📉", "급락", "하락")

    change = event.get("change")
    change_text = f" ({change:+,.2f})" if change is not None else ""
    lines = [
        f"{icon} <b>{title} {move} 알림</b>",
        f"{subject} 전일보다 <b>{abs(event['change_pct']):.2f}%</b> {verb} 중입니다.",
        f"현재 {event['value']:,.2f}{unit}{change_text} · {event['detected_at']:%H:%M} 기준",
    ]
    fx = event.get("fx")
    if fx:
        lines.append(f"원/달러 {fx['value']:,.0f}원 ({fx['change_pct']:+.2f}%)")
    return "\n".join(lines)
