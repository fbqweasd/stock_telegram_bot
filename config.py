import os

def load_dotenv(filepath=".env"):
    """Custom .env file parser to load environment variables without external packages."""
    if not os.path.exists(filepath):
        return
    
    with open(filepath, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            
            if "=" in line:
                key, val = line.split("=", 1)
                key = key.strip()
                val = val.strip()
                
                # Remove quotes if wrapped
                if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
                    val = val[1:-1]
                
                os.environ.setdefault(key, val)

def _int_env(name, default, minimum):
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw)
    except ValueError:
        raise SystemExit(f"❌ {name} must be an integer (현재 값: {raw!r})")
    if value < minimum:
        raise SystemExit(f"❌ {name} must be >= {minimum} (현재 값: {value})")
    return value

load_dotenv()

# System Configs
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
CHECK_INTERVAL = _int_env("CHECK_INTERVAL", 3600, 60)  # Default: 1 hour
PRICE_CHECK_INTERVAL = _int_env("PRICE_CHECK_INTERVAL", 60, 10)
MARKET_GUARD_INTERVAL = _int_env("MARKET_GUARD_INTERVAL", 30, 10)
DB_PATH = os.environ.get("DB_PATH", "data/stock_bot.db")

# Ensure data directory exists
db_dir = os.path.dirname(DB_PATH)
if db_dir and not os.path.exists(db_dir):
    os.makedirs(db_dir, exist_ok=True)

# Toss Securities Open API (optional)
TOSS_CLIENT_ID = os.environ.get("TOSS_CLIENT_ID", "")
TOSS_CLIENT_SECRET = os.environ.get("TOSS_CLIENT_SECRET", "")

# 운영 프록시 등으로 TLS 검증을 끌 수 없을 때만 1로 설정
ALLOW_INSECURE_TLS = os.environ.get("ALLOW_INSECURE_TLS", "").strip().lower() in ("1", "true", "yes")
