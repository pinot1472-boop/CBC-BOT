"""
Scanner CBC (MapleStax CBC v2.00 portado) + ranking de las mejores senales:
  1. Descarga TODOS los pares swap USDT de BingX (o filtro/top-N por volumen).
  2. Para cada par baja velas del TF base (CANDLE_INTERVAL) y las remuestrea
     al HTF (HTF_TIMEFRAME), descartando la vela en curso.
  3. Calcula la maquina de estados CBC (close > high[1] / close < low[1],
     rupturas estrictas) en TF base y en HTF, solo sobre velas CONFIRMADAS.
  4. Senal = flip CBC en la fuente configurada (ltf/htf/both), con filtros
     opcionales: acuerdo HTF, VWAP, EMA200, nube EMA9/20.
  5. RANKEA TODAS las candidatas del ciclo con signal_score() (0-100: fuerza
     del breakout, volumen, tendencia EMA50/200, RSI) y SOLO ENVIA las top
     TOP_SIGNALS (default 3; 0 = enviar todas). Las que no entran al top NO se
     marcan como procesadas: se re-evaluan en el siguiente ciclo.
  6. Envia mensaje a Telegram y, si TRADE_ENABLED=true, orden a mercado en BingX.
  7. Persiste el estado (posicion y ultima senal por simbolo) en JSON.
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
            "Scanner CBC iniciado | base=%s htf=%s source=%s | TRADE_ENABLED=%s | TOP_SIGNALS=%s",
            cfg.CANDLE_INTERVAL, cfg.HTF_TIMEFRAME, cfg.SIGNAL_SOURCE,
            cfg.TRADE_ENABLED, cfg.TOP_SIGNALS or "todas",
        )
        while True:
            try:
                await self.scan_cycle()
            except Exception as e:  # noqa: BLE001
                log.exception("Error en ciclo de escaneo: %s", e)
            await asyncio.sleep(cfg.SCAN_INTERVAL_SEC)

    async def scan_cycle(self):
        self._cycle_count += 1

        # 1) Recolectar y rankear TODAS las senales candidatas del ciclo
        candidates = await self.collect_candidates()
        log.info("Ciclo #%d | %d senales candidatas", self._cycle_count, len(candidates))
        if not candidates:
            self._save_state()
            return

        # 2) Seleccionar solo las TOP_SIGNALS mejores (0 = todas)
        top = candidates if cfg.TOP_SIGNALS <= 0 else candidates[: cfg.TOP_SIGNALS]
        skipped = len(candidates) - len(top)
        if skipped > 0:
            log.info(
                "Top %d seleccionadas; %d descartadas (peor score enviado: %.1f)",
                len(top), skipped, top[-1]["score"],
            )

        # 3) Enviar solo las mejores
        for rank, cand in enumerate(top, start=1):
            await self._dispatch(cand, rank)

        self._save_state()

    async def collect_candidates(self) -> list:
        """Evalua todos los simbolos y devuelve candidatas rankeadas por score."""
        symbols = await self.bingx.swap_usdt_symbols(top_n=cfg.MAX_SYMBOLS)
        if cfg.SYMBOL_FILTER:
            symbols = [s for s in symbols if s in cfg.SYMBOL_FILTER]

        candidates = []
        for symbol in symbols:
            try:
                cand = await self._evaluate_symbol(symbol)
                if cand is not None:
                    candidates.append(cand)
            except BingXError as e:
                log.debug("%s: error API %s", symbol, e)
            except Exception as e:  # noqa: BLE001
                log.warning("%s: error %s", symbol, e)
            await asyncio.sleep(0.12)  # no saturar el rate limit publico

        candidates.sort(key=lambda c: c["score"], reverse=True)
        return candidates

    def _interval_ms(self) -> int:
        unit = cfg.CANDLE_INTERVAL[-1].lower()
        try:
            n = int(cfg.CANDLE_INTERVAL[:-1])
        except ValueError:
            return 60_000
        mult = {"m": 60, "h": 3600, "d": 86400, "w": 604800}.get(unit, 60)
        return n * mult * 1000

    async def _evaluate_symbol(self, symbol: str):
        """Devuelve una candidata {symbol, side, score, ...} o None.
        NO modifica estado ni envia nada (solo lectura)."""
        raw = await self.bingx.klines(symbol, cfg.CANDLE_INTERVAL, cfg.KLINE_LIMIT)
        if len(raw) < 30:
            return None
        # descartar la ultima vela si aun no cerro (BingX envia la vela en curso)
        now_ms = int(time.time() * 1000)
        rows = raw[:-1] if raw[-1]["time"] + self._interval_ms() > now_ms else raw
        candles = [Candle(**k) for k in rows]
        if len(candles) < 3:
            return None

        side, extra = self._detect_signal(candles)
        if side is None:
            return None

        st = self.state.get(symbol) or {"pos": 0, "last_signal_bar": 0}
        last = candles[-1]
        if last.time <= st.get("last_signal_bar", 0):
            return None  # senal de esta vela ya procesada/enviada

        score = cbc.signal_score(candles, side)
        cand = {
            "symbol": symbol,
            "side": side,
            "score": score,
            "price": last.close,
            "bar_time": last.time,
        }
        cand.update(extra)
        return cand

    def _detect_signal(self, candles: list):
        """Detecta el flip CBC (LTF/HTF segun config) y aplica los filtros.
        Devuelve (side, info) — side None si no hay senal."""
        ltf_info = cbc.last_bar_info(candles)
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

        info = {
            "source": source,
            "ltf_state": ltf_info["state"] if ltf_info else None,
            "htf_state": htf_info["state"] if htf_info else None,
            "reversal": bool(ltf_info and ltf_info["reversal"]),
        }
        if side is None:
            return None, info

        # Filtro de acuerdo HTF (como las velas de agreement del script)
        if cfg.REQUIRE_HTF_AGREEMENT and htf_info:
            if (side == "LONG") != htf_info["state"]:
                return None, info

        # Filtros opcionales: VWAP / EMA200 / nube EMA9-20
        last = candles[-1]
        if cfg.USE_VWAP_FILTER:
            v = cbc.vwap_anchored(candles)
            if v is not None and ((side == "LONG") != (last.close > v)):
                return None, info
        if cfg.USE_EMA200_FILTER:
            e200 = cbc.ema_last(candles, 200)
            if e200 is not None and ((side == "LONG") != (last.close > e200)):
                return None, info
        if cfg.USE_EMA_CLOUD_FILTER:
            e9 = cbc.ema_last(candles, 9)
            e20 = cbc.ema_last(candles, 20)
            if e9 is not None and e20 is not None:
                if (side == "LONG") != (e9 >= e20):
                    return None, info

        return side, info

    async def _dispatch(self, cand: dict, rank: int):
        """Marca la senal como procesada, envia Telegram y ejecuta orden si aplica."""
        symbol = cand["symbol"]
        side = cand["side"]

        st = self.state.setdefault(symbol, {"pos": 0, "last_signal_bar": 0})
        if cand["bar_time"] <= st.get("last_signal_bar", 0):
            return  # ya procesada (doble dispatch improbable, pero seguro)
        st["pos"] = 1 if side == "LONG" else -1
        st["last_signal_bar"] = cand["bar_time"]

        medal = {1: "🥇", 2: "🥈", 3: "🥉"}.get(rank, "🏅")
        ltf_state = "—" if cand.get("ltf_state") is None else ("Bullish" if cand["ltf_state"] else "Bearish")
        htf_state = "—" if cand.get("htf_state") is None else ("Bullish" if cand["htf_state"] else "Bearish")
        rev = " ⚡REVERSAL" if cand.get("reversal") else ""
        msg = (
            f"{medal} <b>TOP {rank} — CBC {side}{rev}</b> — {symbol}\n"
            f"Score: <b>{cand['score']:.1f}</b>/100\n"
            f"Flip en: {cand.get('source', '?')} | CBC {cfg.CANDLE_INTERVAL}: {ltf_state} | "
            f"CBC {cfg.HTF_TIMEFRAME}: {htf_state}\n"
            f"Precio: {cand['price']}\n"
            f"Hora vela: {time.strftime('%Y-%m-%d %H:%M', time.gmtime(cand['bar_time'] / 1000))} UTC"
        )
        await telegram.send_text(self.session, msg)
        log.info("ENVIADA top %d | %s %s | score %.1f", rank, symbol, side, cand["score"])

        if cfg.TRADE_ENABLED and self.bingx.api_key:
            await self._execute_trade(symbol, side, cand["price"])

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