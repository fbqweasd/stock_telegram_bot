"""
US/Korea market holiday calendar.
Determines if markets are open based on NYSE and KRX holiday rules.
"""

from datetime import date, datetime, timedelta

MONDAY = 0
SUNDAY = 6


def _nth_weekday(year, month, weekday, n):
    """Return date of nth weekday in month (e.g., 3rd Monday)."""
    first = datetime(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + (n - 1) * 7)


def _last_weekday(year, month, weekday):
    """Return date of last weekday in month."""
    if month == 12:
        next_month = datetime(year + 1, 1, 1)
    else:
        next_month = datetime(year, month + 1, 1)
    last_day = next_month - timedelta(days=1)
    offset = (last_day.weekday() - weekday) % 7
    return last_day - timedelta(days=offset)


def _easter(year):
    """Calculate Easter Sunday using Anonymous Gregorian algorithm."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    l = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * l) // 451
    month = (h + l - 7 * m + 114) // 31
    day = ((h + l - 7 * m + 114) % 31) + 1
    return datetime(year, month, day)


def _holiday_set(market, year):
    """Return {date: name} holidays for a market, sourced from market_events."""
    # Lazy import: market_events imports this module for shared date helpers.
    from market_events import holidays_for_year, load_overrides
    return holidays_for_year(market, year, load_overrides())


def _is_us_dst(dt):
    """
    UTC 기준 datetime이 미국 일광절약시간(DST)에 해당하는지 판별합니다.
    - DST 시작: 3월 둘째 일요일 02:00 EST (= 07:00 UTC)
    - DST 종료: 11월 첫째 일요일 02:00 EDT (= 06:00 UTC)
    """
    year = dt.year
    dst_start = _nth_weekday(year, 3, SUNDAY, 2).replace(hour=2) + timedelta(hours=5)
    dst_end = _nth_weekday(year, 11, SUNDAY, 1).replace(hour=2) + timedelta(hours=4)
    return dst_start <= dt < dst_end


def get_us_eastern_now():
    """현재 미국 동부 표준시(EST/EDT) 기준 naive datetime을 반환합니다."""
    utc_now = datetime.utcnow()
    offset = -4 if _is_us_dst(utc_now) else -5
    return utc_now + timedelta(hours=offset)


def is_us_trading_day(now_et=None):
    """
    현재(미국 동부 기준)가 미국 증시 거래일인지 확인합니다.
    주말 및 미국 공휴일(대체 휴장일 포함)이면 False를 반환합니다.
    """
    if now_et is None:
        now_et = get_us_eastern_now()

    if now_et.weekday() >= 5:
        return False

    return now_et.date() not in _holiday_set("US", now_et.year)


def is_us_early_close_day(day):
    """미국 증시 조기 폐장일(미 동부 13:00 마감) 여부를 판별합니다."""
    if isinstance(day, datetime):
        day = day.date()
    if day.weekday() >= 5 or day in _holiday_set("US", day.year):
        return False
    year = day.year
    black_friday = (_nth_weekday(year, 11, 3, 4) + timedelta(days=1)).date()
    christmas_eve = datetime(year, 12, 24).date()
    candidates = {black_friday, christmas_eve}
    july_4 = datetime(year, 7, 4).date()
    if july_4.weekday() in (1, 2, 3, 4):
        candidates.add(datetime(year, 7, 3).date())
    return day in candidates


def _us_et_naive_to_epoch(dt_et):
    """미국 동부 naive datetime을 DST를 반영한 UTC epoch 초로 변환합니다."""
    from datetime import timezone

    for offset_hours in (4, 5):
        utc_dt = dt_et + timedelta(hours=offset_hours)
        expected = 4 if _is_us_dst(utc_dt) else 5
        if expected == offset_hours:
            return int(utc_dt.replace(tzinfo=timezone.utc).timestamp())
    return int((dt_et + timedelta(hours=5)).replace(tzinfo=timezone.utc).timestamp())


def get_us_market_session(now_et=None):
    """
    미국 동부 시각 기준 현재 거래 세션(DAY/PRE/REGULAR/POST/CLOSED)과
    소속 거래일(session_date), 세션 UTC 시각 범위를 반환합니다.

    - DAY (데이장/주간거래): 거래일 전날 20:00 ET ~ 거래일 04:00 ET
      (한국 데이장/ATS·Blue Ocean 시간대; 미국 정규 거래소 오버나이트 세션은 21:00 ET 합류)
    - PRE (프리마켓): 거래일 04:00 ~ 09:30 ET
    - REGULAR (정규장): 거래일 09:30 ~ 16:00 ET (조기폐장일 13:00 ET)
    - POST (애프터마켓): 정규장 마감 ~ 20:00 ET (조기폐장일 17:00 ET)
    """
    if now_et is None:
        now_et = get_us_eastern_now()

    today_dt = now_et.replace(hour=0, minute=0, second=0, microsecond=0)
    tomorrow_dt = today_dt + timedelta(days=1)
    yesterday_dt = today_dt - timedelta(days=1)
    minutes = now_et.hour * 60 + now_et.minute

    if minutes >= 20 * 60:
        if is_us_trading_day(tomorrow_dt):
            return {
                "session": "DAY",
                "session_date": tomorrow_dt.strftime("%Y-%m-%d"),
                "active": True,
                "regular_end_hour": 13 if is_us_early_close_day(tomorrow_dt) else 16,
                "window_start": _us_et_naive_to_epoch(today_dt.replace(hour=20)),
                "window_end": _us_et_naive_to_epoch(tomorrow_dt.replace(hour=4)),
            }
        return {
            "session": "CLOSED",
            "session_date": today_dt.strftime("%Y-%m-%d"),
            "active": False,
            "regular_end_hour": 16,
            "window_start": None,
            "window_end": None,
        }

    if not is_us_trading_day(today_dt):
        return {
            "session": "CLOSED",
            "session_date": today_dt.strftime("%Y-%m-%d"),
            "active": False,
            "regular_end_hour": 16,
            "window_start": None,
            "window_end": None,
        }

    reg_end_hour = 13 if is_us_early_close_day(today_dt) else 16
    post_end_hour = reg_end_hour + 4
    session_date = today_dt.strftime("%Y-%m-%d")

    if minutes < 4 * 60:
        return {
            "session": "DAY",
            "session_date": session_date,
            "active": True,
            "regular_end_hour": reg_end_hour,
            "window_start": _us_et_naive_to_epoch(yesterday_dt.replace(hour=20)),
            "window_end": _us_et_naive_to_epoch(today_dt.replace(hour=4)),
        }
    if minutes < 9 * 60 + 30:
        return {
            "session": "PRE",
            "session_date": session_date,
            "active": True,
            "regular_end_hour": reg_end_hour,
            "window_start": _us_et_naive_to_epoch(today_dt.replace(hour=4)),
            "window_end": _us_et_naive_to_epoch(today_dt.replace(hour=9, minute=30)),
        }
    if minutes < reg_end_hour * 60:
        return {
            "session": "REGULAR",
            "session_date": session_date,
            "active": True,
            "regular_end_hour": reg_end_hour,
            "window_start": _us_et_naive_to_epoch(today_dt.replace(hour=9, minute=30)),
            "window_end": _us_et_naive_to_epoch(today_dt.replace(hour=reg_end_hour)),
        }
    if minutes >= post_end_hour * 60:
        return {
            "session": "CLOSED",
            "session_date": session_date,
            "active": False,
            "regular_end_hour": reg_end_hour,
            "window_start": None,
            "window_end": None,
        }
    return {
        "session": "POST",
        "session_date": session_date,
        "active": True,
        "regular_end_hour": reg_end_hour,
        "window_start": _us_et_naive_to_epoch(today_dt.replace(hour=reg_end_hour)),
        "window_end": _us_et_naive_to_epoch(today_dt.replace(hour=post_end_hour)),
    }


def is_us_price_alert_active(now_et=None):
    """미국 주식 가격 변동 감시 대상 시간(데이장·프리·정규·애프터)인지 확인합니다."""
    return get_us_market_session(now_et)["active"]



# ============================================================
# 한국 시장 (KRX) 관련 함수
# ============================================================

def get_korea_now():
    """
    현재 한국 표준시(KST, UTC+9) 기준 naive datetime을 반환합니다.
    """
    return datetime.utcnow() + timedelta(hours=9)


# 한국 음력 공휴일 (설날/추석 연휴와 부처님오신날) - 해당 연도의 양력 날짜
# key: 연도, value: 양력 공휴일(휴장일) 날짜 목록
# 설날(음력 1/1)과 추석(음력 8/15)은 전날~다음날 3일 연휴를 포함하여 명시합니다.
KOREA_LUNAR_HOLIDAYS = {
    2023: [
        datetime(2023, 1, 21), datetime(2023, 1, 22), datetime(2023, 1, 23),  # 설날
        datetime(2023, 5, 27),                                                  # 부처님오신날
        datetime(2023, 9, 28), datetime(2023, 9, 29), datetime(2023, 9, 30),  # 추석
    ],
    2024: [
        datetime(2024, 2, 9), datetime(2024, 2, 10), datetime(2024, 2, 11),  # 설날
        datetime(2024, 5, 15),                                                 # 부처님오신날
        datetime(2024, 9, 16), datetime(2024, 9, 17), datetime(2024, 9, 18),  # 추석
    ],
    2025: [
        datetime(2025, 1, 28), datetime(2025, 1, 29), datetime(2025, 1, 30),  # 설날
        datetime(2025, 5, 5),                                                   # 부처님오신날
        datetime(2025, 10, 5), datetime(2025, 10, 6), datetime(2025, 10, 7),  # 추석
    ],
    2026: [
        datetime(2026, 2, 16), datetime(2026, 2, 17), datetime(2026, 2, 18),  # 설날
        datetime(2026, 5, 24),                                                  # 부처님오신날
        datetime(2026, 9, 24), datetime(2026, 9, 25), datetime(2026, 9, 26),  # 추석
    ],
    2027: [
        datetime(2027, 2, 6), datetime(2027, 2, 7), datetime(2027, 2, 8),    # 설날
        datetime(2027, 5, 13),                                                  # 부처님오신날
        datetime(2027, 9, 14), datetime(2027, 9, 15), datetime(2027, 9, 16),  # 추석
    ],
    2028: [
        datetime(2028, 1, 25), datetime(2028, 1, 26), datetime(2028, 1, 27),  # 설날
        datetime(2028, 5, 1),                                                   # 부처님오신날
        datetime(2028, 10, 2), datetime(2028, 10, 3), datetime(2028, 10, 4),  # 추석
    ],
    2029: [
        datetime(2029, 2, 12), datetime(2029, 2, 13), datetime(2029, 2, 14),  # 설날
        datetime(2029, 5, 21),                                                  # 부처님오신날
        datetime(2029, 9, 21), datetime(2029, 9, 22), datetime(2029, 9, 23),  # 추석
    ],
}


def is_korea_trading_day(now_kst=None):
    """
    현재(한국 표준시 기준)가 한국 증시 거래일인지 확인합니다.
    주말 및 한국 공휴일이면 False를 반환합니다.
    """
    if now_kst is None:
        now_kst = get_korea_now()

    if now_kst.weekday() >= 5:
        return False

    try:
        holidays = _holiday_set("KR", now_kst.year)
    except (ValueError, OSError) as exc:
        # No lunar data or a broken overrides file: stay permissive but visible.
        print(f"Korean calendar unavailable ({exc}); falling back to weekdays")
        return True

    return now_kst.date() not in holidays


def add_trading_days(start_date, days, market):
    """Return the market-local YYYY-MM-DD date `days` trading days after start_date."""
    if isinstance(start_date, datetime):
        current = start_date.date()
    elif isinstance(start_date, date):
        current = start_date
    else:
        current = datetime.strptime(str(start_date).strip(), "%Y-%m-%d").date()

    if isinstance(days, bool) or not isinstance(days, int) or days < 0:
        raise ValueError("days must be a non-negative integer")

    market_key = str(market).strip().upper()
    if market_key not in ("KR", "US"):
        raise ValueError("market must be 'KR' or 'US'")

    checker = is_korea_trading_day if market_key == "KR" else is_us_trading_day
    remaining = days
    while remaining > 0:
        current += timedelta(days=1)
        if current.weekday() >= 5:
            continue
        if checker(datetime(current.year, current.month, current.day)):
            remaining -= 1
    return current.isoformat()


if __name__ == "__main__":
    now_et = get_us_eastern_now()
    print(f"현재 미국 동부 시간: {now_et.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"미국 거래일 여부: {is_us_trading_day(now_et)}")

    now_kst = get_korea_now()
    print(f"현재 한국 시간: {now_kst.strftime('%Y-%m-%d %H:%M:%S')}")
    print(f"한국 거래일 여부: {is_korea_trading_day(now_kst)}")