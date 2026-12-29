# CBC Bot — Señales CBC (MapleStax) a Telegram + Trading en BingX vía Railway

Bot en Python que replica la lógica central **CBC (Candle Break Color)** del
script *MapleStax ⚡ CBC v2.00* de TradingView:

- Escanea **TODOS los pares perpetual (swap) USDT de BingX** (o filtro/top-N por volumen).
- Máquina de estados CBC con **ruptura estricta** (estilo AsiaRoo/HOS, v1.73 del script):
  - 🟢 Alcista cuando `close > high[1]` (cierra sobre el máximo previo)
  - 🔴 Bajista cuando `close < low[1]` (cierra bajo el mínimo previo)
  - El estado persiste hasta la ruptura contraria
- Señal en cada **flip** (bull_flip / bear_flip) + marcador **⚡REVERSAL** (doble flip).
- **CBC HTF**: remuestreo al timeframe superior (default 10m, como el script) con la
  misma máquina de estados, evaluando solo velas HTF cerradas.
- Filtros opcionales del script original: acuerdo HTF, VWAP, EMA200, nube EMA 9/20.
- Envía señales a **Telegram** y opcionalmente **ejecuta órdenes reales** en BingX.
- Diseñado para correr 24/7 en **Railway** (health-check en `/`).

> ⚠️ **ADVERTENCIA — DINERO REAL**: el trading con apalancamiento puede hacer que
> **pierdas todo tu capital**. Empieza en modo señales (`TRADE_ENABLED=false`),
> prueba con montos mínimos y activa el trading real solo cuando conozcas el bot.

---

## Estructura

```
(root del repositorio — subir TODO suelto a la raiz de GitHub)
├── Dockerfile          # imagen para Railway
├── requirements.txt    # aiohttp
├── .env.example        # plantilla de configuracion (copiala a .env)
├── .gitignore
├── main.py             # servidor HTTP (health) + scanner 24/7
├── scanner.py          # escaneo multi-symbolo, estado, filtros, ordenes
├── cbc.py              # CBC portado a Python + remuestreador HTF + EMA/VWAP
├── bingx.py            # API BingX: pares swap USDT + ordenes firmadas HMAC
├── telegram.py         # envio de mensajes
└── config.py           # variables de entorno
```

**Importante para Railway**: el `Dockerfile` y `requirements.txt` deben estar en
la RAIZ del repositorio (no dentro de una subcarpeta). Al subir a GitHub, sube
el CONTENIDO de esta carpeta, no la carpeta en si.

## La estrategia (qué dispara la señal)

| Evento | Condición | Acción del bot |
|---|---|---|
| Bull flip | `close > high[1]` estando en estado bajista | Señal 🟢 LONG |
| Bear flip | `close < low[1]` estando en estado alcista | Señal 🔴 SHORT |
| ⚡ Reversal | flip ahora + flip en la barra previa | Señal con aviso de reversion |

- **Alternancia**: como en el script, el estado ya es LONG o SHORT; el bot solo
  avisa cuando el flip es *nuevo* (no repite la misma dirección).
- **Vela confirmada**: se descarta la vela en curso de BingX, igual que
  `barstate.isconfirmed` en TradingView.

## 1) Configurar BingX

1. BingX → **Usuario → API Management → Create API Key** (permiso de Futuros, **sin retiros**).
2. Activa Perpetual Swaps USDT-M y deposita USDT si vas a operar con dinero real.

## 2) Configurar Telegram

1. @BotFather → `/newbot` → copia el **token**.
2. Envía un mensaje a tu bot y obtén el `chat_id` en
   `https://api.telegram.org/bot<TU_TOKEN>/getUpdates`.

## 3) Probar en local

```bash
cd cbc-bot
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
copy .env.example .env   # y edítalo
python src/main.py
```

Prueba rápida con un solo par: `SYMBOL_FILTER=BTC-USDT` + `SCAN_INTERVAL_SEC=30`.

## 4) Desplegar en Railway

1. Sube la carpeta a GitHub → Railway → **New Project → Deploy from GitHub repo**
   (detecta el `Dockerfile` solo).
2. Variables de entorno (Producción):

   | Variable | Ejemplo | Notas |
   |---|---|---|
   | `BINGX_API_KEY` / `BINGX_API_SECRET` | … | para operar |
   | `TELEGRAM_BOT_TOKEN` / `TELEGRAM_CHAT_ID` | … | señales |
   | `TRADE_ENABLED` | `false` → `true` | ¡empieza en false! |
   | `CANDLE_INTERVAL` | `1m` | TF del "grafico" (LTF) |
   | `HTF_TIMEFRAME` | `10m` | como el default del script |
   | `SIGNAL_SOURCE` | `ltf` / `htf` / `both` | dónde dispara el flip |
   | `REQUIRE_HTF_AGREEMENT` | `false` | solo flips con acuerdo HTF |
   | `USE_VWAP_FILTER` / `USE_EMA200_FILTER` / `USE_EMA_CLOUD_FILTER` | `false` | filtros del script |
   | `MAX_SYMBOLS` | `0` (todos) o `50` | top-N por volumen 24h |
   | `SCAN_INTERVAL_SEC` | `60` | |
   | `ORDER_NOTIONAL_USDT` / `LEVERAGE` | `50` / `3` | tamaño de orden |
   | `STATE_FILE` | `/data/state.json` | con Volume de Railway en `/data` |

3. Deploy. El health-check `/` mantiene el servicio vivo.

## Tests

```bash
$env:PYTHONPATH='src'   # (PowerShell) / PYTHONPATH=src (Linux/Mac)
python tests/test_cbc.py
```

Cubre: estados y flips, reversión, rango lateral sin señal, remuestreado HTF
(buckets + vela incompleta descartada), CBC HTF, EMA/VWAP y ranking de score.

## 🏆 Selección de las mejores señales (TOP_SIGNALS)

En cada ciclo el bot **no envía todas las señales**: primero recolecta TODAS
las candidatas del scan, las puntúa con un score 0–100 y **solo envía las N
mejores** (default `TOP_SIGNALS=3`; pon `0` para enviar todas).

El score pondera 4 cualidades (función `signal_score()` en `cbc.py`):

| Componente | Puntos | Qué mide |
|---|---|---|
| Fuerza del breakout | 40 | Cuánto se pasó el close MÁS ALLÁ del nivel roto (máximo previo para LONG / mínimo previo para SHORT), en rangos medios de 20 velas (tope 3 rangos) |
| Volumen | 25 | Volumen de la vela señal vs su media de 20 periodos (tope 2×) |
| Tendencia | 20 | Acuerdo con EMA50/EMA200 en la dirección de la señal |
| Momentum RSI | 15 | RSI(14) a favor de la dirección, con castigo en sobrecompra/sobreventa extremo |

- Las señales que **no** entraron al top NO se marcan como procesadas: se
  re-evalúan en el siguiente ciclo por si mejoran su puntuación.
- El mensaje de Telegram incluye medalla (🥇🥈🥉), posición TOP, el score,
  el estado CBC LTF/HTF y el marcador ⚡REVERSAL.
- Si `TRADE_ENABLED=true`, solo se ejecutan órdenes de las TOP N enviadas.

## Diferencias con el script de TradingView (limitaciones conocidas)

- El script original dibuja niveles (YDH/YDL/PMH/PML, Opening Range, Bill
  Breaker, pivotes, tabla de estado): son **visuales**; el bot solo porta la
  **lógica de señal** CBC + filtros.
- `ta.vwap` de TradingView se ancla a la sesión del activo; aquí VWAP se ancla
  al día UTC (aproximación suficiente como filtro).
- El tamaño de orden se redondea a 4 decimales; según el par BingX puede exigir
  otra precisión (`volUnit`) — ajústalo en `scanner.py` si una orden es rechazada.
- Asume modo **hedge** de BingX (positionSide LONG/SHORT). En one-way ajusta
  `place_market_order` en `bingx.py`.
- Las velas HTF se reconstruyen remuestreando el TF base (1m→10m); el flip HTF
  se detecta cuando la vela HTF cierra, como en el script con `lookahead`.

## Seguridad

- **Nunca subas el `.env` a GitHub** (ya está en `.gitignore`).
- API keys solo con permiso de trading, sin retiros, idealmente con IP whitelist.
- Empieza con montos mínimos y revisa el historial de órdenes en BingX.