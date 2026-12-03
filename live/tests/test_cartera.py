"""Pruebas de la cartera intradía. Las de paridad usan los datos del backtest y se saltan si no están (VPS).

    python -m pytest live/tests/test_cartera.py -q
"""
from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from live.strategies import ewmac_qqq as EQ
from live.strategies import usdjpy as UJ

REPO = Path(__file__).resolve().parents[2]
OTROS = REPO.parent / "Otros analisis forex"
HAVE_QQQ = (REPO / "data" / "raw" / "equity" / "QQQ_M5.csv.gz").exists()
HAVE_UJ = (OTROS / "data" / "m5" / "USDJPY.csv.gz").exists()
QP = dict(fast1=8, slow1=32, scalar1=69.45, fast2=16, slow2=64, scalar2=46.62, fdm=1.035, forecast_cap=20.0,
          buffer_frac=0.10, max_leverage=3.0, mult_largos=0.7888, mult_cortos=0.6336)
UP = dict(k=8.6276, span=24, buffer=1.0, entry_min=595, exit_min=655, entry_grace_min=2)


# ----------------------------------------------------------------------------- unitarias
def test_gotobi_calendar():
    assert UJ.is_gotobi(date(2026, 12, 10))            # jueves 10
    assert UJ.is_gotobi(date(2026, 12, 4))             # sábado 5 → viernes 4
    assert not UJ.is_gotobi(date(2026, 12, 5))         # el sábado no se opera
    assert UJ.is_gotobi(date(2026, 12, 31))            # último día (jueves)
    assert UJ.is_gotobi(date(2026, 1, 30))             # sábado 31 → viernes 30
    assert not UJ.is_gotobi(date(2026, 12, 11))


def test_gotobi_window_hours():
    # 10-dic-2026 09:55 Tokio = 9-dic 19:55 NY (invierno) = 10-dic 02:55 servidor
    srv = pd.Timestamp("2026-12-10 02:55:30")
    assert UJ.gotobi_window(srv, UP) == "entrar"
    assert UJ.gotobi_window(pd.Timestamp("2026-12-10 03:30"), UP) == "dentro"
    assert UJ.gotobi_window(pd.Timestamp("2026-12-10 03:55"), UP) == "salir"
    assert UJ.gotobi_window(pd.Timestamp("2026-12-11 02:56"), UP) == "fuera"
    # verano: 10-jul-2026 09:55 Tokio = 9-jul 20:55 NY = 10-jul 03:55 servidor
    assert UJ.gotobi_window(pd.Timestamp("2026-07-10 03:55:10"), UP) == "entrar"


def test_early_close():
    assert EQ.is_early_close_day(date(2026, 11, 27))   # viernes tras Acción de Gracias
    assert EQ.is_early_close_day(date(2026, 12, 24))   # jueves 24
    assert not EQ.is_early_close_day(date(2027, 12, 24))  # viernes 24 (cerrado por festivo, no media sesión)
    assert EQ.is_early_close_day(date(2025, 7, 3))


def test_continua_band_and_cap():
    assert UJ.continua_units(0.0, 0.5, 1.0, 9) == 0.0          # dentro de la banda
    assert UJ.continua_units(0.0, 1.6, 1.0, 9) == pytest.approx(0.6)
    assert UJ.continua_units(0.0, 1.6, 1.0, 0.4) == pytest.approx(0.4)   # tope sobre la posición, no sobre la banda
    assert UJ.continua_units(0.4, 1.2, 1.0, 0.4) == pytest.approx(0.4)   # en el tope y dentro de la banda: se queda
    assert UJ.continua_units(0.4, 0.3, 1.0, 0.4) == pytest.approx(0.4)   # 0,4 sigue dentro de [−0,7, 1,3]
    assert UJ.continua_units(0.4, -0.7, 1.0, 0.4) == pytest.approx(0.3)  # sale por arriba: al borde 0,3
    assert UJ.continua_units(0.5, -0.8, 1.0, 9) == pytest.approx(0.2)    # se reduce al borde superior
    assert UJ.continua_units(0.0, -2.5, 1.0, 9) == pytest.approx(-1.5)


def test_qqq_band_rounding():
    tg = EQ.Target(shares=2.6, lo=2.4, hi=2.8, side="largos", mult=0.79)
    assert EQ.next_position(0, tg, 1) == 2                     # al borde inferior (ceil de lo − 1 paso … mín. 1 acción)
    assert EQ.next_position(2, tg, 1) == 2
    assert EQ.next_position(5, tg, 1) == 3
    tg = EQ.Target(shares=-1.2, lo=-1.3, hi=-1.1, side="cortos", mult=0.63)
    assert EQ.next_position(0, tg, 1) == -1                    # banda mínima de 1 acción: [−2,2, −0,2] → −1 (como el EA)
    assert EQ.next_position(-1, tg, 1) == -1
    assert EQ.next_position(-3, tg, 1) == -2


# ----------------------------------------------------------------------------- paridad
@pytest.mark.skipif(not HAVE_UJ, reason="sin datos M5 de USDJPY del backtest")
def test_gotobi_days_match_backtest():
    sys.path.insert(0, str(OTROS / "src"))
    import sim_usdjpy_carver as S
    m = S.load("USDJPY", None)
    days = pd.DatetimeIndex(sorted(set(m.index.tz_convert("Asia/Tokyo").normalize().tz_localize(None))))
    days = days[days.dayofweek < 5]
    ref = S.gotobi(days)
    mine = {d for d in days if UJ.is_gotobi(d.date())}
    # el backtest sólo difiere si falta un día en los datos (lo corre al anterior disponible)
    assert len(ref ^ mine) <= 0.01 * len(ref), sorted(ref ^ mine)[:10]


@pytest.mark.skipif(not HAVE_UJ, reason="sin datos M5 de USDJPY del backtest")
def test_continua_matches_backtest():
    sys.path.insert(0, str(OTROS / "src"))
    import sim_usdjpy_carver as S
    import sim_usdjpy_continuo as C
    sp = pd.read_csv(OTROS / "results" / "coste_vs_vol" / "spread_pb_por_hora.csv", index_col=0)["USDJPY"]
    uj = S.load("USDJPY", sp)
    raw = C.continuous_raw(uj)
    bars = uj.set_index(uj["time"])[["high", "low", "close"]]
    days = sorted(raw)[-60:]
    checked = 0
    for d in days:
        x_ref = raw[d][0]
        F = np.clip(UP["k"] * x_ref, -20, 20) / 10
        fs_ref = pd.Series(F).ewm(span=UP["span"], adjust=False).mean().to_numpy()
        # vela de negociación j cerrada → "ahora" = apertura de la vela j+1
        day_bars = bars[(bars.index >= d - pd.Timedelta(days=1)) & (bars.index <= d + pd.Timedelta(days=2))]
        mins, ldate = UJ.london_minutes(day_bars.index)
        trd = day_bars.index[(ldate == d) & (mins >= 420) & (mins < 960)]
        for j in (0, 5, len(trd) // 2, len(trd) - 2):
            now = trd[j] + pd.Timedelta(minutes=5, seconds=1)
            st = UJ.continua_state(day_bars[day_bars.index <= trd[j]], now, UP)
            assert st.ready
            assert st.f_s == pytest.approx(fs_ref[j], abs=1e-9)
            checked += 1
    assert checked > 100


@pytest.mark.skipif(not HAVE_QQQ, reason="sin datos M5 de QQQ del backtest")
def test_qqq_matches_backtest():
    sys.path.insert(0, str(REPO / "src"))
    import ewmac_continuo_m5 as ec
    import ewmac_ndx as m
    d = ec.load("QQQ").loc["2026-06-01":]
    # forecast del backtest (EMAs sobre toda la serie desde 2010; las del live sólo con 5000 velas)
    full = ec.load("QQQ")
    F1 = (m.raw(full, 8) * 69.45).clip(-20, 20)
    F2 = (m.raw(full, 16) * 46.62).clip(-20, 20)
    Fb = ((F1 + F2) / 2 * 1.035).clip(-20, 20)
    closes = full.close.to_numpy()
    idx = full.index.get_indexer(d.index[::97])
    diffs = []
    for i in idx:
        sig = full.vol.iloc[i]
        fc = EQ.forecast(closes[max(0, i - 4999): i + 1], sig, QP)
        diffs.append(abs(fc.f - Fb.iloc[i]))
    assert np.median(diffs) < 0.05 and max(diffs) < 0.5, (np.median(diffs), max(diffs))


# ----------------------------------------------------------------------------- motor con un bróker simulado
class _FakeBroker:
    """Hedge simulado: la posición nueva tarda `lag` lecturas en verse (como MT5 el 3-dic-2026)."""
    dry_run = False

    def __init__(self, lag: int = 1):
        self.pos, self.visible, self.lag, self.pending, self.sent = {}, {}, lag, 0, []

    def account_changed(self):
        return None

    def tick(self, symbol):
        import time as _t
        from types import SimpleNamespace
        return SimpleNamespace(time=int(_t.time()), bid=160.0, ask=160.005)

    def position_lots(self, symbol, magic):
        if self.pending > 0:
            self.pending -= 1
        else:
            self.visible[magic] = self.pos.get(magic, 0.0)
        return self.visible.get(magic, 0.0), 0, 0

    def market(self, symbol, delta, magic, comment):
        self.pos[magic] = round(self.pos.get(magic, 0.0) + delta, 8)
        self.pending = self.lag
        self.sent.append((magic, delta))
        return True


def _cartera(tmp_path, broker):
    import tomllib
    from live.cartera import Cartera
    cfg = tomllib.loads((REPO / "live" / "config_cartera.toml").read_text(encoding="utf-8"))
    cfg["qqq"]["enabled"] = False
    cfg["usdjpy"]["enabled_gotobi"] = False
    c = Cartera(cfg, tmp_path, broker)
    c.max_tick_age = 10 ** 9
    return c


def test_slow_position_update_does_not_lock(tmp_path):
    from live.cartera import Order
    b = _FakeBroker(lag=3)
    c = _cartera(tmp_path, b)
    targets = iter([-0.01, -0.02, -0.03] + [-0.03] * 10)
    c.order_uj_cont = lambda now, cur: Order(next(targets))
    for _ in range(13):
        c.cycle()
    assert c.locks() == {}
    assert b.pos[280011] == -0.03


def test_locked_subsystem_still_closes(tmp_path):
    from live.cartera import Order
    b = _FakeBroker(lag=0)
    b.pos[280011] = -0.05
    c = _cartera(tmp_path, b)
    c.lock(c.subs["uj_cont"], "prueba")
    c.order_uj_cont = lambda now, cur: Order(-0.06)          # ampliar: bloqueado, no se hace
    c.cycle()
    assert b.pos[280011] == -0.05
    c.order_uj_cont = lambda now, cur: Order(0.0, urgent=True, note="fuera de 07:00–16:00 Londres") if cur else None
    c.cycle()
    assert b.pos[280011] == 0.0


def test_no_double_entry_when_mt5_is_very_slow(tmp_path):
    """Si MT5 tarda más que la espera de execute en mostrar la entrada, no se manda una segunda orden."""
    from live.cartera import Order
    b = _FakeBroker(lag=25)
    c = _cartera(tmp_path, b)
    c.order_uj_cont = lambda now, cur: Order(-0.06) if cur == 0 else None     # como el gotobi en 'entrar'
    for _ in range(8):
        c.cycle()
    assert len(b.sent) == 1 and b.pos[280011] == -0.06
