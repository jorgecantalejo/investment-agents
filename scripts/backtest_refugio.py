"""¿Dónde aparcar el dinero cuando la estrategia de régimen del S&P 500 está al 0 %? Monetario frente a oro, bonos o mezclas.

Usa las reglas reales de la estrategia (config.yaml → regime_strategies, src/quant/regime.py) para la exposición diaria al SPY;
el resto del capital va al refugio elegido. Todo en dólares, con dividendos, sin impuestos ni costes de traspaso.
Refugios: monetario (letras del Tesoro a 3 meses, ^IRX, menos 0,15 %), GLD (oro), IEF (bonos EE. UU. 7-10 años), TLT (20+ años), 50 % GLD + 50 % IEF,
y «tendencia»: cada viernes, el mejor de GLD e IEF por rentabilidad de 3 meses si es positiva; si ninguno, monetario.
Desde 2005 (GLD empieza a finales de 2004).
Uso: .venv/bin/python scripts/backtest_refugio.py
"""

from __future__ import annotations

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import yfinance as yf

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src.config import load_config  # noqa: E402
from src.quant.regime import daily_indicators, replay, weekly_frame  # noqa: E402
from src.quant.regime_snapshot import params_from_config  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
SINCE = "2005-01-03"


def download(tickers: list[str]) -> dict[str, pd.DataFrame]:
    raw = yf.download(tickers, start="1993-01-01", auto_adjust=True, group_by="ticker", progress=False)
    return {t: raw[t].dropna(how="all").rename(columns=str.lower) for t in tickers}


def metrics(r: pd.Series) -> dict:
    eq = (1 + r).cumprod()
    years = len(r) / 252
    yearly = (1 + r).groupby(r.index.year).prod() - 1
    return {"CAGR_%": round((eq.iloc[-1] ** (1 / years) - 1) * 100, 2), "DD_máx_%": round((eq / eq.cummax() - 1).min() * 100, 1),
            "volatilidad_%": round(r.std() * np.sqrt(252) * 100, 1), "peor_año_%": round(yearly.min() * 100, 1),
            "1.000 $ →": round(1000 * eq.iloc[-1])}


def main() -> None:
    cfg = next(c for c in load_config(ROOT / "config.yaml").regime_strategies.values() if c.enabled)
    p = params_from_config(cfg)
    d = download([cfg.ticker, "^VIX", "GLD", "IEF", "TLT", "^IRX"])
    spy = d[cfg.ticker][["open", "high", "low", "close", "volume"]]
    daily = daily_indicators(spy, d["^VIX"]["close"], p)
    exp = replay(daily, weekly_frame(daily, p), p).daily_exposure
    idx = spy.loc[SINCE:].index
    ret = {t: d[t]["close"].reindex(idx).ffill().pct_change().fillna(0.0) for t in ("GLD", "IEF", "TLT")}
    ret["SPY"] = spy["close"].reindex(idx).pct_change().fillna(0.0)
    tbill = (d["^IRX"]["close"].reindex(idx).ffill().shift(1).bfill() - 0.15).clip(lower=0)
    cash = (1 + tbill / 100) ** (1 / 252) - 1
    held = exp.reindex(idx).shift(1).fillna(0.0)  # exposición al cierre anterior

    # «tendencia»: decisión cada viernes con la rentabilidad de 63 sesiones, aplicada desde la sesión siguiente
    mom = {t: d[t]["close"].reindex(idx).ffill().pct_change(63) for t in ("GLD", "IEF")}
    fridays = idx[np.r_[idx[1:].to_period("W-FRI") != idx[:-1].to_period("W-FRI"), True]]
    pick = pd.Series(index=fridays, dtype=object)
    for f in fridays:
        best = max(("GLD", "IEF"), key=lambda t: mom[t].loc[f] if pd.notna(mom[t].loc[f]) else -9)
        pick.loc[f] = best if pd.notna(mom[best].loc[f]) and mom[best].loc[f] > 0 else "cash"
    pick = pick.reindex(idx).ffill().shift(1).fillna("cash")
    trend = pd.Series(np.select([pick == "GLD", pick == "IEF"], [ret["GLD"], ret["IEF"]], cash), index=idx)

    refuges = {"Monetario (actual)": cash, "Oro (GLD)": ret["GLD"], "Bonos 7-10 años (IEF)": ret["IEF"], "Bonos 20+ años (TLT)": ret["TLT"],
               "50 % oro + 50 % bonos 7-10": 0.5 * ret["GLD"] + 0.5 * ret["IEF"], "Tendencia (oro / bonos / monetario)": trend}
    print(f"Estrategia: {cfg.name} · {idx[0]:%Y-%m-%d} a {idx[-1]:%Y-%m-%d} · fuera del mercado el {(1 - held.mean()) * 100:.0f} % del tiempo · USD\n")
    table = {"S&P 500 comprar y mantener": metrics(ret["SPY"])}
    for name, r in refuges.items():
        table[f"Estrategia + {name}"] = metrics(held * ret["SPY"] + (1 - held) * r)
    print(pd.DataFrame(table).T.to_string(), "\n")

    # Cada periodo fuera del mercado: qué hizo cada refugio mientras tanto
    out = held < 0.5
    spells, start = [], None
    for day, flag in out.items():
        if flag and start is None:
            start = day
        elif not flag and start is not None:
            spells.append((start, prev)); start = None
        prev = day
    if start is not None:
        spells.append((start, idx[-1]))
    rows = {}
    for a, b in spells:
        if (b - a).days < 20:
            continue
        rows[f"{a:%Y-%m-%d} a {b:%Y-%m-%d}"] = {"SPY_%": round(((1 + ret["SPY"].loc[a:b]).prod() - 1) * 100, 1),
                                               **{k.split(" (")[0]: round(((1 + r.loc[a:b]).prod() - 1) * 100, 1) for k, r in refuges.items()}}
    print("Periodos fuera del mercado (rentabilidad de cada refugio durante el periodo, %)")
    print(pd.DataFrame(rows).T.to_string())


if __name__ == "__main__":
    main()
