"""Intraday market safeguard monitoring (사이드카·서킷브레이커).

Detects index/futures quotes crossing exchange thresholds and reports
"기준 도달" — not official activations. Exchange notices remain the source of
truth for actual activation/release times.

KOSDAQ sidecar (KOSDAQ150 futures) has no free realtime futures feed, so only
the KOSPI200 futures sidecar is monitored. KOSDAQ circuit breakers use the
KOSDAQ index.
"""

import json
import time
from datetime import time as dt_time

import market_calendar
import market_indices

NAVER_URL = (
    "https://polling.finance.naver.com/api/realtime"
    "?query=SERVICE_INDEX:KOSPI,KOSDAQ,KPI200,FUT"
)
NAVER_HEADERS = {
    "User-Agent": "Mozilla/5.0",
    "Referer": "https://finance.naver.com/",
}
KOREA_CODES = ("KOSPI", "KOSDAQ", "KPI200", "FUT")

KR_CB_LEVELS = ((1, 8.0), (2, 15.0), (3, 20.0))
US_CB_LEVELS = ((1, 7.0), (2, 13.0), (3, 20.0))
SIDECAR_THRESHOLD = 5.0
CONFIRM_SECONDS = 60.0

KR_OPEN = dt_time(9, 0)
KR_CLOSE = dt_time(15, 30)
KR_CUTOFF = dt_time(14, 50)   # 장 종료 40분 전
US_OPEN = dt_time(9, 30)
US_CLOSE = dt_time(16, 0)
US_EARLY_CLOSE = dt_time(13, 0)
US_CUTOFF = dt_time(15, 25)   # 1·2단계 MWCB 마지막 발동 시각
US_EARLY_CUTOFF = dt_time(12, 25)

SUBJECT_LABELS = {
    "KOSPI": "KOSPI",
    "KOSDAQ": "KOSDAQ",
    "KPI200": "KOSPI200",
    "FUT": "KOSPI200 선물",
    "SP500": "S&P 500",
}


# ================================================================
# 시세 조회
# ================================================================

def fetch_korea_guard_quotes():
    """네이버 polling API에서 KOSPI/KOSDAQ/KOSPI200/선물 시세를 한 번에 조회합니다.

    반환: {"KOSPI": {"value", "change", "change_pct", "status"}, ...} 또는 {} (실패)
    """
    raw = market_indices._make_request(
        NAVER_URL, headers=NAVER_HEADERS, retries=1, timeout=5)
    if not raw:
        return {}

    try:
        datas = json.loads(raw)["result"]["areas"][0]["datas"]
    except (ValueError, KeyError, IndexError, TypeError):
        return {}

    quotes = {}
    for item in datas or []:
        code = item.get("cd")
        if code not in KOREA_CODES:
            continue
        try:
            # compact 응답의 nv 는 지수 값을 100배 한 정수입니다.
            value = float(item["nv"]) / 100.0
            change_pct = float(item["cr"])
        except (KeyError, TypeError, ValueError):
            continue
        try:
            change = float(item["cv"]) / 100.0
        except (KeyError, TypeError, ValueError):
            change = None
        quotes[code] = {
            "value": value,
            "change": change,
            "change_pct": change_pct,
            "status": item.get("ms", "") or "",
        }
    return quotes


def fetch_us_guard_quote():
    """S&P 500 시세를 조회합니다. 반환: {"SP500": quote} 또는 {}."""
    quote = market_indices._fetch_yahoo_quote("^GSPC", "S&P 500")
    if not quote:
        return {}
    return {"SP500": quote}


# ================================================================
# 장중 여부
# ================================================================

def is_korea_session(now_kst=None):
    now = now_kst or market_calendar.get_korea_now()
    return (market_calendar.is_korea_trading_day(now)
            and KR_OPEN <= now.time() < KR_CLOSE)


def is_us_session(now_et=None):
    now = now_et or market_calendar.get_us_eastern_now()
    end = US_EARLY_CLOSE if market_calendar.is_us_early_close_day(now) else US_CLOSE
    return (market_calendar.is_us_trading_day(now)
            and US_OPEN <= now.time() < end)


# ================================================================
# 임계값 판정
# ================================================================

def _reached_level(change_pct, levels):
    """도달한 가장 높은 단계를 반환합니다. 미도달이면 None."""
    level = None
    for candidate_level, threshold in levels:
        if change_pct <= -threshold:
            level = candidate_level
    return level


def _threshold_of(levels, level):
    for candidate_level, threshold in levels:
        if candidate_level == level:
            return threshold
    return 0.0


def _number(value, fallback=0.0):
    return float(value) if isinstance(value, (int, float)) else fallback


def _format_value(value):
    return f"{value:,.2f}" if isinstance(value, (int, float)) else "-"


def _candidates(quotes, now_kst, now_et):
    """이번 주기의 임계값 도달 후보를 subject_key 기준으로 만듭니다."""
    candidates = {}
    kr_past_cutoff = now_kst.time() >= KR_CUTOFF
    us_cutoff = (US_EARLY_CUTOFF if market_calendar.is_us_early_close_day(now_et)
                 else US_CUTOFF)

    for code in ("KOSPI", "KOSDAQ"):
        quote = quotes.get(code) or {}
        if quote.get("status") != "OPEN":
            continue
        change_pct = quote.get("change_pct")
        if change_pct is None:
            continue
        level = _reached_level(change_pct, KR_CB_LEVELS)
        if level is None:
            continue
        candidates[f"KR:CB:{code}"] = {
            "key": f"{now_kst.date().isoformat()}:KR:CB:{code}:{level}",
            "market": "KR",
            "kind": "CB",
            "subject": code,
            "level": level,
            "threshold": _threshold_of(KR_CB_LEVELS, level),
            "direction": "DOWN",
            "value": _number(quote.get("value")),
            "change_pct": float(change_pct),
            "detected_at": now_kst,
            "timezone": "KST",
            "cutoff": kr_past_cutoff and level < 3,
        }

    future = quotes.get("FUT") or {}
    change_pct = future.get("change_pct")
    if (future.get("status") == "OPEN" and change_pct is not None
            and abs(change_pct) >= SIDECAR_THRESHOLD):
        direction = "DOWN" if change_pct < 0 else "UP"
        candidates["KR:SIDECAR"] = {
            "key": f"{now_kst.date().isoformat()}:KR:SIDECAR:{direction}",
            "market": "KR",
            "kind": "SIDECAR",
            "subject": "FUT",
            "level": None,
            "threshold": SIDECAR_THRESHOLD,
            "direction": direction,
            "value": _number(future.get("value")),
            "change_pct": float(change_pct),
            "detected_at": now_kst,
            "timezone": "KST",
            "cutoff": kr_past_cutoff,
        }

    sp500 = quotes.get("SP500") or {}
    change_pct = sp500.get("change_pct")
    if change_pct is not None:
        level = _reached_level(change_pct, US_CB_LEVELS)
        if level is not None:
            candidates["US:MWCB"] = {
                "key": f"{now_et.date().isoformat()}:US:MWCB:{level}",
                "market": "US",
                "kind": "MWCB",
                "subject": "SP500",
                "level": level,
                "threshold": _threshold_of(US_CB_LEVELS, level),
                "direction": "DOWN",
                "value": _number(sp500.get("value")),
                "change_pct": float(change_pct),
                "detected_at": now_et,
                "timezone": "ET",
                "cutoff": level < 3 and now_et.time() >= us_cutoff,
            }

    return candidates


class MarketGuardMonitor:
    """1분 지속 확인 상태 머신.

    조건이 유지되는 동안 매 poll 마다 확정 이벤트를 반환합니다.
    채팅방별 DB 기록이 중복 전송을 막고, 전송 실패 시 다음 poll 에서 재시도합니다.
    """

    def __init__(self, confirm_seconds=CONFIRM_SECONDS, find_candidates=_candidates):
        self.confirm_seconds = float(confirm_seconds)
        self._find_candidates = find_candidates
        self._pending = {}
        self._day = None

    def poll(self, quotes, now_kst, now_et, monotonic_now=None):
        mono = time.monotonic() if monotonic_now is None else float(monotonic_now)
        day = (now_kst.date(), now_et.date())
        if day != self._day:
            self._pending.clear()
            self._day = day

        candidates = self._find_candidates(quotes, now_kst, now_et)
        events = []
        for subject_key, candidate in candidates.items():
            signature = (candidate["level"], candidate["direction"])
            state = self._pending.get(subject_key)
            if state is None or state[0] != signature:
                state = (signature, mono)
                self._pending[subject_key] = state

            # 미국 MWCB 는 지연 시세를 감안해 확인 시간 없이 즉시 알립니다.
            required = 0.0 if candidate["kind"] == "MWCB" else self.confirm_seconds
            if mono - state[1] >= required:
                events.append(candidate)

        for subject_key in list(self._pending):
            if subject_key not in candidates:
                del self._pending[subject_key]

        return events


# ================================================================
# 포맷
# ================================================================

def format_event_alert(event):
    """기준 도달 알림 텍스트를 만듭니다. (HTML parse mode)"""
    kind = event.get("kind")
    level = event.get("level")
    threshold = _number(event.get("threshold"))

    if kind == "CB":
        title = f"🚨 <b>한국 서킷브레이커 {level}단계 기준 도달</b>"
        basis = f"전일 종가 대비 -{threshold:.0f}% 이상 하락 (1분 지속)"
        action = "20분간 매매거래 중단" if _number(level) < 3 else "당일 매매거래 종료"
        cutoff_text = "⚠️ 장 종료 40분 전 이후여서 1·2단계 거래중단은 발동되지 않습니다."
    elif kind == "SIDECAR":
        if event.get("direction") == "UP":
            title = "🚨 <b>한국 매수 사이드카 기준 도달</b>"
            basis = f"기준가 대비 +{threshold:.1f}% 이상 상승 (1분 지속)"
            action = "프로그램 매수호가 효력 5분 정지"
        else:
            title = "🚨 <b>한국 매도 사이드카 기준 도달</b>"
            basis = f"기준가 대비 -{threshold:.1f}% 이상 하락 (1분 지속)"
            action = "프로그램 매도호가 효력 5분 정지"
        cutoff_text = "⚠️ 장 종료 40분 전 이후여서 사이드카는 발동되지 않습니다."
    else:
        title = f"🚨 <b>미국 서킷브레이커 {level}단계 기준 도달</b>"
        basis = f"전일 종가 대비 -{threshold:.0f}% 이상 하락"
        action = "15분 이상 거래 중단" if _number(level) < 3 else "당일 남은 시간 거래 중단"
        cutoff_text = "⚠️ 15:25 ET 이후여서 1·2단계 거래중단은 발동되지 않습니다."

    detected_at = event.get("detected_at")
    stamp = detected_at.strftime("%Y-%m-%d %H:%M:%S") if detected_at else "-"
    subject = SUBJECT_LABELS.get(event.get("subject"), event.get("subject"))

    lines = [
        title,
        f"⏱ 감지: <code>{stamp}</code> {event.get('timezone', 'KST')}",
        "━━━━━━━━━━━━━━━━━━━",
        f"• {subject} {_format_value(event.get('value'))} "
        f"({_number(event.get('change_pct')):+.2f}%)",
        f"• 기준: {basis}",
        f"• 예상 조치: {action}",
    ]
    if event.get("cutoff"):
        lines.append(cutoff_text)
    lines += [
        "━━━━━━━━━━━━━━━━━━━",
        "※ 시세 기준 자동 감지입니다. 실제 발동·해제 시각은 거래소 공지로 확인하세요.",
    ]
    if event.get("market") == "US":
        lines.append("※ 미국 지수는 지연 시세일 수 있습니다.")
    return "\n".join(lines)


def _session_label(trading_day, is_open):
    if is_open:
        return "장중"
    return "장 마감" if trading_day else "휴장"


def _us_session_label(now_et):
    info = market_calendar.get_us_market_session(now_et)
    session = info.get("session")
    labels = {
        "DAY": "데이장",
        "PRE": "프리마켓",
        "REGULAR": "정규장",
        "POST": "애프터마켓",
    }
    if session in labels:
        return labels[session]
    return "장 마감" if market_calendar.is_us_trading_day(now_et) else "휴장"


def _quote_body(quote):
    change_pct = quote.get("change_pct")
    return (f"{_format_value(quote.get('value'))} "
            f"({_number(change_pct):+.2f}%)")


def _circuit_breaker_line(quote, label, levels):
    if not quote or quote.get("change_pct") is None:
        return f"• {label}: 조회 실패"
    change_pct = float(quote["change_pct"])
    body = _quote_body(quote)
    level = _reached_level(change_pct, levels)
    if level is not None:
        return f"• {label} {body} 🔴 {level}단계 기준 도달"
    first_level, first_threshold = levels[0]
    remaining = first_threshold + change_pct
    return (f"• {label} {body} "
            f"CB {first_level}단계(-{first_threshold:.0f}%)까지 {remaining:.2f}%p")


def _sidecar_line(quote):
    label = SUBJECT_LABELS["FUT"]
    if not quote or quote.get("change_pct") is None:
        return f"• {label}: 조회 실패"
    change_pct = float(quote["change_pct"])
    body = _quote_body(quote)
    if abs(change_pct) >= SIDECAR_THRESHOLD:
        word = "매수" if change_pct > 0 else "매도"
        return f"• {label} {body} 🔴 {word} 사이드카 기준 도달"
    remaining = SIDECAR_THRESHOLD - abs(change_pct)
    return (f"• {label} {body} "
            f"사이드카(±{SIDECAR_THRESHOLD:.0f}%)까지 {remaining:.2f}%p")


def format_status_report(quotes, now_kst, now_et):
    """현재 지수·선물 수준과 안전장치 기준까지의 거리를 표시합니다."""
    korea_label = _session_label(
        market_calendar.is_korea_trading_day(now_kst),
        is_korea_session(now_kst))
    us_label = _us_session_label(now_et)

    lines = [
        "🛡️ 시장 안전장치 현황",
        f"⏱ {now_kst.strftime('%Y-%m-%d %H:%M:%S')} KST",
        "━━━━━━━━━━━━━━━━━━━",
        f"🇰🇷 한국 ({korea_label})",
        _circuit_breaker_line(quotes.get("KOSPI"), "KOSPI", KR_CB_LEVELS),
        _circuit_breaker_line(quotes.get("KOSDAQ"), "KOSDAQ", KR_CB_LEVELS),
    ]

    kpi200 = quotes.get("KPI200")
    if kpi200 and kpi200.get("change_pct") is not None:
        lines.append(f"• {SUBJECT_LABELS['KPI200']} {_quote_body(kpi200)}")
    else:
        lines.append(f"• {SUBJECT_LABELS['KPI200']}: 조회 실패")

    lines.append(_sidecar_line(quotes.get("FUT")))
    lines.append(f"🇺🇸 미국 ({us_label})")
    lines.append(_circuit_breaker_line(quotes.get("SP500"), "S&P 500", US_CB_LEVELS))
    lines += [
        "━━━━━━━━━━━━━━━━━━━",
        "※ 지수·선물 변동률 기준 자동 감지입니다. 실제 발동 여부는 거래소 공지로 확인하세요.",
    ]
    return "\n".join(lines)
