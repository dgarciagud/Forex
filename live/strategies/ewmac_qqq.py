"""EWMAC M5 de QQQ (la del EA EWMAC_Carver_M5 v1.22) como dos subsistemas: largos y cortos.

Funciones puras, sin MT5. Mismas fórmulas que el EA y que src/ewmac_largos_cortos_carver.py:
* Velas de contado 16:30–22:55 (hora del servidor; apertura de la vela). EMAs sólo con esas velas.
* F = media de (8,32)·69,45 y (16,64)·46,62, × FDM 1,035, tope ±20; regla: (EMA_f − EMA_s)/(σ diaria × precio).
* σ diaria de Carver con cierres D1 hasta ayer (span 32 mezclada 70/30 con su media de 10 años).
* Objetivo (fracción del capital) = clip(F/10 · τ/(σ·16), ±3) × multiplicador del lado (largos o cortos).
* Banda: ±10 % de la posición media del lado (mínimo 1 paso); fuera de la banda se va al borde más cercano.
* Plano al cierre: a las 22:58 del servidor (19:55 los días de cierre anticipado de la bolsa de EE. UU.).
La posición de la vela t se decide con las velas cerradas hasta t−1 (se ejecuta al abrir t).
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import date, datetime

import numpy as np
import pandas as pd


def carver_vol_last(closes: pd.Series) -> float:
    """σ diaria (fracción) conocida tras el último cierre de la serie. Igual que src/carver_s27.carver_vol."""
    r = closes.pct_change()
    v = r.ewm(span=32, min_periods=20).std()
    long = v.rolling(2500, min_periods=10).mean()
    s = 0.7 * v + 0.3 * long
    return float(s.iloc[-1]) if len(s) and np.isfinite(s.iloc[-1]) else float("nan")


def is_cash_bar(t: datetime, start_hm: int = 1630, last_hm: int = 2255) -> bool:
    hm = t.hour * 100 + t.minute
    return start_hm <= hm <= last_hm


def is_early_close_day(d: date, extra: tuple[str, ...] = ()) -> bool:
    """Viernes tras Acción de Gracias; 3 de julio y 24 de diciembre de lunes a jueves (igual que el EA)."""
    wd = d.weekday()            # lunes = 0
    if d.month == 11 and wd == 4 and 23 <= d.day <= 29:
        return True
    if wd <= 3 and ((d.month == 7 and d.day == 3) or (d.month == 12 and d.day == 24)):
        return True
    return d.isoformat() in extra


def emas(cash_closes: np.ndarray, spans: tuple[int, ...]) -> np.ndarray:
    """EMAs (adjust=False, arrancan en el primer cierre) al cierre de la última vela. Devuelve un valor por span."""
    out = []
    for s in spans:
        a = 2.0 / (s + 1.0)
        e = cash_closes[0]
        for c in cash_closes[1:]:
            e += a * (c - e)
        out.append(e)
    return np.array(out)


@dataclass
class Forecast:
    f1: float
    f2: float
    f: float
    price: float


def forecast(cash_closes: np.ndarray, sigma: float, p: dict) -> Forecast:
    e = emas(cash_closes, (p["fast1"], p["slow1"], p["fast2"], p["slow2"]))
    px = float(cash_closes[-1])
    cap = p["forecast_cap"]
    f1 = float(np.clip(p["scalar1"] * (e[0] - e[1]) / (sigma * px), -cap, cap))
    f2 = float(np.clip(p["scalar2"] * (e[2] - e[3]) / (sigma * px), -cap, cap))
    f = float(np.clip((f1 + f2) / 2 * p["fdm"], -cap, cap))
    return Forecast(f1, f2, f, px)


@dataclass
class Target:
    shares: float        # objetivo sin redondear (con signo)
    lo: float            # borde inferior de la banda
    hi: float            # borde superior
    side: str            # "largos" | "cortos" | "plano"
    mult: float


def target(fc: Forecast, sigma: float, cap_usd: float, contract: float, tau: float, p: dict) -> Target:
    w_avg = tau / (sigma * 16.0)                         # fracción del capital con F = 10
    lev = float(np.clip(fc.f / 10.0 * w_avg, -p["max_leverage"], p["max_leverage"]))
    side = "largos" if lev > 0 else ("cortos" if lev < 0 else "plano")
    mult = p["mult_largos"] if lev > 0 else (p["mult_cortos"] if lev < 0 else max(p["mult_largos"], p["mult_cortos"]))
    unit = fc.price * contract
    T = lev * mult * cap_usd / unit
    b = p["buffer_frac"] * w_avg * mult * cap_usd / unit
    return Target(T, T - b, T + b, side, mult)


def next_position(cur: float, tg: Target, step: float) -> float:
    """Posición tras aplicar la banda (en las unidades del bróker: acciones/lotes)."""
    lo = min(tg.lo, tg.shares - step)
    hi = max(tg.hi, tg.shares + step)
    if cur < lo:
        return math.ceil(lo / step - 1e-9) * step
    if cur > hi:
        return math.floor(hi / step + 1e-9) * step
    return cur
