"""
Cliente de la API de BingX (open-api.bingx.com).

- Endpoints publicos: contratos swap y velas (klines) de cada par.
- Endpoints privados firmados con HMAC-SHA256 para colocar ordenes a mercado.

Documentacion: https://bingx-api.github.io/docs/
"""
import asyncio
import hashlib
import hmac
import logging
import time
from urllib.parse import urlencode

import aiohttp

log = logging.getLogger("bingx")

BASE_URL = "https://open-api.bingx.com"


class BingXError(Exception):
    pass


class BingXClient:
    def __init__(self, session: aiohttp.ClientSession, api_key: str = "", api_secret: str = ""):
        self.session = session
        self.api_key = api_key
        self.api_secret = api_secret
        self._contracts_cache = None
        self._contracts_cache_ts = 0.0
        self._topn_cache = None
        self._topn_cache_key = None
        self._topn_cache_ts = 0.0

    # ---------- helpers ----------
    @staticmethod
    def _unwrap(payload: dict) -> object:
        code = payload.get("code", 0)
        if code != 0:
            raise BingXError(f"BingX code={code} msg={payload.get('msg')}")
        return payload.get("data")

    async def _public_get(self, path: str, params: dict):
        url = f"{BASE_URL}{path}?{urlencode(params)}"
        async with self.session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as r:
            payload = await r.json(content_type=None)
        return self._unwrap(payload)

    async def _signed_post(self, path: str, params: dict):
        if not self.api_key or not self.api_secret:
            raise BingXError("Faltan BINGX_API_KEY / BINGX_API_SECRET")
        params = dict(params)
        params["timestamp"] = int(time.time() * 1000)
        query = urlencode(params)
        signature = hmac.new(
            self.api_secret.encode(), query.encode(), hashlib.sha256
        ).hexdigest()
        url = f"{BASE_URL}{path}?{query}&signature={signature}"
        headers = {"X-BX-APIKEY": self.api_key, "Content-Type": "application/json"}
        async with self.session.post(url, headers=headers, data=b"",
                                     timeout=aiohttp.ClientTimeout(total=15)) as r:
            payload = await r.json(content_type=None)
        return self._unwrap(payload)

    # ---------- publicos ----------
    async def swap_usdt_symbols(self, top_n: int = 0) -> list:
        """
        Pares perpetual swap cotizados en USDT.
        Si top_n > 0, devuelve los top_n con mayor volumen 24h (quoteVolume),
        consultando el ticker de cada simbolo (lento: se cachea 1 hora).
        Si top_n == 0, devuelve todos en el orden de la API.
        """
        now = time.time()
        cache_key = top_n or 0
        if (
            self._topn_cache
            and self._topn_cache_key == cache_key
            and now - self._topn_cache_ts < 3600
        ):
            return self._topn_cache

        if self._contracts_cache and now - self._contracts_cache_ts < 3600:
            pairs = self._contracts_cache
        else:
            data = await self._public_get("/openApi/swap/v2/quote/contracts", {})
            pairs = []
            for c in data or []:
                # currency = moneda de margen/cotizacion; status 1 = activo
                if str(c.get("currency", "")).upper() == "USDT" and c.get("status") == 1:
                    symbol = c.get("symbol", "")
                    if symbol:
                        pairs.append(symbol)
            self._contracts_cache = pairs
            self._contracts_cache_ts = now
            log.info("Contratos swap USDT en BingX: %d", len(pairs))

        if not top_n:
            return pairs

        # Top N por volumen 24h (una consulta de ticker por simbolo; se cachea)
        scored = []
        for symbol in pairs:
            try:
                t = await self._public_get(
                    "/openApi/swap/v2/quote/ticker", {"symbol": symbol}
                )
                qv = float((t or {}).get("quoteVolume") or 0)
            except (BingXError, TypeError, ValueError):
                qv = 0.0
            scored.append((symbol, qv))
            await asyncio.sleep(0.03)
        scored.sort(key=lambda p: -p[1])
        result = [s for s, _ in scored[:top_n]]
        self._topn_cache = result
        self._topn_cache_key = cache_key
        self._topn_cache_ts = now
        log.info("Top %d simbolos por volumen 24h (cacheado 1h)", top_n)
        return result

    async def klines(self, symbol: str, interval: str, limit: int) -> list:
        """Velas del swap. La API v3 devuelve dicts con campos nombre
        (time/open/high/low/close/volume). La ultima vela puede estar SIN confirmar."""
        data = await self._public_get(
            "/openApi/swap/v3/quote/klines",
            {"symbol": symbol, "interval": interval, "limit": limit},
        )
        out = []
        for k in data or []:
            try:
                out.append({
                    "time": int(k["time"]),
                    "open": float(k["open"]),
                    "high": float(k["high"]),
                    "low": float(k["low"]),
                    "close": float(k["close"]),
                    "volume": float(k.get("volume") or 0),
                })
            except (TypeError, ValueError, KeyError):
                continue
        out.sort(key=lambda c: c["time"])
        return out

    # ---------- privados (trading) ----------
    async def place_market_order(self, symbol: str, side: str, position_side: str,
                                 size: float) -> dict:
        """
        Orden a mercado en swap.
        side: BUY | SELL
        positionSide: LONG | SHORT (modo hedge; en modo one-way se mantiene el valor)
        """
        params = {
            "symbol": symbol,
            "side": side,
            "positionSide": position_side,
            "type": "MARKET",
            "marginCoin": "USDT",
            "size": f"{size}",
        }
        log.warning("ORDEN REAL -> %s", params)
        return self._signed_post("/openApi/swap/v2/trade/order", params)