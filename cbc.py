"""
Logica CBC (Candle Break Color) portada a Python.

Fuente: MapleStax CBC v2.00 (Pine Script v6, por MapleStax/AsiaRoo, enh. WildWex).

Reglas base (identicas en TF del grafico y HTF, ruptura ESTRICTA estilo
AsiaRoo / HOS — v1.73 del script original):
  - Estado ALCISTA (bullish) cuando close > high[1]  (cierra sobre el maximo previo).
  - Estado BAJISTA (bearish) cuando close < low[1]   (cierra bajo el minimo previo).
  - El estado es "pegajoso": persiste hasta la ruptura contraria (no se resetea).
  - bull_flip: el estado pasa de bajista a alcista en la barra.
  - bear_flip: el estado pasa de alcista a bajista en la barra.
  - Reversal: flip en la barra actual Y flip tambien en la barra previa
    (doble flip consecutivo; senal de reversion).

Incluye indicadores auxiliares usados como filtros opcionales:
  - EMA (semilla SMA, como ta.ema de TradingView).
  - VWAP anclado al inicio del dia UTC actual (aproximacion de ta.vwap).
  - Remuestreador a timeframe superior (buckets por epoch, en ms).
"""
from dataclasses import dataclass
from typing import Dict, List, Optional


@dataclass
class Candle:
    time: int
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


def cbc_states(candles: List[Candle]) -> List[bool]:
    """Estado CBC por barra (True=alcista). Empieza en False (bajista), como
    `var bool state = false` del Pine Script original."""
    states: List[bool] = []
    state = False
    for i, c in enumerate(candles):
        if i > 0:
            prev = candles[i - 1]
            if state and c.close < prev.low:
                state = False
            if not state and c.close > prev.high:
                state = True
        states.append(state)
    return states


def last_bar_info(candles: List[Candle]) -> Optional[Dict]:
    """
    Informacion de senal evaluada SOLO sobre la ultima barra (asumida confirmada):
        {"state": bool, "bull_flip": bool, "bear_flip": bool, "reversal": bool}
    Devuelve None si hay menos de 3 barras.
    """
    n = len(candles)
    if n < 3:
        return None
    states = cbc_states(candles)
    state = states[-1]
    prev = states[-2]
    prev2 = states[-3]
    bull_flip = state and not prev
    bear_flip = prev and not state
    any_flip = bull_flip or bear_flip
    prev_flip = prev != prev2
    reversal = any_flip and prev_flip
    return {
        "state": state,
        "bull_flip": bull_flip,
        "bear_flip": bear_flip,
        "reversal": reversal,
    }


def resample(
    candles: List[Candle], htf_ms: int, drop_incomplete: bool = True, now_ms: int = 0
) -> List[Candle]:
    """
    Remuestrea velas al timeframe superior agrupando por bucket epoch.
    OHLC agregado: open=primera, high=max, low=min, close=ultima, volume=suma.
    Si drop_incomplete y now_ms>0, descarta el bucket en curso (no cerrado).
    """
    if htf_ms <= 0:
        return list(candles)
    bars: List[Candle] = []
    cur: Optional[Candle] = None
    for c in candles:
        bucket = c.time // htf_ms * htf_ms
        if cur is None or bucket != cur.time:
            if cur is not None:
                bars.append(cur)
            cur = Candle(bucket, c.open, c.high, c.low, c.close, c.volume)
        else:
            cur.high = max(cur.high, c.high)
            cur.low = min(cur.low, c.low)
            cur.close = c.close
            cur.volume += c.volume
    if cur is not None:
        incomplete = now_ms > 0 and cur.time + htf_ms > now_ms
        if not (drop_incomplete and incomplete):
            bars.append(cur)
    return bars


def ema_last(candles: List[Candle], period: int) -> Optional[float]:
    """EMA con semilla SMA (parity de ta.ema). None si no hay suficientes velas."""
    if period <= 0 or len(candles) < period:
        return None
    k = 2.0 / (period + 1.0)
    e = sum(c.close for c in candles[:period]) / period
    for c in candles[period:]:
        e = c.close * k + e * (1.0 - k)
    return e


def vwap_anchored(candles: List[Candle]) -> Optional[float]:
    """VWAP anclado al inicio del dia UTC actual (aprox. de ta.vwap intradia)."""
    if not candles:
        return None
    day_start = candles[-1].time // 86_400_000 * 86_400_000
    pv = 0.0
    vol = 0.0
    for c in candles:
        if c.time < day_start:
            continue
        tp = (c.high + c.low + c.close) / 3.0
        pv += tp * c.volume
        vol += c.volume
    return pv / vol if vol > 0 else None


def rsi_last(candles: List[Candle], period: int = 14) -> Optional[float]:
    """RSI de Wilder sobre los cierres. None si no hay suficientes velas."""
    if len(candles) < period + 1:
        return None
    gains = 0.0
    losses = 0.0
    for i in range(1, period + 1):
        d = candles[i].close - candles[i - 1].close
        if d >= 0:
            gains += d
        else:
            losses -= d
    avg_gain = gains / period
    avg_loss = losses / period
    for i in range(period + 1, len(candles)):
        d = candles[i].close - candles[i - 1].close
        g = d if d > 0 else 0.0
        l = -d if d < 0 else 0.0
        avg_gain = (avg_gain * (period - 1) + g) / period
        avg_loss = (avg_loss * (period - 1) + l) / period
    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - 100.0 / (1.0 + rs)


def _avg_range(candles: List[Candle], period: int = 20) -> Optional[float]:
    """Rango medio (high-low) de las ultimas N velas. Normalizador del breakout."""
    tail = candles[-period:]
    if not tail:
        return None
    rng = sum(c.high - c.low for c in tail) / len(tail)
    return rng if rng > 0 else None


def signal_score(candles: List[Candle], side: str) -> float:
    """
    Puntua la calidad de una senal de flip CBC (0-100). Componentes:

      1. Fuerza del breakout (40 pts): cuanto se paso el close MAS ALLA del
         nivel roto (maximo previo para LONG / minimo previo para SHORT),
         medido en rangos medios de 20 velas. Tope: 3 rangos.
      2. Volumen (25 pts): volumen de la vela senal vs su media de 20 periodos
         (tope 2x la media).
      3. Tendencia (20 pts): acuerdo con EMA50/EMA200 en la direccion de la senal.
      4. Momentum RSI (15 pts): RSI(14) a favor de la direccion, con penalizacion
         en extremos (sobrecompra/sobreventa pueden anticipar agotamiento).

    Cuanto mas alto, mejor senal.
    """
    if len(candles) < 3:
        return 0.0
    last = candles[-1]
    prev = candles[-2]
    score = 0.0

    # 1) Fuerza del breakout respecto al nivel roto (40 pts)
    ref = prev.high if side == "LONG" else prev.low
    rng = _avg_range(candles, 20)
    if rng:
        dist = abs(last.close - ref) / rng
        score += 40.0 * min(dist / 3.0, 1.0)

    # 2) Volumen senal vs media 20 (25 pts, tope 2x)
    vols = [c.volume for c in candles[-20:] if c.volume > 0]
    if len(vols) >= 5:
        avg_vol = sum(vols[:-1]) / (len(vols) - 1)
        if avg_vol > 0:
            ratio = last.volume / avg_vol
            score += 25.0 * min(ratio / 2.0, 1.0)

    # 3) Tendencia EMA50/EMA200 (20 pts)
    e50 = ema_last(candles, 50)
    e200 = ema_last(candles, 200)
    if e50 is not None and e200 is not None:
        if side == "LONG":
            if last.close > e50 > e200:
                score += 20.0
            elif last.close > e200:
                score += 10.0
        else:
            if last.close < e50 < e200:
                score += 20.0
            elif last.close < e200:
                score += 10.0
    elif e50 is not None:
        if (side == "LONG" and last.close > e50) or (side == "SHORT" and last.close < e50):
            score += 10.0

    # 4) Momentum RSI (15 pts): a favor de la direccion, castigo en extremos
    rsi = rsi_last(candles, 14)
    if rsi is not None:
        if side == "LONG":
            if 55.0 <= rsi <= 75.0:
                score += 15.0
            elif 50.0 <= rsi < 55.0 or 75.0 < rsi <= 80.0:
                score += 7.0
        else:
            if 25.0 <= rsi <= 45.0:
                score += 15.0
            elif 45.0 < rsi <= 50.0 or 20.0 <= rsi < 25.0:
                score += 7.0

    return round(min(score, 100.0), 1)