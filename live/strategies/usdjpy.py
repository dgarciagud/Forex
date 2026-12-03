"""USDJPY: ruptura del rango asiático continua y suavizada + corto gotobi. Funciones puras, sin MT5.

Mismas reglas que el backtest de "Otros analisis forex":
* Continua lenta (src/sim_usdjpy_continuo.py + sim_usdjpy_continuo_lento.py, elegida span 24 / buffer 1,0):
  - rango = máx/mín de las velas M5 (bid) que empiezan entre 00:00 y 06:55 de Londres; centro y semirrango;
  - en cada vela que empieza entre 07:00 y 15:55 de Londres, al cierre: x = (cierre − centro)/semi;
    F = clip(k·x, ±20)/10; F_s = EWMA(span 24) de F desde la primera vela de las 07:00;
  - posición en unidades F/10 con banda ±1,0 alrededor de F_s: fuera de la banda se va al borde más cercano;
  - al cierre de la vela de las 15:55 (16:00 de Londres) se cierra todo;
  - lotes = unidades × multiplicador / σ × capital / tamaño del contrato.
* Gotobi corto (src/sim_usdjpy_carver.gotobi_short): días 5, 10, 15, 20, 25 y último del mes en Tokio (si caen en
  sábado o domingo, el viernes anterior). Venta a las 09:55 de Tokio y recompra a las 10:55.
  lotes = multiplicador / σ × capital / tamaño del contrato.
* σ anual = EWMA(span 35) de los rendimientos logarítmicos diarios (cierre D1 = 17:00 de Nueva York) hasta ayer, × 16.
* Hora del servidor de Darwinex = Nueva York + 7 h (sigue el horario de verano de EE. UU.).
"""
from __future__ import annotations

import calendar
import math
from dataclasses import dataclass
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

SERVER_OFFSET = pd.Timedelta(hours=7)


def to_zone(server_time: pd.Timestamp | datetime, zone: str) -> pd.Timestamp:
    """Hora del servidor (ingenua) → hora local de `zone` (con zona)."""
    ny = (pd.Timestamp(server_time) - SERVER_OFFSET).tz_localize("America/New_York", ambiguous=False,
                                                                  nonexistent="shift_forward")
    return ny.tz_convert(zone)


def sigma_annual(d1_closes: pd.Series) -> float:
    """σ anual con cierres D1 completos (el último es el de ayer). Igual que sim_usdjpy_carver.daily_vol."""
    c = d1_closes[d1_closes.index.dayofweek < 5]
    r = np.log(c).diff()
    s = r.ewm(span=35, min_periods=20).std() * 16
    return float(s.iloc[-1]) if len(s) and np.isfinite(s.iloc[-1]) else float("nan")


# ----------------------------------------------------------------------------- continua lenta
def london_minutes(server_times: pd.DatetimeIndex) -> tuple[np.ndarray, pd.DatetimeIndex]:
    """(minuto del día de Londres de la APERTURA de cada vela, fecha de Londres)."""
    ny = (server_times - SERVER_OFFSET).tz_localize("America/New_York", ambiguous=False, nonexistent="shift_forward")
    lt = ny.tz_convert("Europe/London")
    return (lt.hour * 60 + lt.minute).to_numpy(), lt.normalize().tz_localize(None)


@dataclass
class ContinuaState:
    ready: bool          # hay rango válido y alguna vela de negociación cerrada
    x: float
    f_s: float           # predicción suavizada en unidades F/10
    n_bars: int          # velas de negociación cerradas hoy
    hi: float
    lo: float
    close_now: bool      # ya pasó la última vela (16:00 de Londres): hay que estar plano


def continua_state(bars: pd.DataFrame, now_server: pd.Timestamp, p: dict) -> ContinuaState:
    """bars: velas M5 con índice = apertura (hora del servidor), columnas high/low/close; sólo velas CERRADAS."""
    mins, ldate = london_minutes(bars.index)
    today = to_zone(now_server, "Europe/London").normalize().tz_localize(None)
    sel = ldate == today
    m, b = mins[sel], bars[sel]
    rng = b[(m >= 0) & (m < 420)]
    trd = b[(m >= 420) & (m < 960)]
    now_min = (lambda t: t.hour * 60 + t.minute)(to_zone(now_server, "Europe/London"))
    close_now = now_min >= 960
    hi, lo = (float(rng.high.max()), float(rng.low.min())) if len(rng) else (math.nan, math.nan)
    ok = len(rng) >= 84 * 0.8 and hi > lo and len(trd) > 0 and not close_now
    if not ok:
        return ContinuaState(False, math.nan, 0.0, len(trd), hi, lo, close_now)
    x = (trd.close.to_numpy() - (hi + lo) / 2) / ((hi - lo) / 2)
    F = np.clip(p["k"] * x, -20, 20) / 10
    a = 2.0 / (p["span"] + 1.0)
    fs = F[0]
    for v in F[1:]:
        fs += a * (v - fs)
    return ContinuaState(True, float(x[-1]), float(fs), len(trd), hi, lo, False)


def continua_units(cur_units: float, fs: float, buf: float, cap_units: float) -> float:
    """Banda de Carver en unidades F/10 sobre el ideal SIN tope; después se limita la posición al tope.

    (Si el tope se aplicara antes, con tope < banda la banda siempre contendría el 0 y nunca se operaría.)
    """
    lo, hi = fs - buf, fs + buf
    cur_c = float(np.clip(cur_units, -cap_units, cap_units))
    if lo <= cur_units <= hi:
        return cur_c
    new = hi if cur_units > hi else lo
    return float(np.clip(new, -cap_units, cap_units))


# ----------------------------------------------------------------------------- gotobi
def is_gotobi(d: date) -> bool:
    """d = fecha de Tokio (día laborable). Días 5/10/15/20/25/último; fin de semana → viernes anterior."""
    if d.weekday() >= 5:
        return False
    last = calendar.monthrange(d.year, d.month)[1]
    for t in (5, 10, 15, 20, 25, last):
        x = date(d.year, d.month, t)
        while x.weekday() >= 5:
            x -= timedelta(days=1)
        if x == d:
            return True
    return False


def gotobi_window(now_server: pd.Timestamp, p: dict) -> str:
    """'entrar' (09:55 ≤ t < 09:55 + margen), 'dentro' (hasta 10:55), 'salir' (≥ 10:55) o 'fuera'."""
    t = to_zone(now_server, "Asia/Tokyo")
    if not is_gotobi(t.date()):
        return "fuera"
    m = t.hour * 60 + t.minute + t.second / 60
    e0, e1 = p["entry_min"], p["exit_min"]
    if e0 <= m < e0 + p["entry_grace_min"]:
        return "entrar"
    if e0 <= m < e1:
        return "dentro"
    if e1 <= m < e1 + 60:
        return "salir"
    return "fuera"


def lots_per_unit(mult: float, sigma: float, cap_usd: float, contract: float) -> float:
    """Lotes que corresponden a 1 unidad (F/10 = 1) del subsistema."""
    return mult / sigma * cap_usd / contract
