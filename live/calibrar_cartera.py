"""Calibración de la cartera intradía (QQQ EWMAC largos/cortos + USDJPY continua lenta + gotobi corto).

Uso (en el PC con los datos del backtest, desde la raíz del repo Forex):
    python -m live.calibrar_cartera
Imprime las constantes que van en live/config_cartera.toml. No toca MT5.

Método (Carver, handcrafting): dos grupos de igual peso (QQQ, USDJPY) y dos subsistemas iguales en cada uno → 25 % de
riesgo cada uno. Correlaciones negativas → 0. IDM = 1/sqrt(w'Cw), tope 2,5. Multiplicador de cada subsistema =
peso × IDM × τ / vol anual de su unidad. Periodo de estimación: 2016–hoy (rendimientos diarios netos de costes).
"""
from __future__ import annotations

import math
import sys
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
OTROS = REPO.parent / "Otros analisis forex"
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(OTROS / "src"))

TAU, CAP_UJ = 0.20, 3.0
W = {"qqq_largos": .25, "qqq_cortos": .25, "uj_continua": .25, "uj_gotobi": .25}


def main() -> None:
    import cartera_usdjpy_cruce as CU
    import sim_usdjpy_carver as S
    import sim_usdjpy_continuo as C
    import ewmac_largos_cortos_carver as LC
    from ewmac_hueco_cortos import prep

    U, sig = CU.usdjpy_units()
    d = prep("QQQ")
    L, _ = LC.run(d, 1, 0)
    Sh, _ = LC.run(d, 0, 1)
    R = pd.DataFrame({"qqq_largos": L, "qqq_cortos": Sh, "uj_continua": U.cont, "uj_gotobi": U.gotobi}).loc["2016-01-01":].fillna(0)
    vol = R.std() * 16
    w = pd.Series(W)
    Cm = R.corr().clip(lower=0)
    idm = min(2.5, 1 / math.sqrt(w @ Cm @ w))
    mult = w * idm * TAU / vol
    print(f"días {len(R)}  IDM {idm:.3f}")
    print("vol anual por unidad:", vol.round(4).to_dict())
    print("correlación:\n", R.corr().round(2).to_string())
    print("multiplicadores:", mult.round(4).to_dict())

    # escalar k de la continua (media|F| = 10 con todas las velas de días anteriores, ventana creciente desde 2015)
    sp = pd.read_csv(OTROS / "results" / "coste_vs_vol" / "spread_pb_por_hora.csv", index_col=0)["USDJPY"]
    uj = S.load("USDJPY", sp)
    raw = C.continuous_raw(uj)
    days = sorted(x for x in raw if x >= pd.Timestamp("2015-01-01"))
    absx = sum(np.abs(raw[x][0]).sum() for x in days)
    cnt = sum(len(raw[x][0]) for x in days)
    print(f"k continua = {10 / (absx / cnt):.4f}  (velas {cnt}, hasta {days[-1].date()})")

    # rendimiento esperado con el tope de apalancamiento de USDJPY (3x) aplicado día a día
    s = sig.reindex(R.index).ffill()
    capf = {k: np.minimum(1.0, CAP_UJ * s / mult[k]) for k in ("uj_continua", "uj_gotobi")}   # unidad F=10 = 1/σ
    # continua: nominal = mult·F/10/σ; el tope actúa sobre F/10 ≈ 1–2 → aproximación con F/10 = 1
    comb_sin = (R * mult).sum(1)
    Rc = R * mult
    for k in capf:
        Rc[k] = Rc[k] * capf[k]
    comb = Rc.sum(1)
    for nm, x in (("sin tope", comb_sin), ("tope 3x USDJPY", comb)):
        for a, b in (("2016", "2020"), ("2021", None)):
            z = x.loc[a:b]
            eq = z.cumsum()
            print(f"{nm:15s} {a}-{b or 'hoy'}: SR {z.mean() / z.std() * 16:.2f}  vol {100 * z.std() * 16:.1f}%  "
                  f"rent {100 * z.mean() * 256:.1f}%  caída máx {100 * (eq - eq.cummax()).min():.1f}%")
    print("contribución a la vol (tope 3x):", (Rc.std() * 16).round(4).to_dict())
    print("fracción media del tope:", {k: round(float(v.mean()), 3) for k, v in capf.items()})


if __name__ == "__main__":
    main()
