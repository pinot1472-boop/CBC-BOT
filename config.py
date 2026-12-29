import os


def _b(name, default=False):
    return os.environ.get(name, str(default)).strip().lower() in ("1", "true", "yes", "on")


def _i(name, default):
    try:
        return int(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _f(name, default):
    try:
        return float(os.environ.get(name, default))
    except (TypeError, ValueError):
        return default


def _s(name, default=""):
    return os.environ.get(name, default).strip()


def tf_to_ms(tf: str) -> int:
    """'1m','10m','1h','4h','1D','D' o numero suelto (minutos, estilo Pine)."""
    tf = (tf or "").strip().lower()
    if not tf:
        return 60_000
    if tf[-1].isdigit():
        return int(tf) * 60_000  # numero suelto = minutos
    unit = tf[-1]
    try:
        n = int(tf[:-1])
    except ValueError:
        return 60_000
    mult = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}.get(unit, 60)
    return n * mult * 1000


class Cfg:
    # BingX
    BINGX_API_KEY = _s("BINGX_API_KEY")
    BINGX_API_SECRET = _s("BINGX_API_SECRET")

    # Telegram
    TG_TOKEN = _s("TELEGRAM_BOT_TOKEN")
    TG_CHAT_ID = _s("TELEGRAM_CHAT_ID")

    # Trading
    TRADE_ENABLED = _b("TRADE_ENABLED", False)
    MARGIN_COIN = _s("MARGIN_COIN", "USDT")
    LEVERAGE = _i("LEVERAGE", 5)
    ORDER_NOTIONAL_USDT = _f("ORDER_NOTIONAL_USDT", 100.0)

    # Escaneo
    SCAN_INTERVAL_SEC = _i("SCAN_INTERVAL_SEC", 60)
    CANDLE_INTERVAL = _s("CANDLE_INTERVAL", "1m")
    HTF_TIMEFRAME = _s("HTF_TIMEFRAME", "10m")
    KLINE_LIMIT = _i("KLINE_LIMIT", 1000)
    MAX_SYMBOLS = _i("MAX_SYMBOLS", 0)
    SYMBOL_FILTER = [x.strip().upper() for x in _s("SYMBOL_FILTER").split(",") if x.strip()]
    # Cuantas senales (las mejores por score) enviar por ciclo. 0 = todas.
    TOP_SIGNALS = _i("TOP_SIGNALS", 3)

    # Senales CBC
    # SIGNAL_SOURCE: "ltf" (flip en TF del grafico), "htf" (flip en HTF), "both"
    SIGNAL_SOURCE = _s("SIGNAL_SOURCE", "ltf").lower()
    REQUIRE_HTF_AGREEMENT = _b("REQUIRE_HTF_AGREEMENT", False)

    # Filtros opcionales (igual que elementos del script original)
    USE_VWAP_FILTER = _b("USE_VWAP_FILTER", False)
    USE_EMA200_FILTER = _b("USE_EMA200_FILTER", False)
    USE_EMA_CLOUD_FILTER = _b("USE_EMA_CLOUD_FILTER", False)

    # Estado
    STATE_FILE = _s("STATE_FILE", "./data/state.json")

    BASE_MS = tf_to_ms(CANDLE_INTERVAL)
    HTF_MS = tf_to_ms(HTF_TIMEFRAME)


cfg = Cfg()