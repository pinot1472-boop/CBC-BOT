"""
Scanner CBC (MapleStax CBC v2.00 portado):
  1. Descarga TODOS los pares swap USDT de BingX (o filtro/top-N por volumen).
  2. Para cada par baja velas del TF base (CANDLE_INTERVAL) y las remuestrea
     al HTF (HTF_TIMEFRAME) descartando la vela en curso.
  3. Calcula la maquina de estados CBC (close > high[1] / close < low[1],
     rupturas estrictas) en TF base y en HTF, solo sobre velas CONFIRMADAS.
  4. Senal = flip CBC en la fuente configurada (ltf/htf/both), con filtros
     opcionales: acuerdo HTF, VWAP, EMA200, nube EMA9/20.
  5. Envia senal a Telegram y, si TRADE_ENABLED=true, orden a mercado en BingX.
  6. Persiste estado (posicion y ultima senal por simbolo) en JSON.
"""
import asyncio
import json
import logging
import os
import time

import aiohttp

import cbc
import telegram
from bingx import BingXClient, BingXError
from cbc import Candle
from config import cfg

log = logging.getLogger("scanner")


class Scanner:
    def __init__(self, session: aiohttp.ClientSession, bingx: BingXClient):
        self.session = session
        self.bingx = bingx
        # state[symbol] = {"pos": -1|0|1, "last_signal_bar": ms}
        self.state: dict = self._load_state()
        self._cycle_count = 0

    # ---------- estado ----------
    def _load_state(self) -> dict:
        try:
            with open(cfg.STATE_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except (OSError, ValueError):
            pass
        return {}

    def _save_state(self):
        try:
            os.makedirs(os.path.dirname(cfg.STATE_FILE) or ".", exist_ok=True)
            with open(cfg.STATE_FILE, "w", encoding="utf-8") as f:
                json.dump(self.state, f)
        except OSError as e:
            log.warning("No se pudo guardar estado: %s", e)

    # ---------- ciclo ----------
    async def run_forever(self):
        log.info(
            "Scanner CBC iniciado | base=%s htf=%s source=%s | TRADE_ENABLED=%s",
            cfg.CANDLE_INTERVAL, cfg.HTF_TIMEFRAME, cfg.SIGNAL_SOURCE, cfg.TRADE_ENABLED,
        )
        while True:
            try:
                await self.scan_cycle()
            except Exception as e:  # noqa: BLE001
                log.exception("Error en ciclo de escaneo: %s", e)
            await asyncio.sleep(cfg.SCAN_INTERVAL_SEC)

    async def scan_cycle(self):
        # MAX_SYMBOLS > 0 -> top N por volumen 24h; 0 -> todos los pares USDT
        symbols = await self.bingx.swap_usdt_symbols(top_n=cfg.MAX_SYMBOLS)
        if cfg.SYMBOL_FILTER:
            symbols = [s for s in symbols if s in cfg.SYMBOL_FILTER]

        self._cycle_count += 1
        log.info("Ciclo #%d | %d simbolos", self._cycle_count, len(symbols))

        for symbol in symbols:
            try:
                await self.process_symbol(symbol)
            except BingXError as e:
                log.debug("%s: error API %s", symbol, e)
            except Exception as e:  # noqa: BLE001
                log.warning("%s: error %s", symbol, e)
            await asyncio.sleep(0.12)  # no saturar el rate limit publico

        self._save_state()

    # ---------- senal por simbolo ----------
    def _confirmed_rows(self, raw: list) -> list:
        """Descarta la ultima vela si aun no cerro (BingX envia la vela en curso)."""
        now_ms = int(time.time() * 1000)
        if raw and raw[-1]["time"] + cfg.BASE_MS > now_ms:
            return raw[:-1]
        return raw

    def _eval_symbol(self, candles: list):
        """Devuelve (senal, info) evaluado en la ultima vela confirmada.
        senal: 'LONG' | 'SHORT' | None."""
        if len(candles) < 3:
            return None, None

        # --- TF base (LTF) ---
        ltf_info = cbc.last_bar_info(candles)

        # --- HTF: remuestrear y evaluar (misma maquina de estados) ---
        htf_candles = cbc.resample(candles, cfg.HTF_MS, drop_incomplete=False)
        htf_info = cbc.last_bar_info(htf_candles) if len(htf_candles) >= 3 else None

        side = None
        source = None

        want_ltf = cfg.SIGNAL_SOURCE in ("ltf", "both")
        want_htf = cfg.SIGNAL_SOURCE in ("htf", "both")

        if want_ltf and ltf_info and ltf_info["bull_flip"]:
            side, source = "LONG", "LTF"
        elif want_ltf and ltf_info and ltf_info["bear_flip"]:
            side, source = "SHORT", "LTF"
        elif want_htf and htf_info and htf_info["bull_flip"]:
            side, source = "LONG", "HTF"
        elif want_htf and htf_info and htf_info["bear_flip"]:
            side, source = "SHORT", "HTF"

        if side is None:
            return None, (ltf_info, htf_info)

        # --- Filtro de acuerdo HTF (como las velas de agreement del script) ---
        if cfg.REQUIRE_HTF_AGREEMENT and htf_info:
            htf_bull = htf_info["state"]
            if (side == "LONG") != htf_bull:
                return None, (ltf_info, htf_info)

        # --- Filtros opcionales: VWAP / EMA200 / nube EMA9-20 ---
        last = candles[-1]
        if cfg.USE_VWAP_FILTER:
            v = cbc.vwap_anchored(candles)
            if v is not None and ((side == "LONG") != (last.close > v)):
                return None, (ltf_info, htf_info)
        if cfg.USE_EMA200_FILTER:
            e200 = cbc.ema_last(candles, 200)
            if e200 is not None and ((side == "LONG") != (last.close > e200)):
                return None, (ltf_info, htf_info)
        if cfg.USE_EMA_CLOUD_FILTER:
            e9 = cbc.ema_last(candles, 9)
            e20 = cbc.ema_last(candles, 20)
            if e9 is not None and e20 is not None:
                cloud_bull = e9 >= e20
                if (side == "LONG") != cloud_bull:
                    return None, (ltf_info, htf_info)

        return side, (ltf_info, htf_info, source)

    async def process_symbol(self, symbol: str):
        raw = await self.bingx.klines(symbol, cfg.CANDLE_INTERVAL, cfg.KLINE_LIMIT)
        if len(raw) < 30:
            return
        rows = self._confirmed_rows(raw)
        candles = [Candle(**k) for k in rows]
        if len(candles) < 3:
            return

        side, info = self._eval_symbol(candles)
        st = self.state.setdefault(symbol, {"pos": 0, "last_signal_bar": 0})
        last = candles[-1]
        if side is None:
            return
        if last.time <= st.get("last_signal_bar", 0):
            return  # senal de esta vela ya procesada

        # Alternancia: solo entrar si no estamos ya en esa direccion
        if side == "LONG" and st["pos"] > 0:
            return
        if side == "SHORT" and st["pos"] < 0:
            return

        st["pos"] = 1 if side == "LONG" else -1
        st["last_signal_bar"] = last.time

        ltf_info, htf_info, source = info
        ltf_state = "Bullish" if ltf_info["state"] else "Bearish"
        htf_state = "—"
        if htf_info:
            htf_state = "Bullish" if htf_info["state"] else "Bearish"
        rev = " ⚡REVERSAL" if ltf_info["reversal"] else ""

        msg = (
            f"{'🟢' if side == 'LONG' else '🔴'} <b>CBC {side}{rev}</b> — {symbol}\n"
            f"Flip en: {source} | CBC {cfg.CANDLE_INTERVAL}: {ltf_state} | "
            f"CBC {cfg.HTF_TIMEFRAME}: {htf_state}\n"
            f"Precio: {last.close}\n"
            f"Hora vela: {time.strftime('%Y-%m-%d %H:%M', time.gmtime(last.time / 1000))} UTC"
        )
        await telegram.send_text(self.session, msg)

        if cfg.TRADE_ENABLED and self.bingx.api_key:
            await self._execute_trade(symbol, side, last.close)

    async def _execute_trade(self, symbol: str, side: str, price: float):
        """Cierra la posicion contraria (si existe) y abre la nueva a mercado."""
        try:
            size = round(cfg.ORDER_NOTIONAL_USDT / max(price, 1e-12), 4)
            if size <= 0:
                return
            pos_side = "LONG" if side == "LONG" else "SHORT"
            close_side = "BUY" if side == "LONG" else "SELL"
            old_side = "SHORT" if side == "LONG" else "LONG"
            try:
                await self.bingx.place_market_order(symbol, close_side, old_side, size)
                log.info("%s: cerrada posicion %s", symbol, old_side)
            except BingXError as e:
                log.info("%s: nada que cerrar (%s)", symbol, e)
            await self.bingx.place_market_order(symbol, side, pos_side, size)
            log.info("%s: abierta posicion %s size=%s", symbol, pos_side, size)
            await telegram.send_text(
                self.session,
                f"✅ <b>Orden ejecutada</b> {symbol} {pos_side} size={size} "
                f"(apalancamiento x{cfg.LEVERAGE})",
            )
        except BingXError as e:
            log.error("%s: error ejecutando orden: %s", symbol, e)
            await telegram.send_text(self.session, f"⚠️ Error de orden en {symbol}: {e}")