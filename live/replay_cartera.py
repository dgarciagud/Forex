"""Repetición histórica del CÓDIGO LIVE de la cartera con el capital real: granularidad (1 acción, 0,01 lotes) y topes.

Uso (PC con los datos del backtest):  python -m live.replay_cartera [capital_usd]
Usa las funciones de live/strategies (no las del backtest) sobre las mismas velas M5. Costes: QQQ 1,4 pb ida y vuelta;
USDJPY ½ spread mediano de la hora + 0,25 pb comisión + 0,25 pb deslizamiento por lado (como el backtest).
Capital fijo (sin interés compuesto). Rendimientos diarios en fracción del capital.
"""
from __future__ import annotations

import sys
import tomllib
from pathlib import Path

import numpy as np
import pandas as pd

from live.strategies import ewmac_qqq as EQ
from live.strategies import usdjpy as UJ

REPO = Path(__file__).resolve().parents[1]
OTROS = REPO.parent / "Otros analisis forex"
sys.path.insert(0, str(REPO / "src")); sys.path.insert(0, str(OTROS / "src"))
CFG = tomllib.loads((Path(__file__).parent / "config_cartera.toml").read_text(encoding="utf-8"))


def qqq(cap: float, rounding: bool) -> pd.Series:
    import ewmac_continuo_m5 as ec
    import ewmac_ndx as m
    q = CFG["qqq"]; tau = CFG["account"]["risk_target"]
    d = ec.load("QQQ")
    F = ((m.raw(d, 8) * 69.45).clip(-20, 20) + (m.raw(d, 16) * 46.62).clip(-20, 20)) / 2 * 1.035
    F = F.clip(-20, 20).to_numpy(); vol = d.vol.to_numpy(); c = d.close.to_numpy(); o = d.open.to_numpy()
    first = d.day.ne(d.day.shift(1)).to_numpy(); last = d.day.ne(d.day.shift(-1)).to_numpy()
    hm = (d.index.hour * 100 + d.index.minute).to_numpy()
    early = np.array([EQ.is_early_close_day(x.date()) for x in d.day]); 
    N = np.zeros(len(d)); cur = 0.0
    for i in range(1, len(d)):
        if first[i]: cur = 0.0
        if early[i] and hm[i] >= 1955: cur = 0.0
        elif np.isfinite(vol[i]) and vol[i] > 0 and np.isfinite(F[i - 1]):
            fc = EQ.Forecast(0, 0, F[i - 1], c[i - 1])
            tg = EQ.target(fc, vol[i], cap, 1.0, tau, q)
            cur = EQ.next_position(cur, tg, 1.0) if rounding else (
                tg.hi if cur > tg.hi else (tg.lo if cur < tg.lo else cur))
        N[i] = cur
    gN = np.where(first, 0.0, np.r_[0.0, N[:-1]])
    pnl = gN * (o - np.r_[np.nan, c[:-1]]) + N * (c - o)
    trade = np.abs(N - gN) + np.where(last, np.abs(N), 0.0)
    cost = trade * c * 1.4e-4 / 2
    s = pd.Series(np.nan_to_num(pnl) - cost, index=d.index).groupby(d.day).sum() / cap
    return s


def usdjpy(cap: float, rounding: bool, capped: bool = True) -> tuple[pd.Series, pd.Series]:
    import sim_usdjpy_carver as S
    import sim_usdjpy_continuo as C
    u = CFG["usdjpy"]
    sp = pd.read_csv(OTROS / "results" / "coste_vs_vol" / "spread_pb_por_hora.csv", index_col=0)["USDJPY"]
    uj = S.load("USDJPY", sp)
    sig = S.daily_vol(uj)
    raw = C.continuous_raw(uj)
    step = 0.01 if rounding else 1e-9
    lev = u["max_leverage_continua"] if capped else 1e9
    lev_g = u["max_leverage_gotobi"] if capped else 1e9
    cont = {}
    for d, (x, r, cost) in raw.items():
        if d < pd.Timestamp("2016-01-01") or d not in sig.index or not np.isfinite(sig[d]): continue
        s = sig[d]
        F = np.clip(u["k"] * x, -20, 20) / 10
        fs = pd.Series(F).ewm(span=u["span"], adjust=False).mean().to_numpy()
        lpu = UJ.lots_per_unit(u["mult_continua"], s, cap, 1e5)
        capu = lev * cap / 1e5 / lpu
        lots, pnl = 0.0, 0.0
        for j in range(len(fs)):
            tgt = 0.0 if j == len(fs) - 1 else round(round(UJ.continua_units(lots / lpu, fs[j], u["buffer"], capu) * lpu / step) * step, 9)
            pnl -= abs(tgt - lots) * 1e5 * cost[j]
            lots = tgt
            pnl += lots * 1e5 * r[j]
        cont[d] = pnl / cap
    gb = S.gotobi_short(uj).pb * 1e-4 - 2 * C.SLIP_MKT * 1e-4
    got = {}
    for d, v in gb.items():
        if d < pd.Timestamp("2016-01-01"): continue
        s = sig.asof(d) if d not in sig.index else sig[d]
        if not np.isfinite(s): continue
        lots = min(UJ.lots_per_unit(u["mult_gotobi"], s, cap, 1e5), lev_g * cap / 1e5)
        lots = round(round(lots / step) * step, 9)
        got[d] = lots * 1e5 * v / cap
    return pd.Series(cont), pd.Series(got)


def stats(x: pd.Series) -> str:
    x = x.dropna(); eq = x.cumsum()
    return (f"SR {x.mean() / x.std() * 16:5.2f}  rent {100 * x.mean() * 256:5.1f}%  vol {100 * x.std() * 16:5.1f}%  "
            f"caída {100 * (eq - eq.cummax()).min():6.1f}%  peor día {100 * x.min():5.1f}%")


def main() -> None:
    cap = float(sys.argv[1]) if len(sys.argv) > 1 else CFG["account"]["capital_eur"] * 1.16
    print(f"capital {cap:.0f} USD")
    res = {}
    for nm, rnd, capd in (("ideal (sin redondeo ni tope)", False, False), ("código live (redondeo + topes)", True, True)):
        qd = qqq(cap, rnd)
        c, g = usdjpy(cap, rnd, capd)
        D = pd.DataFrame({"QQQ": qd, "UJ continua": c, "UJ gotobi": g}).loc["2016-01-01":].fillna(0)
        D = D[D.index.dayofweek < 5]
        D["CARTERA"] = D.sum(1)
        res[nm] = D
        print(f"\n=== {nm}")
        for col in D:
            for a, b in (("2016", "2020"), ("2021", None)):
                print(f"{col:12s} {a}-{b or 'hoy'}: {stats(D[col].loc[a:b])}")
    live = res["código live (redondeo + topes)"]
    live.to_csv(Path(__file__).parent / "logs" / "replay_cartera_diario.csv")
    print("\ncorrelación (código live):\n", live.corr().round(2).to_string())
    yr = live.groupby(live.index.year).sum() * 100
    print("\npor año, % del capital:\n", yr.round(1).to_string())


if __name__ == "__main__":
    main()
