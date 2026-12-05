"""Backtest de la reversión a la media RSI(2) (estilo Connors) en las acciones de EE. UU. del universo VCP.

Reglas (encargo del 2026-12-05):
  señal al cierre del día t: cierre > SMA200, RSI(2) < 10, 3 cierres seguidos en rojo o −5 % en 3 sesiones,
  volumen medio de 50 sesiones > 2 M de acciones, y el SPY o el ETF de su sector también por debajo de hace 3 sesiones.
  Entrada «cierre»: al cierre de t. Entrada «buy stop»: en t+1 si supera el máximo de t + 0,05 (orden de un día).
  Salida: primer cierre sobre la SMA5; stop −6 % desde la entrada (intradía); como mucho 7 sesiones.
  Costes: 0,10 % por lado (1 € de Trade Republic en ~1.000 € más el diferencial).

Limitaciones: componentes actuales del índice (sesgo de supervivencia) y sin filtro de resultados (no hay histórico gratis).

Uso: .venv/bin/python scripts/backtest_mean_reversion.py [--desde 2005-01-01] [--sin-cache]
"""

from __future__ import annotations

import argparse
import csv
from pathlib import Path

import numpy as np
import pandas as pd
import yfinance as yf

ROOT = Path(__file__).resolve().parent.parent
CACHE = ROOT / "data" / "cache" / "backtest_mr.pkl"
SECTOR_ETF = {"Information Technology": "XLK", "Technology": "XLK", "Financials": "XLF", "Financial Services": "XLF", "Banks": "XLF",
              "Health Care": "XLV", "Healthcare": "XLV", "Consumer Discretionary": "XLY", "Consumer Cyclical": "XLY", "Utilities": "XLU",
              "Consumer Staples": "XLP", "Consumer Defensive": "XLP", "Energy": "XLE", "Real Estate": "XLRE", "Materials": "XLB",
              "Basic Materials": "XLB", "Communication Services": "XLC", "Industrials": "XLI"}
COST = 0.001
PERIODS = {"Crisis 2008 (oct-07 a mar-09)": ("2007-10-09", "2009-03-09"), "COVID (feb-20 a mar-20)": ("2020-02-19", "2020-03-23"),
           "Bajista 2022": ("2022-01-03", "2022-10-12")}


def universe() -> dict[str, str]:
    with (ROOT / "estrategias" / "vcp_universo.csv").open(encoding="utf-8", newline="") as fh:
        return {r["ticker"]: r["sector"] for r in csv.DictReader(fh) if r["mercado"] == "EE. UU."}


def load(tickers: list[str], start: str, use_cache: bool) -> dict[str, pd.DataFrame]:
    if use_cache and CACHE.exists():
        return pd.read_pickle(CACHE)
    raw = yf.download(tickers, start=start, auto_adjust=True, group_by="ticker", progress=False, threads=True)
    data = {}
    for t in tickers:
        if t in raw.columns.get_level_values(0):
            df = raw[t].dropna(how="all").rename(columns=str.lower)
            if len(df) > 260:
                data[t] = df[["open", "high", "low", "close", "volume"]]
    CACHE.parent.mkdir(parents=True, exist_ok=True)
    pd.to_pickle(data, CACHE)
    return data


def rsi(close: pd.Series, n: int = 2) -> pd.Series:
    delta = close.diff()
    up = delta.clip(lower=0).ewm(alpha=1 / n, adjust=False).mean()
    down = (-delta.clip(upper=0)).ewm(alpha=1 / n, adjust=False).mean()
    return 100 - 100 / (1 + up / down.replace(0, np.nan))


def trades_for(df: pd.DataFrame, panic: pd.Series, entry: str, sma_filter: bool) -> list[dict]:
    c, o, h, lo = df["close"], df["open"], df["high"], df["low"]
    sma5, sma200 = c.rolling(5).mean(), c.rolling(200).mean()
    red3 = (c < c.shift(1)) & (c.shift(1) < c.shift(2)) & (c.shift(2) < c.shift(3))
    signal = (rsi(c) < 10) & (red3 | (c / c.shift(3) - 1 < -0.05)) & (df["volume"].rolling(50).mean() > 2e6) & panic.reindex(df.index).fillna(False)
    if sma_filter:
        signal &= c > sma200
    else:
        signal &= sma200.notna()
    r2 = rsi(c).to_numpy()
    idx, out, busy_until = df.index, [], -1
    n_signals = int(signal.sum())
    cv, ov, hv, lv, s5 = c.to_numpy(), o.to_numpy(), h.to_numpy(), lo.to_numpy(), sma5.to_numpy()
    for t in np.flatnonzero(signal.to_numpy()):
        if t <= busy_until:
            continue
        if entry == "cierre":
            i, price = t, cv[t]
        else:
            i = t + 1
            if i >= len(cv):
                continue
            trigger = hv[t] + 0.05
            if hv[i] < trigger:
                continue
            price = max(ov[i], trigger)
        stop = price * 0.94
        exit_i = exit_px = reason = None
        first = i if entry != "cierre" else i + 1  # con buy stop el propio día de la entrada ya cuenta
        for j in range(first, min(i + 8, len(cv))):
            if lv[j] <= stop:  # el día de la entrada no se sabe el orden intradía: se asume lo peor
                exit_i, exit_px, reason = j, (min(ov[j], stop) if j > i else stop), "stop"
                break
            if cv[j] > s5[j]:
                exit_i, exit_px, reason = j, cv[j], "sma5"
                break
            if j - i >= 7:
                exit_i, exit_px, reason = j, cv[j], "tiempo"
                break
        if exit_i is None:
            continue
        busy_until = exit_i
        out.append({"date": idx[t], "exit": idx[exit_i], "rsi": r2[t], "ret": exit_px / price * (1 - COST) ** 2 - 1,
                    "days": exit_i - i, "reason": reason})
    return out, n_signals


def regime(spy: pd.DataFrame) -> pd.DataFrame:
    c = spy["close"]
    return pd.DataFrame({"above200": c > c.rolling(200).mean(), "above50": c > c.rolling(50).mean()})


SLOTS = 10  # cartera: 10 huecos del 10 % del capital; si hay más señales que huecos, primero las de RSI(2) más bajo


def portfolio_dd(tr: pd.DataFrame) -> tuple[float, float]:
    """Drawdown máximo y rentabilidad total de una cartera de SLOTS huecos (resultado anotado al cerrar cada operación)."""
    if tr.empty:
        return 0.0, 0.0
    tr = tr.sort_values(["date", "rsi"])
    busy: list[pd.Timestamp] = []
    events = []
    for row in tr.itertuples():
        busy = [e for e in busy if e > row.date]
        if len(busy) < SLOTS:
            busy.append(row.exit)
            events.append((row.exit, row.ret / SLOTS))
    pnl = pd.Series([r for _, r in events], index=[d for d, _ in events]).sort_index()
    equity = (1 + pnl).cumprod()
    return float((equity / equity.cummax() - 1).min() * 100), float((equity.iloc[-1] - 1) * 100)


def stats(tr: pd.DataFrame, signals: int | None = None) -> dict:
    if tr.empty:
        return {"operaciones": 0}
    r = tr["ret"]
    win, loss = r[r > 0], r[r <= 0]
    dd, total = portfolio_dd(tr)
    out = {"señales": signals, "operaciones": len(r), "aciertos_%": round(len(win) / len(r) * 100, 1),
           "gan_media_%": round(win.mean() * 100, 2) if len(win) else 0, "pérd_media_%": round(loss.mean() * 100, 2) if len(loss) else 0,
           "esperanza_%": round(r.mean() * 100, 2), "f_benef": round(win.sum() / -loss.sum(), 2) if len(loss) else None,
           "stop_6%": int((tr["reason"] == "stop").sum()), "stop_tiempo": int((tr["reason"] == "tiempo").sum()),
           "salida_sma5": int((tr["reason"] == "sma5").sum()), "dd_cartera_%": round(dd, 1), "rent_cartera_%": round(total, 1)}
    if signals is None:
        out.pop("señales")
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--desde", default="2004-01-01")
    ap.add_argument("--sin-cache", action="store_true")
    args = ap.parse_args()
    sectors = universe()
    etfs = sorted(set(SECTOR_ETF.values()) | {"SPY"})
    data = load(sorted(sectors) + etfs, args.desde, not args.sin_cache)
    spy = data["SPY"]
    falling = {e: data[e]["close"] < data[e]["close"].shift(3) for e in etfs if e in data}
    reg = regime(spy)
    print(f"{len([t for t in sectors if t in data])} acciones · desde 2005 hasta {spy.index[-1]:%Y-%m-%d} · cartera de {SLOTS} huecos para el drawdown\n")
    for entry in ("cierre", "buy stop"):
        for sma_filter in (True, False):
            rows, sig_dates = [], []
            for t, sector in sectors.items():
                if t not in data:
                    continue
                etf = SECTOR_ETF.get(sector)
                panic = falling["SPY"] | falling[etf].reindex(falling["SPY"].index).fillna(False) if etf in falling else falling["SPY"]
                tr_t, _ = trades_for(data[t], panic, entry, sma_filter)
                rows += tr_t
            tr = pd.DataFrame(rows)
            tr = tr[tr["date"] >= "2005-01-01"].reset_index(drop=True)
            r = reg.reindex(tr["date"])
            a200, a50 = r["above200"].to_numpy(dtype=bool), r["above50"].to_numpy(dtype=bool)
            print(f"=== Entrada {entry} · {'con' if sma_filter else 'SIN'} filtro de la acción sobre su SMA200 ===")
            table = {"Todo": stats(tr), "A · SPY > SMA200": stats(tr[a200]), "B · SPY < SMA200": stats(tr[~a200]),
                     "B y SPY < SMA50": stats(tr[~a200 & ~a50]), "B y SPY > SMA50 (rebote)": stats(tr[~a200 & a50])}
            for name, (a, b) in PERIODS.items():
                table[name] = stats(tr[(tr["date"] >= a) & (tr["date"] <= b)])
            print(pd.DataFrame(table).T.to_string(), "\n")


if __name__ == "__main__":
    main()
