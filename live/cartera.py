"""Motor de la cartera intradía: QQQ EWMAC (largos + cortos) y USDJPY (continua lenta + gotobi corto).

Uso (desde la raíz del repo):
    python -m live.cartera --config live/config_cartera.toml            # bucle continuo
    python -m live.cartera --config live/config_cartera.toml --status   # estado y objetivos, sin operar

Cada subsistema tiene su número mágico y calcula una posición objetivo; el motor la ejecuta a mercado.
Controles: archivo STOP (contenido "flat" = cerrar todo), bloqueos en state/locks_cartera.json, conciliación
(posición real distinta de la última conocida → bloqueo), máximo de operaciones al día, tope duro de lotes,
spread máximo para abrir o ampliar (cerrar o reducir siempre se permite), ticks viejos, cambio de cuenta → salida.
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import logging.handlers
import math
import os
import sys
import time
import tomllib
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

from live.strategies import ewmac_qqq as EQ
from live.strategies import usdjpy as UJ

log = logging.getLogger("live.cartera")


# ----------------------------------------------------------------------------- utilidades
class Notifier:
    """Telegram opcional: variables de entorno TELEGRAM_TOKEN y TELEGRAM_CHAT_ID."""

    def __init__(self):
        self.token, self.chat = os.environ.get("TELEGRAM_TOKEN"), os.environ.get("TELEGRAM_CHAT_ID")
        self._last: dict[str, float] = {}

    def send(self, text: str, key: str | None = None, every_s: float = 3600) -> None:
        if key:
            if time.time() - self._last.get(key, 0) < every_s:
                return
            self._last[key] = time.time()
        log.warning("AVISO: %s", text)
        if self.token and self.chat:
            try:
                data = urllib.parse.urlencode({"chat_id": self.chat, "text": f"[cartera] {text}"}).encode()
                urllib.request.urlopen(f"https://api.telegram.org/bot{self.token}/sendMessage", data, timeout=10)
            except Exception as exc:  # noqa: BLE001
                log.warning("Telegram falló: %s", exc)


def server_now(broker, symbol: str) -> pd.Timestamp | None:
    t = broker.tick(symbol)
    return pd.Timestamp(t.time, unit="s") if t else None


def rates(broker, symbol: str, tf: str, count: int) -> pd.DataFrame:
    mt5 = broker.mt5
    r = mt5.copy_rates_from_pos(symbol, getattr(mt5, f"TIMEFRAME_{tf}"), 0, count)
    if r is None or len(r) == 0:
        raise RuntimeError(f"sin velas {tf} de {symbol}: {mt5.last_error()}")
    df = pd.DataFrame(r)
    df.index = pd.to_datetime(df["time"], unit="s")
    return df


@dataclass
class Order:
    lots: float                 # posición objetivo (con signo, ya redondeada)
    urgent: bool = False        # cerrar o reducir: ignora el spread máximo
    note: str = ""


@dataclass
class Sub:
    """Estado de un subsistema."""
    name: str
    symbol: str
    magic: int
    max_lots: float
    max_trades: int
    last_known: float | None = None
    mismatch: int = 0
    trades_day: str = ""
    trades: int = 0
    info: dict = field(default_factory=dict)


# ----------------------------------------------------------------------------- motor
class Cartera:
    def __init__(self, cfg: dict, base: Path, broker, readonly: bool = False):
        self.cfg, self.base, self.b, self.readonly = cfg, base, broker, readonly
        g = cfg["general"]
        self.state_dir = base / g.get("state_dir", "state")
        self.log_dir = base / g.get("log_dir", "logs")
        self.stop_file = base / g.get("stop_file", "STOP")
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.locks_path = self.state_dir / "locks_cartera.json"
        self.n = Notifier()
        a, s = cfg["account"], cfg["safety"]
        self.capital_eur, self.tau = float(a["capital_eur"]), float(a["risk_target"])
        self.max_tick_age = int(s["max_tick_age_seconds"])
        q, u = cfg["qqq"], cfg["usdjpy"]
        self.q, self.u = q, u
        self.subs = {
            "qqq": Sub("qqq_ewmac", q["symbol"], int(q["magic"]), float(q["max_lots"]), int(q["max_trades_per_day"])),
            "uj_cont": Sub("usdjpy_continua", u["symbol"], int(u["magic_continua"]), float(u["max_lots"]),
                           int(u["max_trades_per_day_continua"])),
            "uj_gotobi": Sub("usdjpy_gotobi", u["symbol"], int(u["magic_gotobi"]), float(u["max_lots"]),
                             int(u["max_trades_per_day_gotobi"])),
        }
        self._sigma: dict[str, tuple[str, float]] = {}
        self._qqq_bar: pd.Timestamp | None = None
        self._qqq_order: Order | None = None
        self._gotobi_day: str = ""
        self._gotobi_skip: str = ""

    # --------------------------------------------------------------- registro y bloqueos
    def _csv(self, name: str, row: dict) -> None:
        p = self.log_dir / name
        new = not p.exists()
        with p.open("a", newline="", encoding="utf-8") as fh:
            w = csv.DictWriter(fh, fieldnames=list(row))
            if new:
                w.writeheader()
            w.writerow(row)

    def locks(self) -> dict:
        try:
            return json.loads(self.locks_path.read_text(encoding="utf-8"))
        except (FileNotFoundError, json.JSONDecodeError):
            return {}

    def lock(self, sub: Sub, reason: str) -> None:
        lk = self.locks()
        if sub.name not in lk:
            lk[sub.name] = {"motivo": reason, "hora": pd.Timestamp.now().isoformat(timespec="seconds")}
            self.locks_path.write_text(json.dumps(lk, indent=2, ensure_ascii=False), encoding="utf-8")
        self.n.send(f"BLOQUEO {sub.name}: {reason}. Para reanudar, borra su entrada de {self.locks_path.name}",
                    key=f"lock_{sub.name}", every_s=6 * 3600)

    def stop_state(self) -> str | None:
        if not self.stop_file.exists():
            return None
        txt = self.stop_file.read_text(encoding="utf-8", errors="ignore").strip().lower()
        return "flat" if txt == "flat" else "stop"

    # --------------------------------------------------------------- datos comunes
    def capital_usd(self) -> float:
        eq = self.b.equity()
        cap = min(self.capital_eur, eq) if self.capital_eur > 0 else eq
        if self.b.currency == "USD":
            return cap
        t = self.b.tick("EURUSD")
        if t is None:
            raise RuntimeError("sin cotización de EURUSD para convertir el capital")
        return cap * t.bid

    def sigma(self, key: str, symbol: str, now: pd.Timestamp, fn) -> float:
        day = now.strftime("%Y-%m-%d %H")            # se recalcula cada hora (barato) por si cambia la vela D1
        if key in self._sigma and self._sigma[key][0] == day:
            return self._sigma[key][1]
        d1 = rates(self.b, symbol, "D1", 3000)
        d1 = d1[d1["time"] + 86400 <= int(now.timestamp())]          # sólo velas D1 completas
        s = fn(d1["close"])
        if not (np.isfinite(s) and s > 0):
            raise RuntimeError(f"σ inválida para {symbol}: {s}")
        self._sigma[key] = (day, s)
        return s

    def spec_step(self, symbol: str) -> float:
        return self.b.spec(symbol).step

    def round_lots(self, x: float, step: float) -> float:
        return round(round(x / step) * step, 8)

    # --------------------------------------------------------------- QQQ
    def order_qqq(self, now: pd.Timestamp, cur: float) -> Order | None:
        q = self.q
        hm = now.hour * 100 + now.minute
        early = EQ.is_early_close_day(now.date(), tuple(q.get("extra_early_days", [])))
        close_hm = int(q["early_close_hm"]) if early else int(q["close_hm"])
        if hm >= close_hm or hm < int(q["start_hm"]):
            return Order(0.0, urgent=True, note="fuera de sesión / cierre diario") if cur != 0 else None
        bars = rates(self.b, q["symbol"], "M5", int(q["bars"]) + 500)
        t0 = bars.index[-1]                                       # vela en curso
        closed = bars.iloc[:-1]
        if self._qqq_bar == t0 and self._qqq_order is not None:   # decisión ya tomada en esta vela
            return self._qqq_order
        if not EQ.is_cash_bar(t0, int(q["start_hm"]), int(q["last_hm"])):
            return None
        cash = closed[[EQ.is_cash_bar(t, int(q["start_hm"]), int(q["last_hm"])) for t in closed.index]].tail(int(q["bars"]))
        if len(cash) < 400:
            raise RuntimeError(f"pocas velas de contado de QQQ ({len(cash)})")
        sig = self.sigma("qqq", q["symbol"], now, EQ.carver_vol_last)
        fc = EQ.forecast(cash["close"].to_numpy(), sig, q)
        spec = self.b.spec(q["symbol"])
        contract = self.b.mt5.symbol_info(q["symbol"]).trade_contract_size or 1.0
        tg = EQ.target(fc, sig, self.capital_usd(), contract, self.tau, q)
        new = EQ.next_position(cur, tg, spec.step)
        new = float(np.clip(new, -self.subs["qqq"].max_lots, self.subs["qqq"].max_lots))
        self.subs["qqq"].info = {"F": round(fc.f, 2), "F1": round(fc.f1, 2), "F2": round(fc.f2, 2), "sigma": round(sig, 5),
                                 "objetivo": round(tg.shares, 2), "banda": f"{tg.lo:.2f}..{tg.hi:.2f}", "lado": tg.side}
        self._csv("cartera_qqq.csv", {"hora": now.isoformat(), "vela": t0.isoformat(), "precio": fc.price, "F1": fc.f1,
                                      "F2": fc.f2, "F": fc.f, "sigma": sig, "objetivo": tg.shares, "lo": tg.lo,
                                      "hi": tg.hi, "lado": tg.side, "actual": cur, "nueva": new})
        self._qqq_bar = t0
        self._qqq_order = Order(new, urgent=abs(new) < abs(cur) and np.sign(new) * np.sign(cur) >= 0, note=f"F {fc.f:+.1f}")
        return self._qqq_order

    # --------------------------------------------------------------- USDJPY continua
    def order_uj_cont(self, now: pd.Timestamp, cur: float) -> Order | None:
        u = self.u
        lt = UJ.to_zone(now, "Europe/London")
        mins = lt.hour * 60 + lt.minute
        if lt.weekday() >= 5 or mins < 7 * 60 or mins >= 16 * 60:
            return Order(0.0, urgent=True, note="fuera de 07:00–16:00 Londres") if cur != 0 else None
        bars = rates(self.b, u["symbol"], "M5", 400).iloc[:-1]                     # sólo cerradas
        st = UJ.continua_state(bars, now, u)
        if not st.ready:
            return Order(0.0, urgent=True, note="sin rango válido") if cur != 0 else None
        sig = self.sigma("usdjpy", u["symbol"], now, UJ.sigma_annual)
        contract = self.b.mt5.symbol_info(u["symbol"]).trade_contract_size
        cap = self.capital_usd()
        lpu = UJ.lots_per_unit(float(u["mult_continua"]), sig, cap, contract)       # lotes por unidad F/10
        cap_units = float(u["max_leverage_continua"]) * cap / contract / lpu
        units = UJ.continua_units(cur / lpu, st.f_s, float(u["buffer"]), cap_units)
        step = self.spec_step(u["symbol"])
        new = self.round_lots(units * lpu, step)
        new = float(np.clip(new, -self.subs["uj_cont"].max_lots, self.subs["uj_cont"].max_lots))
        self.subs["uj_cont"].info = {"x": round(st.x, 3), "F_s": round(st.f_s, 3), "sigma": round(sig, 4),
                                     "lotes/unidad": round(lpu, 4), "tope_unidades": round(cap_units, 3)}
        if new != cur:
            self._csv("cartera_usdjpy_continua.csv", {"hora": now.isoformat(), "velas": st.n_bars, "hi": st.hi, "lo": st.lo,
                                                      "x": st.x, "F_s": st.f_s, "sigma": sig, "lotes_unidad": lpu,
                                                      "actual": cur, "nueva": new})
        return Order(new, urgent=abs(new) < abs(cur) and np.sign(new) * np.sign(cur) >= 0, note=f"F_s {st.f_s:+.2f}")

    # --------------------------------------------------------------- USDJPY gotobi
    def order_uj_gotobi(self, now: pd.Timestamp, cur: float) -> Order | None:
        u = self.u
        w = UJ.gotobi_window(now, u)
        day = UJ.to_zone(now, "Asia/Tokyo").strftime("%Y-%m-%d")
        if w in ("salir", "fuera"):
            return Order(0.0, urgent=True, note="fin del gotobi") if cur != 0 else None
        if w == "dentro":                    # ya dentro de la ventana: se mantiene lo que haya (no se entra tarde)
            if cur == 0 and self._gotobi_skip != day and self._gotobi_day != day:
                self._gotobi_skip = day
                log.info("gotobi %s: no se entró a tiempo (motor arrancado tarde o spread): se salta el día", day)
            return None
        # w == "entrar": se reintenta durante el margen de entrada (p. ej., si el spread es ancho)
        if self._gotobi_day == day:
            return None                      # ya dentro hoy
        if cur != 0:
            self._gotobi_day = day
            return None
        if self.b.dry_run or self.readonly:
            self._gotobi_day = day           # en dry_run/status la posición no cambia: una sola vez
        sig = self.sigma("usdjpy", u["symbol"], now, UJ.sigma_annual)
        contract = self.b.mt5.symbol_info(u["symbol"]).trade_contract_size
        cap = self.capital_usd()
        lots = min(UJ.lots_per_unit(float(u["mult_gotobi"]), sig, cap, contract), float(u["max_leverage_gotobi"]) * cap / contract)
        new = -self.round_lots(lots, self.spec_step(u["symbol"]))
        new = float(np.clip(new, -self.subs["uj_gotobi"].max_lots, 0.0))
        self.subs["uj_gotobi"].info = {"sigma": round(sig, 4), "lotes": new}
        self._csv("cartera_usdjpy_gotobi.csv", {"hora": now.isoformat(), "dia_tokio": day, "sigma": sig, "lotes": new})
        return Order(new, note=f"gotobi {day}")

    # --------------------------------------------------------------- ejecución
    def _spread_ok(self, symbol: str, max_spread: float) -> tuple[bool, float]:
        t = self.b.tick(symbol)
        if t is None:
            return False, math.nan
        sp = t.ask - t.bid
        return (max_spread <= 0 or sp <= max_spread + 1e-12), sp

    def execute(self, sub: Sub, order: Order, cur: float, now: pd.Timestamp, max_spread: float, trade: bool,
                stop: str | None) -> None:
        if stop == "stop" and not order.urgent:
            return
        delta = round(order.lots - cur, 8)
        if abs(delta) < 1e-9:
            return
        if abs(order.lots) > sub.max_lots + 1e-9:
            self.lock(sub, f"objetivo {order.lots} supera max_lots {sub.max_lots}")
            return
        ok_sp, sp = self._spread_ok(sub.symbol, max_spread)
        if not order.urgent and not ok_sp:
            self.n.send(f"{sub.name}: spread {sp:.5f} > {max_spread}; se espera", key=f"sp_{sub.name}", every_s=1800)
            return
        day = now.strftime("%Y-%m-%d")
        if sub.trades_day != day:
            sub.trades_day, sub.trades = day, 0
        if sub.trades >= sub.max_trades and not order.urgent:
            self.lock(sub, f"más de {sub.max_trades} operaciones hoy")
            return
        if not trade:
            log.info("[status] %s: %+.2f → %+.2f (%s)", sub.name, cur, order.lots, order.note)
            return
        ok = self.b.market(sub.symbol, delta, sub.magic, f"{sub.name[:20]}")
        sub.trades += 1
        # MT5 puede tardar en reflejar la operación en positions_get: se espera a verla (hasta ~3 s). Si la orden
        # salió bien y aún no se ve, se toma el objetivo como posición esperada (si no, la conciliación bloquearía
        # el subsistema por error, como el 3-dic-2026).
        after = self.b.position_lots(sub.symbol, sub.magic)[0]
        for _ in range(10):
            if not ok or abs(after - order.lots) < 1e-9:
                break
            time.sleep(0.3)
            after = self.b.position_lots(sub.symbol, sub.magic)[0]
        sub.last_known = order.lots if ok else after
        sub.mismatch = 0
        self._csv("cartera_acciones.csv", {"hora": now.isoformat(), "subsistema": sub.name, "simbolo": sub.symbol,
                                           "antes": cur, "objetivo": order.lots, "despues": after, "spread": sp,
                                           "urgente": order.urgent, "ok": ok, "nota": order.note,
                                           "dry_run": self.b.dry_run})
        if not ok:
            self.n.send(f"{sub.name}: orden fallida ({cur:+.2f} → {order.lots:+.2f}); se reintenta", key=f"fail_{sub.name}",
                        every_s=600)
            time.sleep(float(self.cfg["safety"].get("retry_seconds", 5)))

    def reconcile(self, sub: Sub, cur: float) -> bool:
        """False (y bloqueo) si la posición real cambió sin que el motor lo hiciera (dos ciclos seguidos)."""
        if self.b.dry_run or sub.last_known is None:
            sub.last_known = cur if sub.last_known is None else sub.last_known
            return True
        if abs(cur - sub.last_known) < 1e-9:
            sub.mismatch = 0
            return True
        sub.mismatch += 1
        if sub.mismatch >= 2:
            self.lock(sub, f"posición real {cur:+.2f} distinta de la esperada {sub.last_known:+.2f} (¿cierre manual?)")
        # con una discrepancia no se opera en este ciclo: si MT5 aún no muestra la última orden, volver a mandarla
        # duplicaría la posición (p. ej., una segunda entrada del gotobi). Se espera al siguiente ciclo.
        return False

    # --------------------------------------------------------------- ciclo
    def cycle(self, trade: bool = True) -> None:
        reason = self.b.account_changed()
        if reason:
            self.n.send(f"PARADA: {reason}")
            sys.exit(3)
        stop = self.stop_state()
        if stop:
            self.n.send(f"archivo STOP activo ({stop})", key="stop", every_s=6 * 3600)
        locks = self.locks()
        plan = (("qqq", self.order_qqq, float(self.q["max_spread"])),
                ("uj_cont", self.order_uj_cont, float(self.u["max_spread"])),
                ("uj_gotobi", self.order_uj_gotobi, float(self.u["max_spread"])))
        for key, fn, max_sp in plan:
            sub = self.subs[key]
            try:
                if not self._enabled(key):
                    continue
                t = self.b.tick(sub.symbol)
                if t is None:
                    continue
                now = pd.Timestamp(t.time, unit="s")
                if time.time() - self._local_epoch(t.time) > self.max_tick_age and not self.readonly:
                    continue                                      # precio viejo: mercado cerrado o desconexión
                cur = self.b.position_lots(sub.symbol, sub.magic)[0]
                locked = sub.name in locks
                if not locked and not self.reconcile(sub, cur):
                    continue
                if stop == "flat":
                    order = Order(0.0, urgent=True, note="STOP flat") if cur != 0 else None
                else:
                    order = fn(now, cur)
                if locked:
                    # bloqueado: no abre ni ajusta, pero SÍ ejecuta los cierres a cero (fin de sesión, fin del gotobi,
                    # STOP flat): cerrar siempre reduce riesgo y no deja posiciones abiertas de un día para otro.
                    if order is None or abs(order.lots) > 1e-12 or not order.urgent:
                        continue
                    order = Order(0.0, urgent=True, note=f"cierre con bloqueo ({order.note})")
                if order is not None:
                    self.execute(sub, order, cur, now, max_sp, trade and not self.readonly, stop)
            except SystemExit:
                raise
            except Exception as exc:  # noqa: BLE001
                log.exception("%s: error en el ciclo", sub.name)
                self.n.send(f"{sub.name}: error {exc}", key=f"err_{sub.name}", every_s=1800)

    def _enabled(self, key: str) -> bool:
        if key == "qqq":
            return bool(self.q.get("enabled", True))
        if key == "uj_cont":
            return bool(self.u.get("enabled_continua", True))
        return bool(self.u.get("enabled_gotobi", True))

    def _local_epoch(self, server_epoch: int) -> float:
        """Convierte la hora del servidor (segundos 'como UTC') en epoch real: servidor = NY + 7 h."""
        ts = pd.Timestamp(server_epoch, unit="s") - UJ.SERVER_OFFSET
        return ts.tz_localize("America/New_York", ambiguous=False, nonexistent="shift_forward").timestamp()

    def status(self) -> None:
        for sub in self.subs.values():
            cur = self.b.position_lots(sub.symbol, sub.magic)[0]
            log.info("ESTADO %-17s %-6s mágico %d  posición %+.2f  %s", sub.name, sub.symbol, sub.magic, cur, sub.info)
        log.info("capital usado %.2f USD (capital_eur %.0f, equity %.2f %s)", self.capital_usd(), self.capital_eur,
                 self.b.equity(), self.b.currency)


def setup_logging(log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    fh = logging.handlers.TimedRotatingFileHandler(log_dir / "cartera.log", when="midnight", backupCount=60,
                                                   encoding="utf-8")
    fh.setFormatter(fmt)
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.addHandler(fh)
    root.addHandler(sh)


def main() -> None:
    ap = argparse.ArgumentParser(description="Cartera intradía (QQQ EWMAC + USDJPY) en MT5")
    ap.add_argument("--config", default="live/config_cartera.toml")
    ap.add_argument("--status", action="store_true", help="calcula objetivos y estado sin operar")
    args = ap.parse_args()
    cfg_path = Path(args.config).resolve()
    cfg = tomllib.loads(cfg_path.read_text(encoding="utf-8"))
    base = cfg_path.parent
    setup_logging(base / cfg["general"].get("log_dir", "logs"))
    from live.broker import MT5Broker
    g, m = cfg["general"], cfg["mt5"]
    dry = g["mode"] != "live" or args.status
    broker = MT5Broker(dry_run=dry, deviation_points=int(cfg["safety"]["deviation_points"]), path=m.get("path") or None,
                       expect_server=m.get("expect_server") or None)
    broker.connect()
    if m.get("expect_login") and int(m["expect_login"]) != int(broker.login):
        if not dry:
            raise SystemExit(f"cuenta {broker.login} distinta de expect_login {m['expect_login']}: no se opera")
        log.warning("cuenta %s distinta de expect_login: sólo lectura", broker.login)
    for s in {cfg["qqq"]["symbol"], cfg["usdjpy"]["symbol"], "EURUSD"}:
        broker.spec(s)
    eng = Cartera(cfg, base, broker, readonly=args.status)
    log.info("cartera arrancada: modo %s, capital_eur %s, τ %.0f%%", "STATUS" if args.status else g["mode"],
             cfg["account"]["capital_eur"], 100 * float(cfg["account"]["risk_target"]))
    try:
        if args.status:
            eng.cycle(trade=False)
            eng.status()
            return
        last_status = 0.0
        while True:
            t0 = time.time()
            if not broker.connected():
                broker.reconnect()
            eng.cycle(trade=True)
            if time.time() - last_status > 1800:
                eng.status()
                last_status = time.time()
            time.sleep(max(0.5, float(g["poll_seconds"]) - (time.time() - t0)))
    finally:
        broker.shutdown()


if __name__ == "__main__":
    main()
