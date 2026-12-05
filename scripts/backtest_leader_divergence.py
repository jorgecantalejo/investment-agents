"""Backtest de «Fuerza relativa inversa» (Leader Divergence): líderes que aguantan mientras el SPY corrige.

Reglas (encargo del 2026-12-05), señal al cierre del día t:
  entorno: SPY < SMA50 (desglose SPY sobre / bajo SMA200; también se mide con SPY > SMA50 como control)
  estructura: cierre > SMA50 y > SMA200, SMA50 > SMA200, SMA50 más alta que hace 10 sesiones, cierre a ≤ 15 % del máximo de 52 semanas
  fuerza relativa: RS = acción / SPY en el percentil ≥ 90 de sus últimas 63 sesiones y retorno 20d acción − SPY > +5 %
  gatillo «pullback»: en las últimas 5 sesiones el mínimo tocó la EMA21 o la SMA50 (±1 %) con el volumen medio de 3 sesiones
    bajo su media de 20, y hoy vela de giro (cierre en el tercio alto del rango y sobre el cierre anterior, o cruce al alza de la EMA10)
  gatillo «ruptura» (comparativa, VCP simplificado): cierre sobre el máximo de las 20 sesiones anteriores con volumen ≥ 1,4× la media de 50
  variante «SPY sin mínimos»: además, el SPY no ha marcado un mínimo de 10 sesiones en las 3 últimas
Entrada al cierre de t. Salidas: stop −7 % intradía; cierre bajo la SMA50; dos cierres seguidos bajo la EMA21;
mitad vendida a +2,5R (R = 7 % → +17,5 %). Costes 0,10 % por lado. Cartera de 10 huecos del 10 %.

Usa la caché de scripts/backtest_mean_reversion.py (lanzarlo antes si no existe).
Uso: .venv/bin/python scripts/backtest_leader_divergence.py
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from backtest_mean_reversion import COST, PERIODS, load, portfolio_dd, universe, SECTOR_ETF

STOP, TARGET_R, MAX_DAYS = 0.07, 2.5, 250


def features(df: pd.DataFrame, spy: pd.DataFrame) -> pd.DataFrame:
    c, h, lo, v = df["close"], df["high"], df["low"], df["volume"]
    s_c = spy["close"].reindex(df.index)
    f = pd.DataFrame(index=df.index)
    f["sma50"], f["sma200"] = c.rolling(50).mean(), c.rolling(200).mean()
    f["ema21"], f["ema10"] = c.ewm(span=21, adjust=False).mean(), c.ewm(span=10, adjust=False).mean()
    rs = c / s_c
    structure = (c > f["sma50"]) & (c > f["sma200"]) & (f["sma50"] > f["sma200"]) & (f["sma50"] > f["sma50"].shift(10)) \
        & (c >= 0.85 * h.rolling(252).max())
    strength = (rs >= rs.rolling(63).quantile(0.9)) & ((c / c.shift(20)) - (s_c / s_c.shift(20)) > 0.05)
    touched = ((lo <= f["ema21"] * 1.01) | (lo <= f["sma50"] * 1.01)).rolling(5).max().astype(bool)
    quiet = v.rolling(3).mean().shift(1) < v.rolling(20).mean().shift(1)
    rng = (h - lo).replace(0, np.nan)
    turn = (((c - lo) / rng >= 2 / 3) & (c > c.shift(1))) | ((c > f["ema10"]) & (c.shift(1) <= f["ema10"].shift(1)))
    f["pullback"] = structure & strength & touched & quiet & turn
    f["breakout"] = structure & strength & (c > h.rolling(20).max().shift(1)) & (v >= 1.4 * v.rolling(50).mean().shift(1))
    f["strength"] = rs / rs.rolling(63).mean()
    return f


def trades(df: pd.DataFrame, f: pd.DataFrame, signal: pd.Series) -> list[dict]:
    cv, ov, lv = df["close"].to_numpy(), df["open"].to_numpy(), df["low"].to_numpy()
    s50, e21, strength = f["sma50"].to_numpy(), f["ema21"].to_numpy(), f["strength"].to_numpy()
    out, busy = [], -1
    for t in np.flatnonzero(signal.fillna(False).to_numpy()):
        if t <= busy:
            continue
        price, stop, target = cv[t], cv[t] * (1 - STOP), cv[t] * (1 + STOP * TARGET_R)
        half, below, legs, reason, j = False, 0, [], None, t
        for j in range(t + 1, min(t + MAX_DAYS, len(cv))):
            if lv[j] <= stop:
                legs.append(min(ov[j], stop)); reason = "stop −7 %"; break
            if not half and df["high"].iat[j] >= target:
                legs.append(target); half = True
            if cv[j] < s50[j]:
                legs.append(cv[j]); reason = "cierre < SMA50"; break
            below = below + 1 if cv[j] < e21[j] else 0
            if below >= 2:
                legs.append(cv[j]); reason = "2 cierres < EMA21"; break
        else:
            legs.append(cv[j]); reason = "fin de datos"
        if reason == "fin de datos" and j >= len(cv) - 1:
            continue  # operación aún abierta
        weights = [0.5, 0.5] if half else [1.0]
        ret = sum(w * (px / price * (1 - COST) ** 2 - 1) for w, px in zip(weights, legs))
        out.append({"date": df.index[t], "exit": df.index[j], "rsi": -strength[t], "ret": ret, "days": j - t, "reason": reason, "half": half})
        busy = j
    return out


def stats(tr: pd.DataFrame, years: float | None = None) -> dict:
    if tr.empty:
        return {"operaciones": 0}
    r = tr["ret"]
    win, loss = r[r > 0], r[r <= 0]
    dd, total = portfolio_dd(tr)
    return {"operaciones": len(r), "por_año": round(len(r) / years, 1) if years else None, "aciertos_%": round(len(win) / len(r) * 100, 1),
            "gan_media_%": round(win.mean() * 100, 2) if len(win) else 0, "pérd_media_%": round(loss.mean() * 100, 2) if len(loss) else 0,
            "esperanza_%": round(r.mean() * 100, 2), "f_benef": round(win.sum() / -loss.sum(), 2) if len(loss) else None,
            "a_2,5R_%": round(tr["half"].mean() * 100, 1), "stops_7_%": round((tr["reason"] == "stop −7 %").mean() * 100, 1),
            "días": round(tr["days"].mean(), 1), "dd_cartera_%": round(dd, 1), "rent_cartera_%": round(total, 1)}


def main() -> None:
    sectors = universe()
    data = load(sorted(sectors) + sorted(set(SECTOR_ETF.values()) | {"SPY"}), "2004-01-01", True)
    spy = data["SPY"]
    sc, sl = spy["close"], spy["low"]
    env = pd.DataFrame({"below50": sc < sc.rolling(50).mean(), "below200": sc < sc.rolling(200).mean(),
                        "calm": ~(sl <= sl.rolling(10).min()).rolling(3).max().astype(bool)})
    days = env.loc["2005-01-01":]
    years_all = len(days) / 252
    print(f"{len([t for t in sectors if t in data])} acciones · 2005 a {spy.index[-1]:%Y-%m-%d} · "
          f"SPY < SMA50 el {days['below50'].mean() * 100:.0f} % de las sesiones\n")
    for trigger in ("pullback", "breakout"):
        for calm in (False, True):
            rows = []
            for t in sectors:
                if t not in data:
                    continue
                f = features(data[t], spy)
                e = env.reindex(f.index)
                sig = f[trigger] & (e["calm"] if calm else True)
                rows += trades(data[t], f, sig)
            tr = pd.DataFrame(rows)
            tr = tr[tr["date"] >= "2005-01-01"].reset_index(drop=True)
            e = env.reindex(tr["date"])
            b50, b200 = e["below50"].to_numpy(bool), e["below200"].to_numpy(bool)
            yrs = lambda m: years_all * m.mean()
            print(f"=== Gatillo {'pullback a EMA21/SMA50' if trigger == 'pullback' else 'ruptura de máximos (VCP simplificado)'}"
                  f"{' · SPY sin mínimos de 10 días' if calm else ''} ===")
            table = {"SPY < SMA50 (estrategia)": stats(tr[b50], yrs(days["below50"])),
                     "  · y SPY > SMA200": stats(tr[b50 & ~b200], yrs(days["below50"] & ~days["below200"])),
                     "  · y SPY < SMA200": stats(tr[b50 & b200], yrs(days["below50"] & days["below200"])),
                     "Control: SPY > SMA50": stats(tr[~b50], yrs(~days["below50"]))}
            for name, (a, b) in PERIODS.items():
                table[name] = stats(tr[b50 & (tr["date"] >= a).to_numpy() & (tr["date"] <= b).to_numpy()])
            print(pd.DataFrame(table).T.to_string(), "\n")


if __name__ == "__main__":
    main()
