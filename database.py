import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from config import DB_PATH

_wal_enabled = False

@contextmanager
def get_connection():
    """Commit or roll back each operation, then always close its connection."""
    global _wal_enabled
    conn = sqlite3.connect(DB_PATH, timeout=30)
    try:
        if not _wal_enabled:
            try:
                conn.execute("PRAGMA journal_mode=WAL")
                _wal_enabled = True
            except sqlite3.DatabaseError:
                pass
        conn.execute("PRAGMA busy_timeout=30000")
        conn.execute("PRAGMA synchronous=NORMAL")
        with conn:
            yield conn
    finally:
        conn.close()

def init_db():
    """Initialize database tables if they don't exist."""
    with get_connection() as conn:
        cursor = conn.cursor()
        
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS subscriptions (
                chat_id INTEGER,
                ticker TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (chat_id, ticker)
            )
        """)
        
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS last_signals (
                chat_id INTEGER,
                ticker TEXT,
                signal_type TEXT,
                last_price REAL,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (chat_id, ticker, signal_type)
            )
        """)
        
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS last_prices (
                chat_id INTEGER,
                ticker TEXT,
                last_price REAL,
                last_alert_price REAL,
                alert_threshold_pct REAL DEFAULT 5.0,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (chat_id, ticker)
            )
        """)
        
        # Daily price alerts: one notification per (threshold, direction) per day
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS daily_price_alerts (
                chat_id INTEGER,
                ticker TEXT,
                alert_date TEXT,
                threshold_pct REAL,
                direction TEXT,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (chat_id, ticker, alert_date, threshold_pct, direction)
            )
        """)
        
        # Migrate old schema if needed
        cursor.execute("PRAGMA table_info(daily_price_alerts)")
        columns = cursor.fetchall()
        pk_columns = [col[1] for col in columns if col[5] > 0]
        if pk_columns and pk_columns != ["chat_id", "ticker", "alert_date", "threshold_pct", "direction"]:
            cursor.execute("ALTER TABLE daily_price_alerts RENAME TO daily_price_alerts_old")
            cursor.execute("""
                CREATE TABLE daily_price_alerts (
                    chat_id INTEGER,
                    ticker TEXT,
                    alert_date TEXT,
                    threshold_pct REAL,
                    direction TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    PRIMARY KEY (chat_id, ticker, alert_date, threshold_pct, direction)
                )
            """)
            cursor.execute("""
                INSERT OR IGNORE INTO daily_price_alerts (chat_id, ticker, alert_date, threshold_pct, direction, created_at)
                SELECT chat_id, ticker, alert_date, threshold_pct, direction, created_at FROM daily_price_alerts_old
            """)
            cursor.execute("DROP TABLE daily_price_alerts_old")
        
        # Chat notification topic settings
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS chat_topics (
                chat_id INTEGER PRIMARY KEY,
                message_thread_id INTEGER,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Alert settings: alert_level ('OFF' / 'MARKET' / 'IMPORTANT' / 'ALL')
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS chat_alert_settings (
                chat_id INTEGER PRIMARY KEY,
                alerts_enabled INTEGER NOT NULL DEFAULT 1,
                alert_level TEXT,
                updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)

        # Migrate: add alert_level column if missing
        cursor.execute("PRAGMA table_info(chat_alert_settings)")
        alert_setting_columns = [col[1] for col in cursor.fetchall()]
        if "alert_level" not in alert_setting_columns:
            cursor.execute("ALTER TABLE chat_alert_settings ADD COLUMN alert_level TEXT")
            cursor.execute("""
                UPDATE chat_alert_settings
                SET alert_level = CASE WHEN alerts_enabled = 0 THEN 'OFF' ELSE 'ALL' END
                WHERE alert_level IS NULL
            """)

        # Daily technical signal alerts: one per (ticker, signal_type) per day
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS daily_signal_alerts (
                chat_id INTEGER,
                ticker TEXT,
                signal_type TEXT,
                alert_date TEXT,
                price REAL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (chat_id, ticker, signal_type, alert_date)
            )
        """)

        # High breakout alerts: one per (ticker, alert_type) per day
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS high_breakout_alerts (
                chat_id INTEGER,
                ticker TEXT,
                alert_type TEXT,
                alert_date TEXT,
                price REAL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (chat_id, ticker, alert_type, alert_date)
            )
        """)

        # Weekly report sends: one per week
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS weekly_report_sends (
                chat_id INTEGER,
                week_start TEXT,
                sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (chat_id, week_start)
            )
        """)

        cursor.execute("""
            CREATE TABLE IF NOT EXISTS weekly_event_sends (
                chat_id INTEGER NOT NULL,
                week_start TEXT NOT NULL,
                sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (chat_id, week_start)
            )
        """)

        # Market safeguard sends: one per chat per event (sidecar/circuit breaker)
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS market_event_sends (
                chat_id INTEGER NOT NULL,
                event_key TEXT NOT NULL,
                sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (chat_id, event_key)
            )
        """)

        # Market summary sends: one per chat per alert type per market date
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS market_summary_sends (
                chat_id INTEGER NOT NULL,
                alert_type TEXT NOT NULL,
                alert_date TEXT NOT NULL,
                sent_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (chat_id, alert_type, alert_date)
            )
        """)

        # Recommendation alerts: STRONG BUY/STRONG SELL tracking
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS recommendation_alerts (
                chat_id INTEGER,
                ticker TEXT,
                alert_date TEXT,
                alert_type TEXT,
                price REAL,
                created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                PRIMARY KEY (chat_id, ticker, alert_date, alert_type)
            )
        """)

        # Prediction history: every user/alert prediction and its evaluated outcome
        cursor.execute("""
            CREATE TABLE IF NOT EXISTS prediction_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at TEXT NOT NULL,
                ticker TEXT NOT NULL,
                timeframe TEXT NOT NULL,
                recommendation TEXT NOT NULL,
                confidence INTEGER,
                score REAL,
                basis_price REAL NOT NULL,
                basis_date TEXT NOT NULL,
                horizon_days INTEGER NOT NULL,
                due_date TEXT NOT NULL,
                currency TEXT,
                evaluated_at TEXT,
                outcome_price REAL,
                forward_return_pct REAL,
                hit INTEGER,
                UNIQUE(ticker, timeframe, basis_date)
            )
        """)
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS idx_prediction_history_due "
            "ON prediction_history(evaluated_at, due_date)"
        )

        cursor.execute("CREATE INDEX IF NOT EXISTS idx_subscriptions_ticker ON subscriptions(ticker)")
        cursor.execute("UPDATE chat_alert_settings SET alerts_enabled = 0 WHERE alert_level = 'OFF'")
        conn.commit()

def add_subscription(chat_id, ticker):
    """Subscribe user to ticker. Returns True if added, False if already exists."""
    ticker = ticker.upper().strip()
    try:
        with get_connection() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "INSERT INTO subscriptions (chat_id, ticker) VALUES (?, ?)",
                (chat_id, ticker)
            )
            cursor.execute("""
                INSERT OR IGNORE INTO last_prices (chat_id, ticker, last_price, last_alert_price, alert_threshold_pct)
                VALUES (?, ?, NULL, NULL, 5.0)
            """, (chat_id, ticker))
            conn.commit()
            return True
    except sqlite3.IntegrityError:
        return False

def remove_subscription(chat_id, ticker):
    """Unsubscribe user from ticker. Returns True if deleted."""
    ticker = ticker.upper().strip()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "DELETE FROM subscriptions WHERE chat_id = ? AND ticker = ?",
            (chat_id, ticker)
        )
        removed = cursor.rowcount > 0
        cursor.execute(
            "DELETE FROM last_prices WHERE chat_id = ? AND ticker = ?",
            (chat_id, ticker)
        )
        conn.commit()
        return removed

def get_user_subscriptions(chat_id):
    """Get all tickers a user is subscribed to."""
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT ticker FROM subscriptions WHERE chat_id = ? ORDER BY ticker ASC",
            (chat_id,)
        )
        rows = cursor.fetchall()
        return [row[0] for row in rows]

def get_all_subscriptions():
    """Get all subscription mappings: [(chat_id, ticker), ...]"""
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT chat_id, ticker FROM subscriptions")
        return cursor.fetchall()

def get_unique_tickers():
    """Get all unique tickers with at least one subscriber."""
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT DISTINCT ticker FROM subscriptions")
        rows = cursor.fetchall()
        return [row[0] for row in rows]

def get_subscribers_for_ticker(ticker):
    """Get all chat IDs subscribed to a ticker."""
    ticker = ticker.upper().strip()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT chat_id FROM subscriptions WHERE ticker = ?", (ticker,))
        rows = cursor.fetchall()
        return [row[0] for row in rows]

# Signal tracking functions to prevent redundant alerts
def get_last_signal(chat_id, ticker, signal_type):
    """
    Checks if a specific signal was already triggered and returns its price and update time.
    """
    ticker = ticker.upper().strip()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT last_price, updated_at FROM last_signals WHERE chat_id = ? AND ticker = ? AND signal_type = ?",
            (chat_id, ticker, signal_type)
        )
        row = cursor.fetchone()
        if row:
            return {"price": row[0], "updated_at": row[1]}
        return None

def set_last_signal(chat_id, ticker, signal_type, price):
    """
    Registers or updates a triggered signal.
    """
    ticker = ticker.upper().strip()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT OR REPLACE INTO last_signals (chat_id, ticker, signal_type, last_price, updated_at)
            VALUES (?, ?, ?, ?, CURRENT_TIMESTAMP)
        """, (chat_id, ticker, signal_type, price))
        conn.commit()

def clear_last_signal(chat_id, ticker, signal_type):
    """
    Clears a registered signal (i.e., when price returns to normal).
    """
    ticker = ticker.upper().strip()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "DELETE FROM last_signals WHERE chat_id = ? AND ticker = ? AND signal_type = ?",
            (chat_id, ticker, signal_type)
        )
        conn.commit()
        return cursor.rowcount > 0

def clear_all_signals_for_ticker(chat_id, ticker):
    """
    Clears all tracked signals for a user's ticker. Useful when unsubscribing.
    """
    ticker = ticker.upper().strip()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "DELETE FROM last_signals WHERE chat_id = ? AND ticker = ?",
            (chat_id, ticker)
        )
        conn.commit()

# Price tracking functions for % change alerts
def set_last_price(chat_id, ticker, price):
    """
    Updates the last known price for a ticker.
    UPSERT 사용: 기존 행의 last_alert_price / alert_threshold_pct 는 보존됩니다.
    """
    ticker = ticker.upper().strip()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO last_prices (chat_id, ticker, last_price, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
            ON CONFLICT(chat_id, ticker) DO UPDATE SET
                last_price = excluded.last_price,
                updated_at = CURRENT_TIMESTAMP
        """, (chat_id, ticker, price))
        conn.commit()

def get_daily_alerts_for_date(chat_id, ticker, alert_date):
    """
    Returns all sent daily alerts for a specific user/ticker/date.
    Returns a list of dicts: [{threshold_pct, direction}, ...]
    """
    ticker = ticker.upper().strip()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT threshold_pct, direction FROM daily_price_alerts WHERE chat_id = ? AND ticker = ? AND alert_date = ?",
            (chat_id, ticker, alert_date)
        )
        rows = cursor.fetchall()
        return [{"threshold_pct": row[0], "direction": row[1]} for row in rows]

def record_daily_alert(chat_id, ticker, alert_date, threshold_pct, direction):
    """
    Records that a daily price alert was sent for a specific user/ticker/date.
    """
    ticker = ticker.upper().strip()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT OR IGNORE INTO daily_price_alerts (chat_id, ticker, alert_date, threshold_pct, direction)
            VALUES (?, ?, ?, ?, ?)
        """, (chat_id, ticker, alert_date, threshold_pct, direction))
        conn.commit()
        return cursor.rowcount > 0

# ================================================================
# Weekly report tracking (주간 리포트 전송 기록)
# 동일한 주(week_start)에는 1번만 전송하도록 관리
# ================================================================

def has_sent_weekly_events(chat_id, week_start):
    with get_connection() as conn:
        return conn.execute(
            "SELECT 1 FROM weekly_event_sends WHERE chat_id = ? AND week_start = ?",
            (chat_id, week_start),
        ).fetchone() is not None


def record_weekly_events_send(chat_id, week_start):
    with get_connection() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO weekly_event_sends (chat_id, week_start) VALUES (?, ?)",
            (chat_id, week_start),
        )


# ================================================================
# Market safeguard tracking (사이드카·서킷브레이커 알림 기록)
# 같은 날 같은 단계의 이벤트는 채팅방당 1번만 전송
# ================================================================

def has_sent_market_event(chat_id, event_key):
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT 1 FROM market_event_sends WHERE chat_id = ? AND event_key = ?",
            (chat_id, event_key),
        )
        return cursor.fetchone() is not None


def record_market_event_send(chat_id, event_key):
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "INSERT OR IGNORE INTO market_event_sends (chat_id, event_key) VALUES (?, ?)",
            (chat_id, event_key),
        )
        conn.commit()


def has_sent_high_breakout_alert(chat_id, ticker, alert_type, alert_date):
    with get_connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM high_breakout_alerts "
            "WHERE chat_id = ? AND ticker = ? AND alert_type = ? AND alert_date = ?",
            (chat_id, ticker, alert_type, alert_date),
        ).fetchone()
        return row is not None


def record_high_breakout_alert(chat_id, ticker, alert_type, alert_date, price):
    with get_connection() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO high_breakout_alerts "
            "(chat_id, ticker, alert_type, alert_date, price) VALUES (?, ?, ?, ?, ?)",
            (chat_id, ticker, alert_type, alert_date, price),
        )
        conn.commit()


def has_sent_market_summary(chat_id, alert_type, alert_date):
    with get_connection() as conn:
        row = conn.execute(
            "SELECT 1 FROM market_summary_sends "
            "WHERE chat_id = ? AND alert_type = ? AND alert_date = ?",
            (chat_id, alert_type, alert_date),
        ).fetchone()
        return row is not None


def record_market_summary_send(chat_id, alert_type, alert_date):
    with get_connection() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO market_summary_sends (chat_id, alert_type, alert_date) "
            "VALUES (?, ?, ?)",
            (chat_id, alert_type, alert_date),
        )
        conn.commit()


def has_sent_weekly_report(chat_id, week_start):
    """
    특정 사용자가 해당 주(week_start)에 주간 리포트를 이미 받았는지 확인합니다.
    """
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT 1 FROM weekly_report_sends WHERE chat_id = ? AND week_start = ?",
            (chat_id, week_start)
        )
        return cursor.fetchone() is not None


def record_weekly_report_send(chat_id, week_start):
    """
    주간 리포트를 보냈음을 기록합니다.
    """
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT OR IGNORE INTO weekly_report_sends (chat_id, week_start, sent_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
        """, (chat_id, week_start))
        conn.commit()
        return cursor.rowcount > 0


# ================================================================
# Chat topic settings (단체방 알림 토픽 설정)
# ================================================================

def set_chat_topic(chat_id, message_thread_id):
    """
    Sets the notification topic (message_thread_id) for a chat.
    """
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT OR REPLACE INTO chat_topics (chat_id, message_thread_id, updated_at)
            VALUES (?, ?, CURRENT_TIMESTAMP)
        """, (chat_id, message_thread_id))
        conn.commit()

def clear_chat_topic(chat_id):
    """
    Clears the notification topic setting for a chat (reverts to default/General).
    """
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("DELETE FROM chat_topics WHERE chat_id = ?", (chat_id,))
        conn.commit()

def get_chat_topic(chat_id):
    """
    Gets the notification topic (message_thread_id) for a chat.
    Returns the message_thread_id or None if not set.
    """
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT message_thread_id FROM chat_topics WHERE chat_id = ?", (chat_id,))
        row = cursor.fetchone()
        if row:
            return row[0]
        return None


# ================================================================
# 알람 수신 수준 (Alert Level) 설정
#   OFF      : 모든 자동 알람을 받지 않음
#   MARKET   : 장 마감 요약/주간 리포트 등 종목과 무관한 시장 메시지만 수신
#   IMPORTANT: 시장 메시지 + 개별 종목의 중요 알림(STRONG BUY/SELL, 급등락,
#              최고가 돌파)만 수신
#   ALL      : 모든 자동 알람을 수신 (기본값)
# ================================================================

ALERT_LEVELS = ("OFF", "MARKET", "IMPORTANT", "ALL")

ALERT_LEVEL_LABELS = {
    "OFF": "🔕 모든 알람 받지 않음",
    "MARKET": "🌍 시장 알림만 (장마감 요약 등)",
    "IMPORTANT": "⭐ 중요 알림 + 시장 알림",
    "ALL": "🔔 모든 알람 받기",
}


def set_chat_alert_level(chat_id, level):
    """
    Sets the alert receiving level for a chat.
    level must be one of ALERT_LEVELS ('OFF', 'MARKET', 'IMPORTANT', 'ALL').
    Returns True when the setting is stored successfully.
    """
    if level not in ALERT_LEVELS:
        raise ValueError(f"Invalid alert level: {level}")
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT OR REPLACE INTO chat_alert_settings
                (chat_id, alerts_enabled, alert_level, updated_at)
            VALUES (?, ?, ?, CURRENT_TIMESTAMP)
        """, (chat_id, 0 if level == "OFF" else 1, level))
        conn.commit()
        return True


def get_chat_alert_level(chat_id):
    """
    Returns the effective alert receiving level for a chat.
    Defaults to 'ALL' if no setting exists (기존 동작과 호환).
    alerts_enabled=0 은 마스터 스위치이므로 선택한 레벨과 무관하게 'OFF'.
    """
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT alert_level, alerts_enabled FROM chat_alert_settings WHERE chat_id = ?
        """, (chat_id,))
        row = cursor.fetchone()
    if row is None:
        return "ALL"
    alert_level, alerts_enabled = row[0], row[1]
    if not alerts_enabled:
        return "OFF"
    if alert_level in ALERT_LEVELS:
        return alert_level
    # 레거시 행(alert_level 이 비어있는 경우): alerts_enabled 값으로 판단
    return "ALL"


def level_allows(level, is_market_wide=False, is_important=False):
    """Pure helper: does an effective alert level allow this kind of alert?"""
    if level == "OFF":
        return False
    if level == "MARKET":
        return is_market_wide
    if level == "IMPORTANT":
        return is_market_wide or is_important
    return True  # 'ALL'


def should_send_alert(chat_id, is_market_wide=False, is_important=False):
    """
    Determines whether a chat should receive an alert of the given kind
    based on its configured alert level.
    - is_market_wide: 장마감 요약, 주간 리포트, 한국장 급등락, 지수 최고치 등
                      특정 종목과 무관한 시장 전체 메시지인지 여부
    - is_important:   STRONG BUY/SELL 권장, 급등락 변동, 역대/52주 최고가
                      돌파 같은 개별 종목의 중요 알림인지 여부
    """
    return level_allows(get_chat_alert_level(chat_id), is_market_wide, is_important)


def get_alert_levels(chat_ids):
    """{chat_id: effective level}. 행이 없으면 'ALL'."""
    ids = sorted({int(chat_id) for chat_id in chat_ids})
    if not ids:
        return {}
    levels = {chat_id: "ALL" for chat_id in ids}
    placeholders = ",".join("?" * len(ids))
    with get_connection() as conn:
        rows = conn.execute(
            f"SELECT chat_id, alert_level, alerts_enabled FROM chat_alert_settings "
            f"WHERE chat_id IN ({placeholders})", ids).fetchall()
    for chat_id, alert_level, alerts_enabled in rows:
        if not alerts_enabled:
            levels[chat_id] = "OFF"
        elif alert_level in ALERT_LEVELS:
            levels[chat_id] = alert_level
    return levels


def set_chat_alerts_enabled(chat_id, enabled):
    """
    Enables or disables automatic alerts for a chat without discarding the
    alert level the user picked. (마스터 스위치)
    enabled=False → OFF, enabled=True → 이전 레벨 복구(OFF 였다면 'ALL').
    Returns True when the setting is stored successfully.
    """
    with get_connection() as conn:
        row = conn.execute(
            "SELECT alert_level FROM chat_alert_settings WHERE chat_id = ?",
            (chat_id,)).fetchone()
        if row is None:
            conn.execute(
                "INSERT INTO chat_alert_settings (chat_id, alerts_enabled, alert_level) VALUES (?, ?, ?)",
                (chat_id, 1 if enabled else 0, "ALL"))
        elif enabled and row[0] == "OFF":
            conn.execute(
                "UPDATE chat_alert_settings SET alerts_enabled = 1, alert_level = 'ALL' WHERE chat_id = ?",
                (chat_id,))
        else:
            conn.execute(
                "UPDATE chat_alert_settings SET alerts_enabled = ? WHERE chat_id = ?",
                (1 if enabled else 0, chat_id))
    return True


def get_chat_alerts_enabled(chat_id):
    """
    Returns whether automatic alerts are enabled for a chat.
    Defaults to True if no setting exists.
    """
    with get_connection() as conn:
        row = conn.execute(
            "SELECT alerts_enabled FROM chat_alert_settings WHERE chat_id = ?",
            (chat_id,)).fetchone()
    if row is None:
        return True
    return bool(row[0])


# ================================================================
# 기술적 신호 일일 알림 추적 (하루 1회 제한)
# 20일선 돌파 등 상태가 하루에 여러 번 바뀌어도 유형당 1번만 알림
# ================================================================

def has_sent_signal_alert(chat_id, ticker, signal_type, alert_date):
    """
    특정 사용자가 특정 종목/신호 유형에 대해 해당 날짜에 이미 알림을 받았는지 확인합니다.
    """
    ticker = ticker.upper().strip()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            SELECT 1 FROM daily_signal_alerts
            WHERE chat_id = ? AND ticker = ? AND signal_type = ? AND alert_date = ?
        """, (chat_id, ticker, signal_type, alert_date))
        return cursor.fetchone() is not None


def record_signal_alert(chat_id, ticker, signal_type, alert_date, price=None):
    """
    해당 날짜에 신호 유형의 알림을 보냈음을 기록합니다.
    """
    ticker = ticker.upper().strip()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT OR IGNORE INTO daily_signal_alerts
                (chat_id, ticker, signal_type, alert_date, price)
            VALUES (?, ?, ?, ?, ?)
        """, (chat_id, ticker, signal_type, alert_date, price))
        conn.commit()
        return cursor.rowcount > 0


# ================================================================
# 매수/매도 권장 알림 (STRONG BUY/STRONG SELL) 추적
# 한 종목당 유형(STRONG_BUY/STRONG_SELL)별 하루 최대 1회
# ================================================================



def has_sent_recommendation_alert(chat_id, ticker, alert_date, alert_type):
    """
    특정 사용자가 특정 종목에 대해 해당 날짜에 특정 유형(STRONG_BUY/STRONG_SELL)의
    권장 알림을 이미 받았는지 확인합니다.
    """
    ticker = ticker.upper().strip()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute(
            "SELECT 1 FROM recommendation_alerts WHERE chat_id = ? AND ticker = ? AND alert_date = ? AND alert_type = ?",
            (chat_id, ticker, alert_date, alert_type)
        )
        return cursor.fetchone() is not None


def record_recommendation_alert(chat_id, ticker, alert_date, alert_type, price):
    """
    매수/매도 권장 알림을 보냈음을 기록합니다.
    """
    ticker = ticker.upper().strip()
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT OR IGNORE INTO recommendation_alerts (chat_id, ticker, alert_date, alert_type, price, created_at)
            VALUES (?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        """, (chat_id, ticker, alert_date, alert_type, price))
        conn.commit()
        return cursor.rowcount > 0


# ================================================================
# 예측 기록 및 결과 평가 (prediction_history)
# ================================================================

def record_prediction(ticker, timeframe, recommendation, confidence, score,
                      basis_price, basis_date, horizon_days, due_date, currency=None):
    """Insert or refresh a prediction keyed by (ticker, timeframe, basis_date)."""
    ticker = ticker.upper().strip()
    now_iso = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            INSERT INTO prediction_history
                (created_at, ticker, timeframe, recommendation, confidence, score,
                 basis_price, basis_date, horizon_days, due_date, currency)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(ticker, timeframe, basis_date) DO UPDATE SET
                created_at = excluded.created_at,
                recommendation = excluded.recommendation,
                confidence = excluded.confidence,
                score = excluded.score,
                basis_price = excluded.basis_price,
                horizon_days = excluded.horizon_days,
                due_date = excluded.due_date,
                currency = excluded.currency,
                evaluated_at = NULL,
                outcome_price = NULL,
                forward_return_pct = NULL,
                hit = NULL
        """, (
            now_iso, ticker, timeframe, recommendation, confidence, score,
            basis_price, basis_date, horizon_days, due_date, currency,
        ))
        conn.commit()
        return cursor.rowcount > 0


def get_unevaluated_predictions(limit=200):
    """Return pending predictions ordered by due date, then id."""
    with get_connection() as conn:
        conn.row_factory = sqlite3.Row
        rows = conn.execute("""
            SELECT * FROM prediction_history
            WHERE evaluated_at IS NULL
            ORDER BY due_date, id
            LIMIT ?
        """, (limit,)).fetchall()
    return [dict(row) for row in rows]


def record_prediction_outcome(prediction_id, outcome_price, forward_return_pct,
                              hit, evaluated_at=None):
    """Store the evaluated outcome for a prediction row."""
    if evaluated_at is None:
        evaluated_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    with get_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("""
            UPDATE prediction_history
            SET evaluated_at = ?, outcome_price = ?, forward_return_pct = ?, hit = ?
            WHERE id = ?
        """, (evaluated_at, outcome_price, forward_return_pct, hit, prediction_id))
        conn.commit()
        return cursor.rowcount > 0


def get_prediction_stats(days=90):
    """Aggregate evaluated predictions within the recent window, plus pending count."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).date().isoformat()
    with get_connection() as conn:
        conn.row_factory = sqlite3.Row
        pending = conn.execute(
            "SELECT COUNT(*) FROM prediction_history WHERE evaluated_at IS NULL"
        ).fetchone()[0]
        rows = conn.execute("""
            SELECT timeframe, recommendation,
                   COUNT(*) AS count,
                   SUM(CASE WHEN hit = 1 THEN 1 ELSE 0 END) AS hit_count,
                   AVG(forward_return_pct) AS avg_forward_return
            FROM prediction_history
            WHERE evaluated_at IS NOT NULL AND evaluated_at >= ?
            GROUP BY timeframe, recommendation
            ORDER BY timeframe, recommendation
        """, (cutoff,)).fetchall()

    result_rows = []
    evaluated = 0
    for row in rows:
        count = row["count"] or 0
        hit_count = row["hit_count"] or 0
        avg_return = row["avg_forward_return"]
        evaluated += count
        result_rows.append({
            "timeframe": row["timeframe"],
            "recommendation": row["recommendation"],
            "count": count,
            "hit_count": hit_count,
            "hit_rate": round(hit_count / count * 100, 2) if count else 0.0,
            "avg_forward_return": round(avg_return, 4) if avg_return is not None else None,
        })
    return {"rows": result_rows, "pending": pending, "evaluated": evaluated}


# ================================================================
# 보존 정책: 알림 전송 기록은 HISTORY_RETENTION_DAYS 일 이후 삭제한다.
# last_signals / last_prices 는 '현재 상태' 값이므로 유지한다.
# ================================================================

HISTORY_RETENTION_DAYS = 180


def prune_history(days=HISTORY_RETENTION_DAYS):
    """알림 전송 기록만 정리한다. last_signals/last_prices 는 상태값이므로 유지."""
    from datetime import datetime, timedelta, timezone
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%d")
    targets = (
        ("daily_price_alerts", "alert_date"),
        ("daily_signal_alerts", "alert_date"),
        ("high_breakout_alerts", "alert_date"),
        ("market_summary_sends", "alert_date"),
        ("recommendation_alerts", "alert_date"),
        ("weekly_report_sends", "week_start"),
        ("weekly_event_sends", "week_start"),
    )
    prediction_cutoff = (datetime.now(timezone.utc) - timedelta(days=365)).date().isoformat()
    with get_connection() as conn:
        for table, column in targets:
            conn.execute(f"DELETE FROM {table} WHERE {column} < ?", (cutoff,))
        conn.execute("DELETE FROM market_event_sends WHERE sent_at < ?", (cutoff,))
        conn.execute(
            "DELETE FROM prediction_history WHERE evaluated_at IS NOT NULL AND evaluated_at < ?",
            (prediction_cutoff,),
        )
    return cutoff
