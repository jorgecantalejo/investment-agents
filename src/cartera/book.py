"""Modelo de la cartera y reglas de salida.

Reglas (las mismas para simuladas y reales; R = entrada − stop inicial, por acción):
  1. Stop: si el mínimo toca el stop, se vende todo (al stop, o a la apertura si abre por debajo).
  2. Ruptura fallida: si se compró sobre el pivote y en las primeras `failed_breakout_sessions` sesiones cierra bajo él,
     se vende todo al cierre.
  3. +3R: se vende la mitad (al nivel de +3R, o a la apertura si abre por encima).
  4. +2R: el stop sube a la entrada (desde la sesión siguiente).
  5. Tras vender la mitad, el resto se vende al primer cierre bajo la SMA50.

En las simuladas las reglas se aplican solas, sesión a sesión desde el día siguiente a la compra, y el resultado se recalcula
entero en cada actualización (no se guarda estado derivado). En las reales solo avisan: las ventas y los cambios de stop
los registra el usuario.
"""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Literal

import pandas as pd
from pydantic import BaseModel, Field

FAILED_BREAKOUT_SESSIONS = 5
SMA_EXIT = 50


class Fill(BaseModel):
    date: str
    price: float = Field(description="Precio por acción en la divisa de cotización")
    shares: float
    fx: float = Field(1.0, description="Unidades de la divisa por 1 EUR ese día (1 si cotiza en EUR)")
    fee: float = Field(1.0, description="Comisión en EUR")
    reason: str = ""

    @property
    def eur(self) -> float:
        return self.price * self.shares / self.fx


class StopChange(BaseModel):
    date: str
    stop: float


class Position(BaseModel):
    id: int
    kind: Literal["simulada", "real"]
    ticker: str
    name: str = ""
    market: str = ""
    currency: str = "EUR"
    pivot: float | None = None
    initial_stop: float
    buy: Fill
    sells: list[Fill] = Field(default_factory=list, description="Ventas registradas por el usuario")
    stop_changes: list[StopChange] = Field(default_factory=list, description="Solo reales: stops movidos por el usuario")
    note: str = ""

    @property
    def r_price(self) -> float:
        return self.buy.price - self.initial_stop

    @property
    def risk_eur(self) -> float:
        """1R en euros: lo que se pierde si salta el stop inicial, con las dos comisiones."""
        return self.r_price * self.buy.shares / self.buy.fx + 2 * self.buy.fee

    @property
    def stop(self) -> float:
        return self.stop_changes[-1].stop if self.stop_changes else self.initial_stop

    def level(self, r: float) -> float:
        return self.buy.price + r * self.r_price

    def sells_all(self) -> bool:
        """Cerrada por ventas del usuario (las simuladas pueden cerrarse además por las reglas: ver `evaluate`)."""
        return sum(s.shares for s in self.sells) >= self.buy.shares - 1e-9


class Book(BaseModel):
    positions: list[Position] = Field(default_factory=list)

    @classmethod
    def open_tickers(cls, path: Path) -> list[str]:
        """Tickers con posición abierta (sin importes): para la web pública y las alertas."""
        if not path.exists():
            return []
        return sorted({p.ticker for p in cls.model_validate_json(path.read_text(encoding="utf-8")).positions if not p.sells_all()})

    def next_id(self) -> int:
        return max((p.id for p in self.positions), default=0) + 1

    def find(self, ref: str) -> Position:
        """Por id (`3` o `#3`) o por ticker si solo hay una posición abierta con él."""
        ref = ref.lstrip("#")
        if ref.isdigit():
            match = [p for p in self.positions if p.id == int(ref)]
        else:
            match = [p for p in self.positions if p.ticker.upper() == ref.upper() and not p.sells_all()]
        if len(match) != 1:
            raise ValueError(f"'{ref}': {'ninguna posición' if not match else 'varias posiciones; usa el número'}")
        return match[0]


class Event(BaseModel):
    date: str
    text: str


class Valuation(BaseModel):
    """Estado calculado de una posición a la fecha de los últimos datos."""

    position: Position
    fills: list[Fill] = Field(description="Ventas: las del usuario y, en las simuladas, las que aplican las reglas")
    events: list[Event] = Field(default_factory=list)
    alerts: list[str] = Field(default_factory=list, description="Solo reales: qué hacer según las reglas")
    stop: float
    shares_open: float
    last_date: str | None = None
    last_price: float | None = None
    last_fx: float = 1.0
    sessions: int = 0
    pnl_eur: float = 0.0
    error: str | None = None

    @property
    def closed(self) -> bool:
        return self.shares_open <= 1e-9

    @property
    def r_multiple(self) -> float:
        return self.pnl_eur / self.position.risk_eur if self.position.risk_eur > 0 else 0.0

    @property
    def exit_date(self) -> str | None:
        return self.fills[-1].date if self.closed and self.fills else None


def _fx_on(fx: pd.Series | None, day: pd.Timestamp) -> float:
    if fx is None or fx.empty:
        return 1.0
    past = fx.loc[:day]
    return float(past.iloc[-1]) if len(past) else float(fx.iloc[0])


def _pnl(p: Position, fills: list[Fill], shares_open: float, price: float | None, fx: float) -> float:
    proceeds = sum(f.eur - f.fee for f in fills)
    open_value = shares_open * price / fx - p.buy.fee if shares_open > 1e-9 and price is not None else 0.0  # neto si se vende hoy
    return proceeds + open_value - (p.buy.eur + p.buy.fee)


def _shares(value: float) -> str:
    return f"{value:g}".replace(".", ",")


def _fmt(value: float) -> str:
    return f"{value:,.2f}".replace(",", " ").replace(".", ",")


def evaluate(p: Position, ohlc: pd.DataFrame, fx: pd.Series | None, live: pd.DataFrame | None = None) -> Valuation:
    """Aplica las reglas sobre las sesiones completas posteriores a la compra (`ohlc`) y valora al último precio
    (`live` puede traer además la vela de hoy aún abierta, solo para valorar)."""
    sma = ohlc["close"].rolling(SMA_EXIT).mean()
    after = ohlc[ohlc.index > pd.Timestamp(p.buy.date)]
    events = [Event(date=p.buy.date, text=f"Compra de {_shares(p.buy.shares)} acciones a {_fmt(p.buy.price)} · stop {_fmt(p.initial_stop)}")]
    fee = p.buy.fee
    if p.kind == "simulada":
        fills, stop, shares, half, sessions = [], p.initial_stop, p.buy.shares, False, 0
        manual = sorted(p.sells, key=lambda f: f.date)

        def sell(day, price, qty, reason):
            nonlocal shares
            qty = min(qty, shares)
            fills.append(Fill(date=f"{day:%Y-%m-%d}", price=round(price, 4), shares=qty, fx=_fx_on(fx, day), fee=fee, reason=reason))
            events.append(Event(date=f"{day:%Y-%m-%d}", text=f"{reason}: venta de {_shares(qty)} acciones a {_fmt(price)}"))
            shares -= qty

        for day, bar in after.iterrows():
            sessions += 1
            if bar["low"] <= stop:
                sell(day, min(bar["open"], stop), shares, "Stop en la entrada" if stop >= p.buy.price else "Stop")
            elif p.pivot and p.buy.price >= p.pivot and sessions <= FAILED_BREAKOUT_SESSIONS and bar["close"] < p.pivot:
                sell(day, bar["close"], shares, "Ruptura fallida")
            else:
                if not half and bar["high"] >= p.level(3):
                    sell(day, max(bar["open"], p.level(3)), shares / 2, "+3R")
                    half = True
                if stop < p.buy.price and bar["high"] >= p.level(2):
                    stop = p.buy.price
                    events.append(Event(date=f"{day:%Y-%m-%d}", text=f"+2R: stop a la entrada ({_fmt(stop)})"))
                if half and shares > 1e-9 and pd.notna(sma.loc[day]) and bar["close"] < sma.loc[day]:
                    sell(day, bar["close"], shares, f"Cierre bajo la SMA{SMA_EXIT}")
            while manual and manual[0].date <= f"{day:%Y-%m-%d}" and shares > 1e-9:
                m = manual.pop(0)
                sell(day, m.price, m.shares, m.reason or "Venta manual")
            if shares <= 1e-9:
                break
        for m in manual:  # ventas manuales posteriores a la última sesión completa
            if shares > 1e-9:
                fills.append(m.model_copy(update={"shares": min(m.shares, shares)}))
                events.append(Event(date=m.date, text=f"{m.reason or 'Venta manual'}: venta de {_shares(min(m.shares, shares))} acciones a {_fmt(m.price)}"))
                shares -= min(m.shares, shares)
        alerts: list[str] = []
    else:
        fills, stop, sessions = list(p.sells), p.stop, len(after)
        shares = p.buy.shares - sum(f.shares for f in fills)
        for f in fills:
            events.append(Event(date=f.date, text=f"{f.reason or 'Venta'}: {_shares(f.shares)} acciones a {_fmt(f.price)}"))
        for c in p.stop_changes:
            events.append(Event(date=c.date, text=f"Stop movido a {_fmt(c.stop)}"))
        events.sort(key=lambda e: e.date)
        alerts = _real_alerts(p, after, sma, stop, shares) if shares > 1e-9 else []

    bars = live if live is not None and len(live) else ohlc
    last_day = bars.index[-1] if len(bars) else None
    price = float(bars["close"].iloc[-1]) if last_day is not None else None
    last_fx = _fx_on(fx, last_day) if last_day is not None else p.buy.fx
    return Valuation(position=p, fills=fills, events=events, alerts=alerts, stop=stop, shares_open=max(shares, 0.0),
                     last_date=f"{last_day:%Y-%m-%d}" if last_day is not None else None, last_price=price, last_fx=last_fx,
                     sessions=sessions, pnl_eur=round(_pnl(p, fills, max(shares, 0.0), price, last_fx), 2))


def _real_alerts(p: Position, after: pd.DataFrame, sma: pd.Series, stop: float, shares: float) -> list[str]:
    if after.empty:
        return []
    out = []
    since = max([p.buy.date] + [c.date for c in p.stop_changes])
    watched = after[after.index >= pd.Timestamp(since)] if p.stop_changes else after
    hit = watched[watched["low"] <= stop]
    if len(hit):
        out.append(f"Stop tocado el {hit.index[0]:%Y-%m-%d} (mínimo {_fmt(hit['low'].iloc[0])}): si tu orden no ha saltado, vende ya.")
    last = after.iloc[-1]
    if p.pivot and p.buy.price >= p.pivot and len(after) <= FAILED_BREAKOUT_SESSIONS and last["close"] < p.pivot:
        out.append(f"Ruptura fallida: ha cerrado bajo el pivote ({_fmt(p.pivot)}). Vende sin esperar al stop.")
    high = after["high"].max()
    sold_some = bool(p.sells)
    if not sold_some and high >= p.level(3):
        out.append(f"Ha llegado a +3R ({_fmt(p.level(3))}): vende la mitad ({_shares(shares / 2)} acciones).")
    if stop < p.buy.price and high >= p.level(2):
        out.append(f"Ha llegado a +2R ({_fmt(p.level(2))}): sube el stop a la entrada ({_fmt(p.buy.price)}).")
    last_sma = sma.iloc[-1] if len(sma) else None
    if sold_some and last_sma is not None and pd.notna(last_sma) and last["close"] < last_sma:
        out.append(f"Ha cerrado bajo la SMA{SMA_EXIT} ({_fmt(last_sma)}): vende el resto.")
    return out


KIND_LABELS = {"simulada": "Simuladas", "real": "Reales"}


class Summary(BaseModel):
    kind: str
    open: int = 0
    closed: int = 0
    wins: int = 0
    avg_r: float | None = None
    avg_win_r: float | None = None
    avg_loss_r: float | None = None
    realized_eur: float = 0.0
    open_eur: float = 0.0

    @property
    def label(self) -> str:
        return KIND_LABELS[self.kind]

    @property
    def win_rate(self) -> float | None:
        return self.wins / self.closed * 100 if self.closed else None


def summarize(kind: str, vals: list[Valuation]) -> Summary:
    mine = [v for v in vals if v.position.kind == kind and not v.error]
    closed = [v for v in mine if v.closed]
    wins = [v.r_multiple for v in closed if v.pnl_eur > 0]
    losses = [v.r_multiple for v in closed if v.pnl_eur <= 0]
    mean = lambda xs: round(sum(xs) / len(xs), 2) if xs else None  # noqa: E731
    return Summary(kind=kind, open=len(mine) - len(closed), closed=len(closed), wins=len(wins), avg_r=mean(wins + losses),
                   avg_win_r=mean(wins), avg_loss_r=mean(losses), realized_eur=round(sum(v.pnl_eur for v in closed), 2),
                   open_eur=round(sum(v.pnl_eur for v in mine if not v.closed), 2))


def today() -> str:
    return date.today().isoformat()
