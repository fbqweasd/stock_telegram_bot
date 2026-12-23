import urllib.request
import urllib.parse
import urllib.error
import http.cookiejar
import json
import time
import math
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import market_calendar
import net
import toss_api


_nasdaq_close_cache = {}
_nasdaq_fail_until = 0.0
_naver_us_code_cache = {}
_yahoo_crumb_lock = threading.Lock()
_yahoo_crumb_state = {"opener": None, "crumb": None, "expires_at": 0.0, "fail_until": 0.0}

SERIES_KEYS = ("timestamps", "closes", "highs", "lows", "opens", "volumes")
_BROWSER_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36"
)


def _positive_number(value):
    return isinstance(value, (int, float)) and math.isfinite(value) and value > 0


def _parse_positive_float(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value) if _positive_number(value) else None
    try:
        parsed = float(str(value).replace("$", "").replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    return parsed if _positive_number(parsed) else None


def _us_now_eastern_from_epoch(epoch=None):
    """epoch(UTC)을 미국 동부 naive datetime으로 변환합니다."""
    now = time.time() if epoch is None else epoch
    offset = toss_api._us_eastern_offset_hours(now)
    return datetime.fromtimestamp(now + offset * 3600, timezone.utc).replace(tzinfo=None)


def _get_yahoo_v7_session(force=False):
    """Yahoo Finance v7 quote 요청용 쿠키+crumb 세션을 캐싱해 반환합니다."""
    with _yahoo_crumb_lock:
        now = time.time()
        if (not force and _yahoo_crumb_state["opener"] is not None
                and _yahoo_crumb_state["crumb"] and _yahoo_crumb_state["expires_at"] > now):
            return _yahoo_crumb_state["opener"], _yahoo_crumb_state["crumb"]
        if not force and _yahoo_crumb_state["fail_until"] > now:
            return None, None

        cj = http.cookiejar.CookieJar()
        opener = urllib.request.build_opener(
            urllib.request.HTTPCookieProcessor(cj),
            urllib.request.HTTPSHandler(context=net.build_ssl_context()),
        )
        opener.addheaders = [("User-Agent", _BROWSER_UA)]
        try:
            opener.open("https://fc.yahoo.com", timeout=8).read()
        except Exception:
            # fc.yahoo.com 은 404를 반환하면서도 Set-Cookie를 내려주는 경우가 정상입니다.
            pass
        try:
            with opener.open("https://query1.finance.yahoo.com/v1/test/getcrumb", timeout=8) as resp:
                crumb = resp.read().decode("utf-8").strip()
            if not crumb or crumb.startswith("<"):
                _yahoo_crumb_state["fail_until"] = time.time() + 60
                return None, None
            _yahoo_crumb_state["opener"] = opener
            _yahoo_crumb_state["crumb"] = crumb
            _yahoo_crumb_state["expires_at"] = time.time() + 1800
            return opener, crumb
        except Exception:
            _yahoo_crumb_state["fail_until"] = time.time() + 60
            return None, None


def _fetch_yahoo_v7_quote(ticker):
    """Yahoo Finance v7 quote에서 프리/애프터마켓 시세를 조회합니다."""
    encoded = urllib.parse.quote(ticker)
    for attempt in range(2):
        opener, crumb = _get_yahoo_v7_session(force=attempt > 0)
        if not opener or not crumb:
            return None
        url = (
            f"https://query1.finance.yahoo.com/v7/finance/quote"
            f"?symbols={encoded}&crumb={urllib.parse.quote(crumb)}"
        )
        try:
            with opener.open(url, timeout=8) as resp:
                if resp.status != 200:
                    continue
                payload = json.loads(resp.read().decode("utf-8"))
            results = (payload.get("quoteResponse") or {}).get("result") or []
            if not results:
                return None
            r = results[0]
            return {
                "market_state": r.get("marketState"),
                "regular_price": _parse_positive_float(r.get("regularMarketPrice")),
                "regular_time": r.get("regularMarketTime"),
                "regular_previous_close": _parse_positive_float(r.get("regularMarketPreviousClose")),
                "pre_price": _parse_positive_float(r.get("preMarketPrice")),
                "pre_time": r.get("preMarketTime"),
                "post_price": _parse_positive_float(r.get("postMarketPrice")),
                "post_time": r.get("postMarketTime"),
                "currency": r.get("currency"),
                "name": r.get("longName") or r.get("shortName"),
                "instrument_type": r.get("quoteType"),
            }
        except urllib.error.HTTPError as exc:
            if exc.code in (401, 403) and attempt == 0:
                continue
            return None
        except Exception:
            return None
    return None


def _resolve_naver_us_code(ticker):
    """미국 주식 티커(예: AAPL, SOXL, BRK-B)를 네이버 해외주식 reutersCode로 변환합니다."""
    key = ticker.strip().upper()
    if key in _naver_us_code_cache:
        return _naver_us_code_cache[key]

    query = key.replace("-", " ")
    url = f"https://ac.stock.naver.com/ac?q={urllib.parse.quote(query)}&target=stock"
    data = _make_request(url, retries=1)
    if not isinstance(data, dict):
        return None

    normalized = key.replace("-", "")
    for item in data.get("items") or []:
        if not isinstance(item, dict) or item.get("nationCode") != "USA":
            continue
        code = str(item.get("code") or "").strip().upper()
        reuters = item.get("reutersCode")
        if reuters and (code.replace(" ", "-") == key or code.replace(" ", "") == normalized):
            if len(_naver_us_code_cache) > 512:
                _naver_us_code_cache.clear()
            _naver_us_code_cache[key] = reuters
            return reuters
    return None


def _fetch_naver_us_quote(ticker):
    """네이버 해외주식 실시간 API에서 정규장/시간외(데이·프리·애프터) 시세를 조회합니다."""
    reuters = _resolve_naver_us_code(ticker)
    if not reuters:
        return None
    encoded = urllib.parse.quote(reuters)
    data = _make_request(
        f"https://polling.finance.naver.com/api/realtime/worldstock/stock/{encoded}",
        retries=1,
    )
    item = None
    if isinstance(data, dict) and isinstance(data.get("datas"), list) and data["datas"]:
        item = data["datas"][0]
    else:
        basic = _make_request(f"https://api.stock.naver.com/stock/{encoded}/basic", retries=1)
        if isinstance(basic, dict):
            item = basic
    if not isinstance(item, dict):
        return None

    over_info = item.get("overMarketPriceInfo")
    over = None
    if isinstance(over_info, dict):
        over_price = _parse_positive_float(over_info.get("overPrice"))
        over_time = toss_api._parse_iso_to_epoch(over_info.get("localTradedAt"))
        over_type = over_info.get("tradingSessionType")
        if over_price is not None and over_type:
            over = {
                "session_type": over_type,
                "status": over_info.get("overMarketStatus"),
                "price": over_price,
                "timestamp": over_time,
            }

    return {
        "regular_price": _parse_positive_float(item.get("closePrice")),
        "regular_time": toss_api._parse_iso_to_epoch(item.get("localTradedAt")),
        "over": over,
        "name": item.get("stockName") or item.get("stockNameEng"),
        "currency": "USD",
    }


def _fetch_us_extended_quote(ticker, session, window_start, window_end):
    """
    미국장 확장 세션(DAY/PRE/POST)의 실시간 체결가를 조회합니다.
    세션 시각 범위([window_start, window_end + 300]) 안의 신선한 체결가만 채택합니다.
    우선순위:
    - DAY: 토스증권 Open API(설정 시) → 네이버 해외주식 실시간 API(OVERNIGHT)
    - PRE/POST: 토스증권 Open API(설정 시) → Yahoo v7 quote → 네이버 해외주식 실시간 API
    """
    if session not in ("DAY", "PRE", "POST") or window_start is None or window_end is None:
        return None

    def in_window(ts):
        return isinstance(ts, (int, float)) and window_start <= ts <= window_end + 300

    # 1순위: 토스증권 Open API (설정된 경우 데이장·프리·애프터 모두 지원)
    if toss_api.is_configured():
        try:
            symbol = toss_api.to_toss_symbol(ticker)
            prices = toss_api.fetch_current_prices([symbol])
            info = (prices or {}).get(symbol)
            if info:
                price = _parse_positive_float(info.get("price"))
                ts = toss_api._parse_iso_to_epoch(info.get("timestamp"))
                if price is not None and in_window(ts):
                    return {
                        "price": price,
                        "timestamp": ts,
                        "source": "toss",
                        "currency": info.get("currency") or "USD",
                        "name": None,
                        "regular_price": None,
                        "regular_time": None,
                    }
        except Exception:
            pass

    # 2순위: Yahoo Finance v7 quote (프리/애프터마켓만 지원, DAY/overnight 필드 없음)
    if session != "DAY":
        yahoo_fields = {
            "PRE": ("pre_price", "pre_time"),
            "POST": ("post_price", "post_time"),
        }
        vq = _fetch_yahoo_v7_quote(ticker)
        if vq:
            p_key, t_key = yahoo_fields[session]
            price = vq.get(p_key)
            ts = vq.get(t_key)
            if _positive_number(price) and in_window(ts):
                return {
                    "price": price,
                    "timestamp": int(ts),
                    "source": "yahoo_v7",
                    "currency": vq.get("currency") or "USD",
                    "name": vq.get("name"),
                    "regular_price": vq.get("regular_price"),
                    "regular_time": vq.get("regular_time"),
                }

    # 3순위: 네이버 해외주식 실시간 API
    # (overMarketPriceInfo.tradingSessionType: OVERNIGHT / PRE_MARKET / AFTER_MARKET)
    naver_session = {"DAY": "OVERNIGHT", "PRE": "PRE_MARKET", "POST": "AFTER_MARKET"}[session]
    nq = _fetch_naver_us_quote(ticker)
    if nq and nq.get("over"):
        over = nq["over"]
        ts = over.get("timestamp")
        if over.get("session_type") == naver_session and _positive_number(over.get("price")) and in_window(ts):
            return {
                "price": over["price"],
                "timestamp": int(ts),
                "source": "naver",
                "currency": nq.get("currency") or "USD",
                "name": nq.get("name"),
                "regular_price": nq.get("regular_price"),
                "regular_time": nq.get("regular_time"),
            }

    return None


def _daily_bars_from_chart(chart_result, ticker):
    """Yahoo 일봉 chart result에서 [(ts, close)] 목록을 생성합니다.

    마지막 봉의 close가 누락/비정상이고 meta.regularMarketPrice가 유효하며
    regularMarketTime의 시장 현지 날짜가 마지막 봉 날짜와 같으면 그 값으로 채웁니다.
    그 외 누락된 close는 건너뜁니다.
    """
    if not isinstance(chart_result, dict):
        return []
    timestamps = chart_result.get("timestamp") or []
    try:
        quote = (chart_result.get("indicators", {}).get("quote") or [{}])[0]
    except (AttributeError, IndexError, TypeError):
        quote = {}
    if not isinstance(quote, dict):
        quote = {}
    closes = quote.get("close") or []
    meta = chart_result.get("meta") or {}
    last_idx = len(timestamps) - 1
    fill_price = meta.get("regularMarketPrice") if isinstance(meta, dict) else None
    fill_time = meta.get("regularMarketTime") if isinstance(meta, dict) else None
    fill_valid = (_positive_number(fill_price) and isinstance(fill_time, (int, float)))
    bars = []
    for idx, ts in enumerate(timestamps):
        close = closes[idx] if idx < len(closes) else None
        if not _positive_number(close):
            if (idx == last_idx and fill_valid
                    and toss_api.market_local_date_str(fill_time, ticker)
                    == toss_api.market_local_date_str(ts, ticker)):
                close = fill_price
            else:
                continue
        bars.append((ts, close))
    return bars


def _previous_trading_date(session_date, is_trading_day):
    """Return the trading day preceding the given market session date."""
    day = datetime.fromisoformat(session_date) - timedelta(days=1)
    for _ in range(14):
        if is_trading_day(day):
            return day.strftime("%Y-%m-%d")
        day -= timedelta(days=1)
    return None


def _get_nasdaq_previous_close(ticker, instrument_type, trade_date):
    """Read an exact dated US stock/ETF close from Nasdaq."""
    global _nasdaq_fail_until
    if not trade_date:
        return None
    assetclasses = {"EQUITY": ("stocks",), "ETF": ("etf",)}.get(
        instrument_type, ("stocks", "etf")
    )
    cache_key = (ticker, trade_date)
    if cache_key in _nasdaq_close_cache:
        return _nasdaq_close_cache[cache_key]
    if time.time() < _nasdaq_fail_until:
        return None

    next_date = (datetime.fromisoformat(trade_date) + timedelta(days=1)).strftime("%Y-%m-%d")
    for assetclass in assetclasses:
        params = urllib.parse.urlencode({
            "assetclass": assetclass, "fromdate": trade_date,
            "todate": next_date, "limit": 5,
        })
        url = f"https://api.nasdaq.com/api/quote/{urllib.parse.quote(ticker)}/historical?{params}"
        try:
            data = _make_request(url, retries=1)
            if data is None:
                _nasdaq_fail_until = time.time() + 300
                break
            if not isinstance(data, dict):
                continue
            if data.get("status", {}).get("rCode") != 200:
                continue
            rows = data.get("data", {}).get("tradesTable", {}).get("rows", [])
            for row in rows:
                row_date = datetime.strptime(row["date"], "%m/%d/%Y").strftime("%Y-%m-%d")
                if row_date == trade_date:
                    close = float(str(row["close"]).replace("$", "").replace(",", ""))
                    if math.isfinite(close) and close > 0:
                        _nasdaq_close_cache[cache_key] = close
                        return close
        except (AttributeError, KeyError, TypeError, ValueError, OSError):
            continue
    return None


def _get_us_previous_close(ticker, instrument_type, session_date, daily_bars,
                           meta=None, allow_fullday=False):
    """Resolve the prior US trading day's regular close from verified sources.

    Order: exact-dated daily bar (no network) → chart meta regularMarketPrice when
    its timestamp matches the prior trading date → Nasdaq → meta fulldayPrice-change.
    """
    trade_date = _previous_trading_date(session_date, market_calendar.is_us_trading_day)
    if not trade_date:
        return None
    bars = list(daily_bars or [])
    for ts, fallback_close in reversed(bars):
        if (toss_api.market_local_date_str(ts, ticker) == trade_date
                and _positive_number(fallback_close)):
            return fallback_close

    meta = meta if isinstance(meta, dict) else {}
    reg_price = meta.get("regularMarketPrice")
    reg_time = meta.get("regularMarketTime")
    if (_positive_number(reg_price) and isinstance(reg_time, (int, float))
            and toss_api.market_local_date_str(reg_time, ticker) == trade_date):
        return reg_price

    close = _get_nasdaq_previous_close(ticker, instrument_type, trade_date)
    if close is not None:
        return close

    if allow_fullday:
        fullday_price = meta.get("fulldayPrice")
        fullday_change = meta.get("fulldayChange")
        if (_positive_number(fullday_price)
                and isinstance(fullday_change, (int, float))
                and math.isfinite(fullday_change)):
            candidate = fullday_price - fullday_change
            if _positive_number(candidate):
                return candidate
    return None


def _extract_yahoo_period_bounds(meta, session_date, ticker):
    """Yahoo chart meta에서 session_date에 해당하는 pre/regular/post 시각 구간을 추출합니다."""
    bounds = {}
    periods_map = meta.get("tradingPeriods") if isinstance(meta, dict) else None
    if isinstance(periods_map, dict):
        for key in ("pre", "regular", "post"):
            for group in periods_map.get(key) or []:
                items = group if isinstance(group, list) else [group]
                for period in items:
                    if not isinstance(period, dict):
                        continue
                    start, end = period.get("start"), period.get("end")
                    if (isinstance(start, (int, float)) and isinstance(end, (int, float))
                            and toss_api.market_local_date_str(start, ticker) == session_date):
                        bounds[key] = (int(start), int(end))

    current = meta.get("currentTradingPeriod") if isinstance(meta, dict) else None
    if isinstance(current, dict):
        for key in ("pre", "regular", "post"):
            if key in bounds:
                continue
            period = current.get(key)
            if not isinstance(period, dict):
                continue
            start, end = period.get("start"), period.get("end")
            if (isinstance(start, (int, float)) and isinstance(end, (int, float))
                    and toss_api.market_local_date_str(start, ticker) == session_date):
                bounds[key] = (int(start), int(end))
    return bounds


def _extract_session_bars(minute_result, ticker, session_date, start_ts=None, end_ts=None):
    """분봉 응답에서 지정 거래일/세션 구간의 유효한 (ts, close, high, low) 목록을 추출합니다."""
    timestamps = minute_result.get("timestamp") or []
    quote = (minute_result.get("indicators", {}).get("quote") or [{}])[0]
    closes = quote.get("close") or []
    highs = quote.get("high") or []
    lows = quote.get("low") or []
    bars = []
    for idx, ts in enumerate(timestamps):
        if toss_api.market_local_date_str(ts, ticker) != session_date:
            continue
        if start_ts is not None and ts < start_ts:
            continue
        if end_ts is not None and ts >= end_ts:
            continue
        close = closes[idx] if idx < len(closes) else None
        if not _positive_number(close):
            continue
        high = highs[idx] if idx < len(highs) else None
        low = lows[idx] if idx < len(lows) else None
        if _positive_number(high) and _positive_number(low):
            if not (low <= close <= high):
                continue
        elif high is None and low is None:
            high = close
            low = close
        else:
            continue
        bars.append((ts, close, high, low))
    return bars


def _get_us_regular_close_for_date(ticker, session_date, daily_bars, minute_result=None,
                                   reg_bounds=None, ext_quote=None):
    """당일(또는 지정 거래일) 미국 정규장 종가를 확정된 데이터에서만 조회합니다."""
    for ts, close in reversed(list(daily_bars)):
        if toss_api.market_local_date_str(ts, ticker) == session_date and _positive_number(close):
            return close

    if isinstance(minute_result, dict):
        meta = minute_result.get("meta") or {}
        reg_price = meta.get("regularMarketPrice")
        reg_time = meta.get("regularMarketTime")
        if (_positive_number(reg_price) and isinstance(reg_time, (int, float))
                and toss_api.market_local_date_str(reg_time, ticker) == session_date):
            if not reg_bounds or reg_time >= reg_bounds[1] - 300:
                return reg_price
        if reg_bounds:
            reg_bars = _extract_session_bars(
                minute_result, ticker, session_date,
                start_ts=reg_bounds[0], end_ts=reg_bounds[1],
            )
            if reg_bars:
                return max(reg_bars, key=lambda bar: bar[0])[1]

    if isinstance(ext_quote, dict):
        reg_price = ext_quote.get("regular_price")
        reg_time = ext_quote.get("regular_time")
        if (_positive_number(reg_price) and isinstance(reg_time, (int, float))
                and toss_api.market_local_date_str(reg_time, ticker) == session_date):
            return reg_price
    return None


def _fetch_us_price_alert_snapshot(ticker):
    """미국 주식의 데이장·프리마켓·정규장·애프터마켓 가격 변동 스냅샷을 생성합니다."""
    now_epoch = time.time()
    now_et = _us_now_eastern_from_epoch(now_epoch)
    session_info = market_calendar.get_us_market_session(now_et)
    if not session_info["active"]:
        return None

    session = session_info["session"]
    session_date = session_info["session_date"]
    window_start = session_info["window_start"]
    window_end = session_info["window_end"]

    base = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(ticker)}"
    daily = _make_request(base + "?range=1mo&interval=1d&includePrePost=false")

    try:
        day = daily["chart"]["result"][0]
        day_meta = day.get("meta", {}) or {}
        daily_bars = _daily_bars_from_chart(day, ticker)
        instrument_type = day_meta.get("instrumentType")
    except (KeyError, IndexError, TypeError, AttributeError):
        return None

    # 1. 데이장(주간거래 / Overnight, 20:00~04:00 ET)
    if session == "DAY":
        ext = _fetch_us_extended_quote(ticker, "DAY", window_start, window_end)
        if not ext:
            return None
        trade_date = _previous_trading_date(session_date, market_calendar.is_us_trading_day)
        if instrument_type in ("EQUITY", "ETF"):
            previous_close = _get_us_previous_close(
                ticker, instrument_type, session_date, daily_bars,
                meta=day_meta, allow_fullday=True,
            )
        else:
            previous_close = None
            if trade_date:
                for ts, close in reversed(daily_bars):
                    if toss_api.market_local_date_str(ts, ticker) == trade_date and _positive_number(close):
                        previous_close = close
                        break
        if previous_close is None and trade_date:
            previous_close = _get_us_regular_close_for_date(
                ticker, trade_date, daily_bars, minute_result=day, ext_quote=ext,
            )
        if not _positive_number(previous_close):
            return None
        price = ext["price"]
        return {
            "current_price": price,
            "previous_close": previous_close,
            "session_high": price,
            "session_low": price,
            "session_date": session_date,
            "alert_session": "DAY",
            "alert_key_date": session_date,
            "baseline_label": "전일 정규장 종가",
            "quote_timestamp": ext["timestamp"],
            "currency": ext.get("currency") or day_meta.get("currency", "USD"),
            "name": day_meta.get("longName") or day_meta.get("shortName") or ext.get("name") or ticker,
        }

    # 2. 프리마켓 / 정규장 / 애프터마켓: range=2d로 당일 경계 누락을 방지합니다.
    intraday = _make_request(base + "?range=2d&interval=1m&includePrePost=true")
    minute = None
    minute_meta = {}
    try:
        minute = intraday["chart"]["result"][0]
        minute_meta = minute.get("meta", {}) or {}
    except (KeyError, IndexError, TypeError, AttributeError):
        minute = None

    bounds = _extract_yahoo_period_bounds(minute_meta, session_date, ticker)
    day_midnight = datetime.fromisoformat(session_date)
    cal_pre_start = market_calendar._us_et_naive_to_epoch(day_midnight.replace(hour=4))
    cal_reg_start = market_calendar._us_et_naive_to_epoch(day_midnight.replace(hour=9, minute=30))
    cal_reg_end = market_calendar._us_et_naive_to_epoch(
        day_midnight.replace(hour=session_info["regular_end_hour"])
    )
    cal_post_end = market_calendar._us_et_naive_to_epoch(
        day_midnight.replace(hour=session_info["regular_end_hour"] + 4)
    )

    pre_bounds = bounds.get("pre") or (cal_pre_start, cal_reg_start)
    reg_bounds = bounds.get("regular") or (cal_reg_start, cal_reg_end)
    post_bounds = bounds.get("post") or (reg_bounds[1], cal_post_end)

    # 거래소 실제 조기 폐장 등으로 정규장이 이미 종료됐다면 POST로 전환합니다.
    if session == "REGULAR" and now_epoch >= reg_bounds[1]:
        session = "POST"

    if session == "POST":
        post_start, post_end = reg_bounds[1], post_bounds[1]
        bars = (_extract_session_bars(minute, ticker, session_date, start_ts=post_start, end_ts=post_end)
                if minute else [])
        ext = None
        if not bars or (now_epoch - max(bar[0] for bar in bars) > 90):
            ext = _fetch_us_extended_quote(ticker, "POST", post_start, post_end)
            if ext:
                bars.append((ext["timestamp"], ext["price"], ext["price"], ext["price"]))
        if not bars:
            return None
        previous_close = _get_us_regular_close_for_date(
            ticker, session_date, daily_bars,
            minute_result=minute, reg_bounds=reg_bounds, ext_quote=ext,
        )
        if not _positive_number(previous_close):
            return None
        latest = max(bars, key=lambda bar: bar[0])
        return {
            "current_price": latest[1],
            "previous_close": previous_close,
            "session_high": max(bar[2] for bar in bars),
            "session_low": min(bar[3] for bar in bars),
            "session_date": session_date,
            "alert_session": "POST",
            "alert_key_date": f"{session_date}:POST",
            "baseline_label": "당일 정규장 종가",
            "quote_timestamp": latest[0],
            "currency": minute_meta.get("currency") or day_meta.get("currency", "USD"),
            "name": (minute_meta.get("longName") or minute_meta.get("shortName")
                     or day_meta.get("longName") or day_meta.get("shortName")
                     or (ext or {}).get("name") or ticker),
        }

    # PRE 또는 REGULAR: 기준가는 전일 정규장 종가
    if instrument_type in ("EQUITY", "ETF"):
        previous_close = _get_us_previous_close(
            ticker, instrument_type, session_date, daily_bars,
            meta=day_meta, allow_fullday=True,
        )
    else:
        prev_date = _previous_trading_date(session_date, market_calendar.is_us_trading_day)
        previous_close = None
        if prev_date:
            for ts, close in reversed(daily_bars):
                if toss_api.market_local_date_str(ts, ticker) == prev_date and _positive_number(close):
                    previous_close = close
                    break
    if not _positive_number(previous_close):
        trade_date = _previous_trading_date(session_date, market_calendar.is_us_trading_day)
        if trade_date:
            previous_close = _get_us_regular_close_for_date(
                ticker, trade_date, daily_bars, minute_result=day,
            )
    if not _positive_number(previous_close):
        return None

    if session == "PRE":
        pre_start, pre_end = pre_bounds[0], reg_bounds[0]
        bars = (_extract_session_bars(minute, ticker, session_date, start_ts=pre_start, end_ts=pre_end)
                if minute else [])
        ext = None
        if not bars or (now_epoch - max(bar[0] for bar in bars) > 90):
            ext = _fetch_us_extended_quote(ticker, "PRE", pre_start, pre_end)
            if ext:
                bars.append((ext["timestamp"], ext["price"], ext["price"], ext["price"]))
    else:
        bars = (_extract_session_bars(
            minute, ticker, session_date,
            start_ts=pre_bounds[0], end_ts=reg_bounds[1],
        ) if minute else [])
        ext = None

    if not bars:
        return None
    latest = max(bars, key=lambda bar: bar[0])
    return {
        "current_price": latest[1],
        "previous_close": previous_close,
        "session_high": max(bar[2] for bar in bars),
        "session_low": min(bar[3] for bar in bars),
        "session_date": session_date,
        "alert_session": session,
        "alert_key_date": session_date,
        "baseline_label": "전일 정규장 종가",
        "quote_timestamp": latest[0],
        "currency": minute_meta.get("currency") or day_meta.get("currency", "USD"),
        "name": (minute_meta.get("longName") or minute_meta.get("shortName")
                 or day_meta.get("longName") or day_meta.get("shortName")
                 or (ext or {}).get("name") or ticker),
    }


def fetch_price_alert_snapshot(ticker):
    """Fetch today's full minute range, including pre/post/overnight, independently of analysis.

    Use actual dated daily closes for the baseline: chartPreviousClose can refer
    to the beginning of a multi-day chart rather than the previous trading day.
    For US stocks, supports DAY (overnight), PRE, REGULAR, and POST sessions.
    """
    if not toss_api.is_korean_ticker(ticker):
        return _fetch_us_price_alert_snapshot(ticker)

    session_date = toss_api.market_local_date_str(time.time(), ticker)
    base = f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(ticker)}"
    daily = _make_request(base + "?range=1mo&interval=1d&includePrePost=false")
    intraday = _make_request(base + "?range=1d&interval=1m&includePrePost=true")
    try:
        day = daily["chart"]["result"][0]
        minute = intraday["chart"]["result"][0]
        daily_bars = _daily_bars_from_chart(day, ticker)
        prev_date = _previous_trading_date(session_date, market_calendar.is_korea_trading_day)
        previous_close = None
        if prev_date:
            for ts, close in daily_bars:
                if (toss_api.market_local_date_str(ts, ticker) == prev_date
                        and _positive_number(close)):
                    previous_close = close
                    break
        if previous_close is None:
            return None
        bars = _extract_session_bars(minute, ticker, session_date)
        if not bars:
            return None  # Never relabel yesterday's quote as a new session.
        latest = max(bars, key=lambda bar: bar[0])
        meta = minute.get("meta", {})
        return {"current_price": latest[1], "previous_close": previous_close,
                "session_high": max(bar[2] for bar in bars),
                "session_low": min(bar[3] for bar in bars),
                "session_date": session_date, "quote_timestamp": latest[0],
                "currency": meta.get("currency", "KRW"),
                "name": meta.get("longName") or meta.get("shortName") or ticker}
    except (KeyError, IndexError, TypeError, AttributeError):
        return None

def _make_request(url, retries=3, delay=2):
    """HTTP request helper with retry logic."""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/115.0.0.0 Safari/537.36"
    }
    
    ctx = net.build_ssl_context()
    
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, context=ctx, timeout=10) as response:
                if response.status == 200:
                    return json.loads(response.read().decode("utf-8"))
        except Exception as exc:
            if attempt < retries - 1:
                time.sleep(delay)
                continue
            print(f"Request failed for {url}: {exc}")
    return None


def is_toss_enabled():
    """Check if Toss Open API is configured."""
    return toss_api.is_configured()


def fetch_current_prices_batch(tickers):
    """
    Fetch current prices for multiple tickers.
    Uses Toss API (fast, batch) if configured, otherwise falls back to individual Yahoo Finance requests.
    토스에서 일부 종목만 반환되면 누락된 종목만 개별 조회로 보완합니다.
    Returns: { ticker: {price, previous_close, currency} }
    """
    tickers = list(dict.fromkeys(
        t.strip().upper() for t in (tickers or []) if t and t.strip()
    ))
    if not tickers:
        return {}

    result = {}
    missing = list(tickers)
    toss_batch_broken = False

    # 1순위: 토스증권 Open API (배치 요청 1회)
    if toss_api.is_configured():
        toss_symbols = {ticker: toss_api.to_toss_symbol(ticker) for ticker in tickers}
        try:
            prices = toss_api.fetch_current_prices(list(toss_symbols.values()))
        except Exception:
            prices = None
        if prices:
            for ticker, sym in toss_symbols.items():
                info = prices.get(sym)
                if info and info.get("price") is not None:
                    result[ticker] = {
                        "price": info["price"],
                        "previous_close": None,  # Calculated from candles in fetch_stock_data
                        "currency": info.get("currency"),
                    }
            # 배치에서 누락된 종목(미지원 심볼 등)만 개별 조회 대상으로
            missing = [t for t in tickers if t not in result]
        else:
            # 배치 요청 자체가 실패/빈 응답인 경우 → 심볼별 토스 재시도는 중복 실패 호출이므로 생략
            toss_batch_broken = True

    # 2순위: 누락 종목만 개별 조회 (폴백, 병렬 처리)
    # 배치가 부분 성공한 경우 누락 종목은 토스 개별 재시도 후 Yahoo로 폴백
    if missing:
        def _fetch_missing(ticker):
            try:
                return ticker, fetch_current_price_only(ticker, allow_toss=not toss_batch_broken)
            except Exception:
                return ticker, None

        workers = min(8, len(missing))
        with ThreadPoolExecutor(max_workers=workers) as executor:
            # executor.map은 입력 순서를 유지하므로 결과 dict의 순서도 유지됨
            for ticker, data in executor.map(_fetch_missing, missing):
                if data:
                    result[ticker] = data
    return result


def _meta_previous_close(meta):
    """Yahoo chart meta에서 전일 정규장 종가를 추출합니다 (chartPreviousClose 제외)."""
    if not isinstance(meta, dict):
        return None
    previous_close = meta.get("previousClose") or meta.get("regularMarketPreviousClose")
    if _positive_number(previous_close):
        return previous_close
    fullday_price = meta.get("fulldayPrice")
    fullday_change = meta.get("fulldayChange")
    if (_positive_number(fullday_price)
            and isinstance(fullday_change, (int, float))
            and math.isfinite(fullday_change)):
        candidate = fullday_price - fullday_change
        if _positive_number(candidate):
            return candidate
    return None


def _get_realtime_price(ticker):
    """
    Get latest valid price from extended/overnight quotes or 1m/5m candles.
    Falls back to previous close if no data available.
    Returns: (current_price, previous_close, currency, market_state)
    """
    is_us = not toss_api.is_korean_ticker(ticker)
    session_info = (market_calendar.get_us_market_session(_us_now_eastern_from_epoch())
                    if is_us else None)
    if is_us and session_info["session"] == "DAY":
        ext = _fetch_us_extended_quote(
            ticker, "DAY", session_info["window_start"], session_info["window_end"]
        )
        if ext:
            return ext["price"], None, ext.get("currency") or "USD", "DAY"
        return None, None, None, "DAY"

    encoded_ticker = urllib.parse.quote(ticker)

    current_price = None
    previous_close = None
    currency = None
    market_state = None
    latest_ts = None

    # Try 1m candles first (2d range)
    url_1m = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded_ticker}"
        f"?range=2d&interval=1m&includePrePost=true"
    )
    data_1m = _make_request(url_1m)

    if data_1m:
        try:
            result = data_1m.get("chart", {}).get("result", [{}])[0]
            meta = result.get("meta", {})

            currency = meta.get("currency", "USD")
            market_state = meta.get("marketState", "UNKNOWN")

            previous_close = _meta_previous_close(meta)

            # Use last valid close from 1m candles
            timestamps_1m = result.get("timestamp", [])
            closes_1m = result.get("indicators", {}).get("quote", [{}])[0].get("close", [])
            for i in range(len(closes_1m) - 1, -1, -1):
                if closes_1m[i] is not None:
                    current_price = closes_1m[i]
                    if i < len(timestamps_1m):
                        latest_ts = timestamps_1m[i]
                    break

            if current_price is None:
                current_price = meta.get("regularMarketPrice")

            if (is_us and session_info["active"] and latest_ts is not None
                    and session_info["window_start"] is not None
                    and latest_ts < session_info["window_start"] - 300):
                current_price = None
                latest_ts = None
        except (IndexError, AttributeError, TypeError):
            pass

    # Fallback to 5m candles if 1m failed
    if current_price is None:
        url_5m = (
            f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded_ticker}"
            f"?range=5d&interval=5m&includePrePost=true"
        )
        data_5m = _make_request(url_5m)

        if data_5m:
            try:
                result = data_5m.get("chart", {}).get("result", [{}])[0]
                meta = result.get("meta", {})

                if currency is None:
                    currency = meta.get("currency", "USD")
                if market_state is None:
                    market_state = meta.get("marketState", "UNKNOWN")
                if previous_close is None:
                    previous_close = _meta_previous_close(meta)

                timestamps_5m = result.get("timestamp", [])
                closes_5m = result.get("indicators", {}).get("quote", [{}])[0].get("close", [])
                for i in range(len(closes_5m) - 1, -1, -1):
                    if closes_5m[i] is not None:
                        current_price = closes_5m[i]
                        if i < len(timestamps_5m):
                            latest_ts = timestamps_5m[i]
                        break

                if current_price is None:
                    current_price = meta.get("regularMarketPrice")

                if (is_us and session_info["active"] and latest_ts is not None
                        and session_info["window_start"] is not None
                        and latest_ts < session_info["window_start"] - 300):
                    current_price = None
                    latest_ts = None
            except (IndexError, AttributeError, TypeError):
                pass

    # 프리·애프터마켓에서 분봉이 누락되었거나 지연된 경우 실시간 확장 세션 시세로 보완
    if is_us:
        if session_info["session"] in ("PRE", "POST"):
            if latest_ts is None or time.time() - latest_ts > 90:
                ext = _fetch_us_extended_quote(
                    ticker, session_info["session"],
                    session_info["window_start"], session_info["window_end"],
                )
                if ext and (latest_ts is None or ext["timestamp"] > latest_ts):
                    current_price = ext["price"]
                    currency = ext.get("currency") or currency or "USD"
                    market_state = session_info["session"]

    return current_price, previous_close, currency, market_state


def _parse_yahoo_chart(data, min_points, fill_last_close=False, ticker=None):
    """Yahoo chart 응답 → 정제된 OHLCV dict. 비정상 봉/부족 데이터는 None.

    fill_last_close=True이면 마지막 봉의 close가 누락됐을 때 meta.regularMarketPrice를
    사용합니다(regularMarketTime의 시장 현지 날짜가 마지막 봉 날짜와 같을 때만).
    """
    try:
        result = data.get("chart", {}).get("result", [{}])[0]
        meta = result.get("meta", {})
        timestamps = result.get("timestamp", [])
        quote = result.get("indicators", {}).get("quote", [{}])[0]
    except (AttributeError, IndexError, TypeError):
        return None
    if not isinstance(timestamps, list) or not timestamps:
        return None
    columns = {name: quote.get(name, []) for name in ("close", "high", "low", "open", "volume")}
    cleaned = {key: [] for key in SERIES_KEYS}

    def finite(value):
        return isinstance(value, (int, float)) and math.isfinite(value) and value > 0

    last_idx = len(timestamps) - 1
    last_close_fill = None
    prev_close_fill = None
    prev_trade_date = None
    if fill_last_close and ticker:
        close_col = columns.get("close") or []
        last_close = close_col[last_idx] if last_idx < len(close_col) else None
        if not finite(last_close):
            reg_price = meta.get("regularMarketPrice")
            reg_time = meta.get("regularMarketTime")
            if (_positive_number(reg_price) and isinstance(reg_time, (int, float))
                    and toss_api.market_local_date_str(reg_time, ticker)
                    == toss_api.market_local_date_str(timestamps[last_idx], ticker)):
                last_close_fill = reg_price
        if not toss_api.is_korean_ticker(ticker):
            session_info = market_calendar.get_us_market_session(_us_now_eastern_from_epoch())
            if session_info["session"] != "POST":
                prev_trade_date = _previous_trading_date(
                    session_info["session_date"], market_calendar.is_us_trading_day)
                full_price = meta.get("fulldayPrice")
                full_change = meta.get("fulldayChange")
                if (_positive_number(full_price) and isinstance(full_change, (int, float))
                        and math.isfinite(full_change)):
                    candidate = full_price - full_change
                    if _positive_number(candidate):
                        prev_close_fill = candidate

    for i, ts in enumerate(timestamps):
        bar = {name: (cols[i] if i < len(cols) else None) for name, cols in columns.items()}
        if i == last_idx and last_close_fill is not None and not finite(bar["close"]):
            bar["close"] = last_close_fill
        elif (prev_close_fill is not None and prev_trade_date and not finite(bar["close"])
                and toss_api.market_local_date_str(ts, ticker) == prev_trade_date
                and finite(bar["high"]) and finite(bar["low"])
                and bar["low"] <= prev_close_fill <= bar["high"]):
            bar["close"] = prev_close_fill
        if not (finite(bar["close"]) and finite(bar["high"]) and finite(bar["low"]) and finite(bar["open"])):
            continue
        cleaned["timestamps"].append(ts)
        cleaned["closes"].append(bar["close"])
        cleaned["highs"].append(bar["high"])
        cleaned["lows"].append(bar["low"])
        cleaned["opens"].append(bar["open"])
        volume = bar["volume"]
        cleaned["volumes"].append(volume if finite(volume) else 0)
    if len(cleaned["closes"]) < min_points:
        return None
    cleaned["currency"] = meta.get("currency", "USD")
    cleaned["name"] = meta.get("longName") or meta.get("shortName")
    cleaned["market_state"] = meta.get("marketState", "UNKNOWN")
    cleaned["instrument_type"] = meta.get("instrumentType")
    return cleaned


def _chart_meta(data):
    """Yahoo chart 응답의 meta dict (없으면 빈 dict)."""
    try:
        return data.get("chart", {}).get("result", [{}])[0].get("meta", {}) or {}
    except (AttributeError, IndexError, TypeError):
        return {}


def _get_daily_data(ticker, range_str="1y"):
    """
    Fetch daily OHLCV data for technical indicators.
    Returns: { closes, highs, lows, opens, volumes, timestamps, currency, previous_close, instrument_type }
    """
    encoded_ticker = urllib.parse.quote(ticker)
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded_ticker}?range={range_str}&interval=1d&includePrePost=false"

    data = _make_request(url)
    if not data:
        return None

    cleaned = _parse_yahoo_chart(data, min_points=20, fill_last_close=True, ticker=ticker)
    if not cleaned:
        return None

    # 일봉의 거래일을 시장 현지 날짜로 판별합니다. currentTradingPeriod.regular.start는
    # 장 마감 후 다음 세션으로 넘어갈 수 있어 오늘 일봉과 비교할 기준으로 부적합합니다.
    instrument_type = cleaned["instrument_type"]
    if not toss_api.is_korean_ticker(ticker) and instrument_type in ("EQUITY", "ETF"):
        session_info = market_calendar.get_us_market_session(_us_now_eastern_from_epoch())
        prev_close = _get_us_previous_close(
            ticker, instrument_type, session_info["session_date"],
            zip(cleaned["timestamps"], cleaned["closes"]),
            meta=_chart_meta(data),
            allow_fullday=(session_info["session"] != "POST"),
        )
    else:
        prev_close = toss_api._compute_previous_close(cleaned, ticker)

    if (prev_close is None or prev_close <= 0) and instrument_type not in ("EQUITY", "ETF"):
        # 마지막 캔들 종가가 없으면 meta 값 사용 (최종 fallback)
        meta = _chart_meta(data)
        prev_close = (meta.get("previousClose") or
                     meta.get("regularMarketPreviousClose") or
                     meta.get("chartPreviousClose"))

    cleaned["previous_close"] = prev_close
    return cleaned


def _get_intraday_data(ticker, interval="5m", range_str="5d"):
    """
    분/시간봉 데이터를 가져옵니다 (기술적 지표 계산용).
    
    interval: 5m, 15m, 30m, 60m, 1h
    range: 1d, 5d, 1mo, 3mo (interval에 따라 적절히 선택)
    
    반환: { closes, highs, lows, opens, volumes, timestamps, currency }
    """
    encoded_ticker = urllib.parse.quote(ticker)
    # 프리/애프터마켓의 저유동성 봉이 단기 지표를 왜곡하지 않도록 정규장 봉만 사용합니다.
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded_ticker}?range={range_str}&interval={interval}&includePrePost=false"

    data = _make_request(url)
    if not data:
        return None

    # 지표 계산에 필요한 최소 데이터 포인트 (MACD에 slow(26) + signal(9) = 35 필요)
    cleaned = _parse_yahoo_chart(data, min_points=40)
    if not cleaned:
        return None
    return {key: cleaned[key] for key in SERIES_KEYS + ("currency", "name")}


def _get_weekly_data(ticker):
    """
    주봉 데이터를 가져옵니다 (기술적 지표 계산용).
    range=2y, interval=1wk → 약 104개의 주봉 데이터
    반환: { closes, highs, lows, opens, volumes, timestamps, currency }
    """
    encoded_ticker = urllib.parse.quote(ticker)
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded_ticker}?range=2y&interval=1wk&includePrePost=true"

    data = _make_request(url)
    if not data:
        return None

    cleaned = _parse_yahoo_chart(data, min_points=40)
    if not cleaned:
        return None
    return {key: cleaned[key] for key in SERIES_KEYS + ("currency", "name")}


_highs_cache = {}


def fetch_highs_data(ticker):
    """
    종목의 역대 최고가와 52주 최고가를 전체 일봉 1회 조회로 가져옵니다.

    - 당일 봉은 최고가 계산에서 제외하고 session_high로 분리합니다.
    - 52주 최고가는 시장 현지 날짜 기준 최근 365일 봉에서 계산합니다.
    반환: {
        all_time_high, all_time_high_date, week52_high, week52_high_date,
        session_high, market_date, currency
    } 또는 None
    """
    ticker = ticker.strip().upper()
    encoded_ticker = urllib.parse.quote(ticker)
    market_date = toss_api.market_local_date_str(time.time(), ticker)
    cache_key = (ticker, market_date)
    cached = _highs_cache.get(cache_key)
    if cached is not None:
        return cached

    cutoff = (datetime.strptime(market_date, "%Y-%m-%d") - timedelta(days=365)).strftime("%Y-%m-%d")
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded_ticker}"
        f"?period1=0&period2={int(time.time()) + 86400}&interval=1d&includePrePost=false"
    )
    data = _make_request(url)
    if not data:
        return None

    try:
        result = data.get("chart", {}).get("result", [{}])[0]
        meta = result.get("meta", {})
        currency = meta.get("currency", "USD")
        timestamps = result.get("timestamp", [])
        quote = result.get("indicators", {}).get("quote", [{}])[0]
        highs = quote.get("high", [])

        all_time_high = None
        all_time_high_date = None
        week52_high = None
        week52_high_date = None
        session_high = None

        for i, ts in enumerate(timestamps):
            if i >= len(highs) or highs[i] is None:
                continue
            high = highs[i]
            if not isinstance(high, (int, float)) or not math.isfinite(high) or high <= 0:
                continue
            bar_date = toss_api.market_local_date_str(ts, ticker)
            if bar_date == market_date:
                session_high = high if session_high is None else max(session_high, high)
                continue
            if all_time_high is None or high > all_time_high:
                all_time_high = high
                all_time_high_date = bar_date
            if bar_date >= cutoff and (week52_high is None or high > week52_high):
                week52_high = high
                week52_high_date = bar_date
    except (IndexError, AttributeError, TypeError, ValueError):
        return None

    if all_time_high is None and week52_high is None:
        return None

    result = {
        "all_time_high": all_time_high,
        "all_time_high_date": all_time_high_date,
        "week52_high": week52_high,
        "week52_high_date": week52_high_date,
        "session_high": session_high,
        "market_date": market_date,
        "currency": currency or "USD",
    }
    if len(_highs_cache) > 256:
        _highs_cache.clear()
    _highs_cache[cache_key] = result
    return result


def fetch_stock_name(ticker):
    """
    종목명(회사명)을 가져옵니다.
    1순위: 토스증권 Open API (종목 마스터 조회)
    2순위: Yahoo Finance chart API의 meta.longName / meta.shortName
    실패 시 티커를 그대로 반환합니다.
    """
    ticker = ticker.strip().upper()

    # 1순위: 토스증권 Open API
    if toss_api.is_configured():
        try:
            toss_symbol = toss_api.to_toss_symbol(ticker)
            info_map = toss_api.fetch_stock_names([toss_symbol])
            if info_map:
                info = info_map.get(toss_symbol) or {}
                name = info.get("name") or info.get("englishName")
                if name:
                    return name
        except Exception as e:
            print(f"Error fetching stock name via Toss for {ticker}: {e}")

    # 2순위: Yahoo Finance
    encoded_ticker = urllib.parse.quote(ticker)
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded_ticker}?range=1d&interval=1d"
    
    try:
        data = _make_request(url)
        if data:
            result = data.get("chart", {}).get("result", [{}])[0]
            meta = result.get("meta", {})
            name = meta.get("longName") or meta.get("shortName")
            if name:
                return name
    except Exception as e:
        print(f"Error fetching stock name for {ticker}: {e}")
    
    return ticker


def _fetch_stock_data_toss(ticker, price_cache=None):
    """
    토스증권 Open API로 일봉 + 현재가 + 종목명을 가져옵니다.
    실패하거나 키가 없으면 None을 반환해 Yahoo Finance로 자동 폴백합니다.
    """
    try:
        daily = toss_api.build_daily_data(ticker, count=260)
        if not daily:
            return None

        toss_symbol = toss_api.to_toss_symbol(ticker)
        price_info = None
        if isinstance(price_cache, dict) and price_cache.get(ticker):
            price_info = price_cache[ticker]
        if not price_info:
            prices = toss_api.fetch_current_prices([toss_symbol])
            if prices and prices.get(toss_symbol):
                p = prices[toss_symbol]
                if p.get("price") is not None:
                    price_info = {"price": p["price"], "currency": p.get("currency")}

        current_price = price_info.get("price") if price_info else None
        if current_price is None:
            current_price = daily["closes"][-1]

        currency = (price_info or {}).get("currency") or daily.get("currency") or "USD"
        previous_close = daily.get("previous_close")
        if not toss_api.is_korean_ticker(ticker):
            session_date = market_calendar.get_us_market_session(_us_now_eastern_from_epoch())["session_date"]
            verified = _get_us_previous_close(
                ticker, None, session_date, zip(daily["timestamps"], daily["closes"])
            )
            if verified is not None:
                previous_close = verified

        return {
            "ticker": ticker,
            "name": fetch_stock_name(ticker),
            "currency": currency,
            "current_price": current_price,
            "previous_close": previous_close,
            "market_state": daily.get("market_state") or "UNKNOWN",
            "timestamps": daily["timestamps"],
            "closes": daily["closes"],
            "highs": daily["highs"],
            "lows": daily["lows"],
            "opens": daily["opens"],
            "volumes": daily["volumes"]
        }
    except Exception as e:
        print(f"Toss API fetch_stock_data failed for {ticker}: {e}")
        return None


def fetch_stock_data(ticker, price_cache=None):
    """
    종목의 일봉 데이터 + 실시간 현재가 + 종목명을 가져옵니다.
    - 토스증권 Open API가 설정되어 있으면 토스 API를 우선 사용합니다 (국내 서버, 더 빠름).
    - 토스 설정이 없거나 실패하면 Yahoo Finance API로 자동 폴백합니다.

    Returns a dictionary of cleaned stock data or None if failed.
    """
    ticker = ticker.strip().upper()

    # 1순위: 토스증권 Open API
    if toss_api.is_configured():
        toss_data = _fetch_stock_data_toss(ticker, price_cache)
        if toss_data:
            return toss_data

    # 2순위: Yahoo Finance - 일봉 데이터 (기술적 지표 계산용 + 전일종가)
    daily = _get_daily_data(ticker)
    if not daily:
        return None
    
    # 이번 조회에서 이미 받은 배치 가격은 Yahoo 폴백에서도 재사용합니다.
    cached = (price_cache or {}).get(ticker) or {}
    if cached.get("price") is not None:
        realtime_price = cached["price"]
        realtime_prev_close = cached.get("previous_close")
        currency = cached.get("currency")
        market_state = cached.get("market_state") or daily.get("market_state")
    else:
        realtime_price, realtime_prev_close, currency, market_state = _get_realtime_price(ticker)
    
    # currency가 None이면 일봉 데이터에서 가져옴
    if currency is None:
        currency = daily.get("currency", "USD")
    
    # 현재가 결정
    current_price = realtime_price
    if current_price is None:
        current_price = daily["closes"][-1]
    
    # 전일 종가: _get_daily_data에서 시장 현지 날짜 기준으로 계산
    previous_close = daily.get("previous_close")
    if previous_close is None and daily.get("instrument_type") not in ("EQUITY", "ETF"):
        previous_close = realtime_prev_close
    
    # 종목명 가져오기
    stock_name = daily.get("name") or fetch_stock_name(ticker)
    
    return {
        "ticker": ticker,
        "name": stock_name,
        "currency": currency,
        "current_price": current_price,
        "previous_close": previous_close,
        "market_state": market_state or "UNKNOWN",
        "timestamps": daily["timestamps"],
        "closes": daily["closes"],
        "highs": daily["highs"],
        "lows": daily["lows"],
        "opens": daily["opens"],
        "volumes": daily["volumes"]
    }


def fetch_stock_data_intraday(ticker, interval="5m", range_str="5d"):
    """
    5분봉(기본) 단기 데이터를 가져와서 기술적 지표 분석에 사용합니다.
    단기 트레이딩(1~2일) 예측에 적합합니다.
    
    interval: 5m, 15m, 30m, 60m, 1h
    range_str: 1d, 5d, 1mo (interval에 따라 자동 조정 권장)
    
    Returns a dictionary compatible with predictor functions, or None if failed.
    """
    ticker = ticker.strip().upper()
    
    # 1. 분봉 데이터
    intraday = _get_intraday_data(ticker, interval=interval, range_str=range_str)
    if not intraday:
        return None
    
    # 2. 현재가 (마지막 유효 close)
    closes = intraday["closes"]
    current_price = closes[-1] if closes else None
    if current_price is None:
        return None
    
    currency = intraday.get("currency", "USD")
    
    # interval에 따른 봉 이름
    interval_names = {
        "5m": "5분봉", "15m": "15분봉", "30m": "30분봉",
        "60m": "60분봉", "1h": "1시간봉"
    }
    candle_name = interval_names.get(interval, f"{interval}봉")
    
    return {
        "ticker": ticker,
        "currency": currency,
        "current_price": current_price,
        "timeframe": "intraday",
        "candle_name": candle_name,
        "interval": interval,
        "name": intraday.get("name"),
        "timestamps": intraday["timestamps"],
        "closes": intraday["closes"],
        "highs": intraday["highs"],
        "lows": intraday["lows"],
        "opens": intraday["opens"],
        "volumes": intraday["volumes"]
    }


def fetch_stock_data_weekly(ticker):
    """
    주봉 데이터를 가져와서 기술적 지표 분석에 사용합니다.
    장기 트레이딩(1~3개월) 예측에 적합합니다.
    
    Returns a dictionary compatible with predictor functions, or None if failed.
    """
    ticker = ticker.strip().upper()
    
    # 1. 주봉 데이터
    weekly = _get_weekly_data(ticker)
    if not weekly:
        return None
    
    # 2. 현재가 (마지막 유효 close)
    closes = weekly["closes"]
    current_price = closes[-1] if closes else None
    if current_price is None:
        return None
    
    currency = weekly.get("currency", "USD")
    
    return {
        "ticker": ticker,
        "currency": currency,
        "current_price": current_price,
        "timeframe": "weekly",
        "candle_name": "주봉",
        "interval": "1wk",
        "name": weekly.get("name"),
        "timestamps": weekly["timestamps"],
        "closes": weekly["closes"],
        "highs": weekly["highs"],
        "lows": weekly["lows"],
        "opens": weekly["opens"],
        "volumes": weekly["volumes"]
    }


def fetch_weekly_change(ticker):
    """
    지난 1주일간(월~금) 종목의 주간 변동률을 계산합니다.
    일봉 데이터(range=60d)에서 지난주 월요일 시가와 금요일 종가를 추출합니다.

    반환: {
        ticker, name, currency,
        week_start_date, week_end_date,
        week_start_price, week_end_price,
        change, change_pct
    } 또는 None
    """
    ticker = ticker.strip().upper()

    # 일봉 데이터 가져오기 (60일치)
    daily = _get_daily_data(ticker)
    if not daily or len(daily["closes"]) < 10:
        return None

    timestamps = daily["timestamps"]
    closes = daily["closes"]
    opens = daily["opens"]

    # 시장 현지 날짜 기준으로 지난주 월요일~금요일 범위 계산
    today = datetime.strptime(
        toss_api.market_local_date_str(time.time(), ticker), "%Y-%m-%d").date()
    this_monday = today - timedelta(days=today.weekday())
    last_monday_str = (this_monday - timedelta(days=7)).isoformat()
    last_friday_str = (this_monday - timedelta(days=3)).isoformat()

    # 지난주 월요일 시가와 금요일 종가 찾기
    week_start_price = None
    week_end_price = None
    week_start_date = None
    week_end_date = None
    is_korea = toss_api.is_korean_ticker(ticker)

    def _is_trading_date(date_str):
        day = datetime.strptime(date_str, "%Y-%m-%d")
        return (market_calendar.is_korea_trading_day(day) if is_korea
                else market_calendar.is_us_trading_day(day))

    for i in range(len(timestamps)):
        date_str = toss_api.market_local_date_str(timestamps[i], ticker)
        if date_str == last_monday_str:
            week_start_price = opens[i] if i < len(opens) and opens[i] is not None else closes[i]
            week_start_date = date_str
        if date_str == last_friday_str:
            week_end_price = closes[i]
            week_end_date = date_str

    # 금요일 데이터가 없으면 (휴장 등) 가장 가까운 이전 거래일 사용.
    # 금요일이 거래일이었다면 데이터 누락이므로 이전 거래일로 대체하지 않습니다.
    if week_end_price is None:
        if _is_trading_date(last_friday_str):
            return None
        for i in range(len(timestamps) - 1, -1, -1):
            date_str = toss_api.market_local_date_str(timestamps[i], ticker)
            if date_str < last_friday_str and date_str >= last_monday_str:
                week_end_price = closes[i]
                week_end_date = date_str
                break

    # 월요일 데이터가 없으면 (휴장 등) 가장 가까운 이후 거래일 사용.
    # 월요일이 거래일이었다면 데이터 누락이므로 화요일 시가로 대체하지 않습니다.
    if week_start_price is None:
        if _is_trading_date(last_monday_str):
            return None
        for i in range(len(timestamps)):
            date_str = toss_api.market_local_date_str(timestamps[i], ticker)
            if date_str > last_monday_str and date_str <= last_friday_str:
                week_start_price = opens[i] if i < len(opens) and opens[i] is not None else closes[i]
                week_start_date = date_str
                break

    if week_start_price is None or week_end_price is None or week_start_price <= 0:
        return None

    change = week_end_price - week_start_price
    change_pct = (change / week_start_price) * 100

    # 종목명 가져오기
    stock_name = daily.get("name") or fetch_stock_name(ticker)
    currency = daily.get("currency", "USD")

    return {
        "ticker": ticker,
        "name": stock_name,
        "currency": currency,
        "week_start_date": week_start_date,
        "week_end_date": week_end_date,
        "week_start_price": round(week_start_price, 2),
        "week_end_price": round(week_end_price, 2),
        "change": round(change, 2),
        "change_pct": round(change_pct, 2)
    }


def _fetch_current_price_only_toss(ticker, price_cache=None):
    """
    토스증권 Open API로 현재가를 조회합니다. 실패 시 None을 반환해 Yahoo로 폴백합니다.
    """
    try:
        daily = toss_api.build_daily_data(ticker, count=260)
        daily_prev_close = daily.get("previous_close") if daily else None
        if not toss_api.is_korean_ticker(ticker):
            session_date = market_calendar.get_us_market_session(_us_now_eastern_from_epoch())["session_date"]
            verified = _get_us_previous_close(
                ticker, None, session_date,
                zip(daily["timestamps"], daily["closes"]) if daily else [],
            )
            if verified is not None:
                daily_prev_close = verified

        toss_symbol = toss_api.to_toss_symbol(ticker)
        price_info = None
        if isinstance(price_cache, dict) and price_cache.get(ticker):
            price_info = price_cache[ticker]
        if not price_info:
            prices = toss_api.fetch_current_prices([toss_symbol])
            if prices and prices.get(toss_symbol):
                p = prices[toss_symbol]
                if p.get("price") is not None:
                    price_info = {"price": p["price"], "currency": p.get("currency")}

        if price_info and price_info.get("price") is not None:
            return {
                "price": price_info["price"],
                "previous_close": daily_prev_close,
                "currency": price_info.get("currency") or (daily.get("currency") if daily else None) or "USD"
            }

        # 현재가 없으면 일봉 마지막 종가로 폴백
        if daily and daily["closes"]:
            return {
                "price": daily["closes"][-1],
                "previous_close": daily_prev_close,
                "currency": daily.get("currency", "USD")
            }
    except Exception as e:
        print(f"Toss API fetch_current_price_only failed for {ticker}: {e}")
    return None


def fetch_current_price_only(ticker, price_cache=None, allow_toss=True):
    """
    가벼운 현재가 조회용 함수.
    - 토스증권 Open API 설정 시 토스로 우선 조회 (배치 현재가, 국내 서버, 더 빠름)
    - 미설정/실패 시 기존 Yahoo Finance 1분봉/5분봉 API로 조회
    - allow_toss=False 인 경우 토스를 건너뛰고 바로 Yahoo Finance로 조회합니다.
    반환: { price, previous_close, currency }
    """
    ticker = ticker.strip().upper()

    # 1순위: 토스증권 Open API
    if allow_toss and toss_api.is_configured():
        toss_price = _fetch_current_price_only_toss(ticker, price_cache)
        if toss_price:
            return toss_price

    # 2순위: Yahoo Finance - 일봉 데이터에서 전일 종가 조회 (가장 정확한 기준)
    daily = _get_daily_data(ticker)
    daily_prev_close = daily.get("previous_close") if daily else None
    
    # 2. 실시간 현재가 (1분봉 + 5분봉 API, 프리장/애프터장 포함)
    price, _, currency, _ = _get_realtime_price(ticker)
    
    if price is not None:
        return {
            "price": price,
            "previous_close": daily_prev_close,
            "currency": currency or "USD"
        }
    
    # 3. intraday 실패 시: 일봉 데이터로 fallback
    if daily and daily["closes"]:
        return {
            "price": daily["closes"][-1],
            "previous_close": daily_prev_close,
            "currency": daily.get("currency", "USD")
        }
    
    return None
