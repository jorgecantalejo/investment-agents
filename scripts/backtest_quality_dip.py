"""Backtest de la parte TÉCNICA de «Calidad con descuento»: comprar tras una caída ≥ 25 % por precio o con confirmación de suelo.

Sin filtro fundamental: Yahoo solo da ~4 años de balances, no hay histórico desde 2005 (ver la nota del informe).
Señales (acciones de EE. UU. del universo VCP, 2005-2026, costes 0,10 % por lado):
  «barato»: primer cierre a ≥ 25 % bajo el máximo de 52 semanas (un episodio por caída: se rearma al volver a −10 %).
  «confirmado»: en las últimas 8 semanas estuvo a ≥ 25 % del máximo y con RSI(14) diario < 30 o semanal < 35, y ahora
     cierre semanal sobre la SMA10 semanal (cruce) con volumen semanal sobre la media de 10 semanas. Entrada al cierre del viernes.
Salidas: +40 % (objetivo), 24 meses como máximo; «barato» se mide sin stop y con −12 %; «confirmado» con −12 % o cierre
semanal bajo el mínimo del suelo (mínimo de las 8 semanas previas).
Uso: .venv/bin/python scripts/backtest_quality_dip.py
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from backtest_mean_reversion import COST, load, portfolio_dd, rsi, universe, SECTOR_ETF

TARGET, STOP, MAX_DAYS, DROP = 0.40, 0.12, 504, 0.25
CRASHES = {"2008-09 (sep-08 a dic-09)": ("2008-09-01", "2009-12-31"), "2020 (mar-20 a dic-20)": ("2020-03-01", "2020-12-31"),
           "2022 (jun-22 a jun-23)": ("2022-06-01", "2023-06-30")}


def rsi14(close: pd.Series) -> pd.Series:
    return rsi(close, 14)


def signals(df: pd.DataFrame) -> tuple[pd.Series, pd.Series, pd.Series]:
    c, v = df["close"], df["volume"]
    dd = c / df["high"].rolling(252, min_periods=200).max() - 1
    # «barato»: primer cruce de −25 %, rearmado al recuperar −10 %
    cheap = pd.Series(False, index=c.index)
    armed = True
    for i, x in enumerate(dd.to_numpy()):
        if np.isnan(x):
            continue
        if armed and x <= -DROP:
            cheap.iat[i], armed = True, False
        elif x > -0.10:
            armed = True
    w = df.resample("W-FRI").agg({"close": "last", "volume": "sum", "low": "min"}).dropna()
    w_sma, w_vol = w["close"].rolling(10).mean(), w["volume"].rolling(10).mean().shift(1)
    w_rsi = rsi14(w["close"])
    d_rsi_w = (rsi14(c) < 30).resample("W-FRI").max().reindex(w.index).fillna(False)
    dd_w = (dd <= -DROP).resample("W-FRI").max().reindex(w.index).fillna(False)
    oversold = (d_rsi_w | (w_rsi < 35)).rolling(8).max().astype(bool) & dd_w.rolling(8).max().astype(bool)
    cross = (w["close"] > w_sma) & (w["close"].shift(1) <= w_sma.shift(1)) & (w["volume"] > w_vol)
    floor_w = w["low"].rolling(8).min()
    conf_w = oversold & cross
    # al último día de cotización de cada semana
    last_day = c.groupby(c.index.to_period("W-FRI")).apply(lambda s: s.index[-1])
    conf = pd.Series(False, index=c.index)
    floor = pd.Series(np.nan, index=c.index)
    for wk in w.index[conf_w.to_numpy()]:
        p = wk.to_period("W-FRI")
        if p in last_day.index:
            conf.loc[last_day[p]] = True
            floor.loc[last_day[p]] = floor_w.loc[wk]
    return cheap, conf, floor


def trades(df: pd.DataFrame, sig: pd.Series, floor: pd.Series | None, use_stop: bool) -> list[dict]:
    c, lo, o = df["close"].to_numpy(), df["low"].to_numpy(), df["open"].to_numpy()
    friday = np.r_[df.index[1:].to_period("W-FRI") != df.index[:-1].to_period("W-FRI"), True]
    out, busy = [], -1
    for t in np.flatnonzero(sig.to_numpy()):
        if t <= busy or t + 1 >= len(c):
            continue
        price = c[t]
        fl = floor.iat[t] if floor is not None else np.nan
        exit_j, px, reason = None, None, None
        for j in range(t + 1, min(t + MAX_DAYS + 1, len(c))):
            if use_stop and lo[j] <= price * (1 - STOP):
                exit_j, px, reason = j, min(o[j], price * (1 - STOP)), "stop −12 %"; break
            if use_stop and not np.isnan(fl) and friday[j] and c[j] < fl:
                exit_j, px, reason = j, c[j], "bajo el suelo"; break
            if df["high"].iat[j] >= price * (1 + TARGET):
                exit_j, px, reason = j, max(o[j], price * (1 + TARGET)), "+40 %"; break
        else:
            if j - t >= MAX_DAYS:
                exit_j, px, reason = j, c[j], "24 meses"
        if exit_j is None:
            continue  # aún abierta
        path = c[t + 1:exit_j + 1] / price - 1
        f12 = c[t + 252] / price - 1 if t + 252 < len(c) else np.nan
        f24 = c[t + 504] / price - 1 if t + 504 < len(c) else np.nan
        out.append({"date": df.index[t], "exit": df.index[exit_j], "rsi": 0.0, "ret": px / price * (1 - COST) ** 2 - 1, "reason": reason,
                    "days": exit_j - t, "underwater": float((path < 0).mean()), "mae": float(path.min()), "f12": f12, "f24": f24})
        busy = exit_j
    return out


def stats(tr: pd.DataFrame, years: float) -> dict:
    if tr.empty:
        return {"operaciones": 0}
    r = tr["ret"]
    dd, total = portfolio_dd(tr)
    cagr = ((1 + total / 100) ** (1 / years) - 1) * 100 if total > -100 else -100
    return {"operaciones": len(r), "por_año": round(len(r) / years, 1), "aciertos_%": round((r > 0).mean() * 100, 1),
            "esperanza_%": round(r.mean() * 100, 2), "a_12m_%": round((tr["f12"].dropna() > 0).mean() * 100, 1),
            "a_24m_%": round((tr["f24"].dropna() > 0).mean() * 100, 1), "peor_tramo_%": round(tr["mae"].median() * 100, 1),
            "tiempo_en_negativo_%": round(tr["underwater"].mean() * 100, 1), "meses": round(tr["days"].mean() / 21, 1),
            "stops_%": round(tr["reason"].isin(["stop −12 %", "bajo el suelo"]).mean() * 100, 1),
            "dd_cartera_%": round(dd, 1), "cagr_cartera_%": round(cagr, 1)}


def main() -> None:
    sectors = universe()
    data = load(sorted(sectors) + sorted(set(SECTOR_ETF.values()) | {"SPY"}), "2004-01-01", True)
    spy = data["SPY"]["close"].loc["2005-01-01":]
    years = len(spy) / 252
    spy_cagr = ((spy.iloc[-1] / spy.iloc[0]) ** (1 / years) - 1) * 100
    spy_dd = (spy / spy.cummax() - 1).min() * 100
    print(f"{len([t for t in sectors if t in data])} acciones · 2005 a {spy.index[-1]:%Y-%m-%d} · cartera de 10 huecos del 10 %\n"
          f"S&P 500 (SPY) comprar y mantener: CAGR {spy_cagr:.1f} % · DD máx {spy_dd:.1f} %\n")
    variants = {"Barato, sin stop": ("cheap", False), "Barato, stop −12 %": ("cheap", True), "Confirmado (SMA10w + volumen)": ("conf", True)}
    rows = {k: [] for k in variants}
    for t in sectors:
        if t not in data or len(data[t]) < 300:
            continue
        cheap, conf, floor = signals(data[t])
        for name, (kind, stop) in variants.items():
            rows[name] += trades(data[t], cheap if kind == "cheap" else conf, floor if kind == "conf" else None, stop)
    table, crash = {}, {}
    for name, tr in rows.items():
        tr = pd.DataFrame(tr)
        tr = tr[tr["date"] >= "2005-01-01"]
        table[name] = stats(tr, years)
        for cname, (a, b) in CRASHES.items():
            sub = tr[(tr["date"] >= a) & (tr["date"] <= b)]
            s_a = spy.loc[a:].iloc[0]
            crash[(cname, name)] = {"operaciones": len(sub), "aciertos_%": round((sub["ret"] > 0).mean() * 100, 1) if len(sub) else None,
                                    "esperanza_%": round(sub["ret"].mean() * 100, 2) if len(sub) else None,
                                    "media_12m_%": round(sub["f12"].mean() * 100, 1) if len(sub) else None,
                                    "media_24m_%": round(sub["f24"].mean() * 100, 1) if len(sub) else None,
                                    "SPY_12m_%": round((spy.loc[a:].iloc[min(252, len(spy.loc[a:]) - 1)] / s_a - 1) * 100, 1),
                                    "SPY_24m_%": round((spy.loc[a:].iloc[min(504, len(spy.loc[a:]) - 1)] / s_a - 1) * 100, 1)}
    print(pd.DataFrame(table).T.to_string(), "\n")
    print("Señales en las grandes caídas (12/24 m: rentabilidad media de la acción desde la entrada; SPY desde el inicio del tramo)")
    print(pd.DataFrame(crash).T.to_string())


if __name__ == "__main__":
    main()
