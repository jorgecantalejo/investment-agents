"""Ciclo y valoración de bitcoin solo con el precio: múltiplo de Mayer, SMA 200 semanas, caída desde máximos y halving.

Es una lectura informativa, no una estrategia probada: las zonas son las habituales en el análisis de bitcoin y las
estadísticas de rentabilidad posterior usan días solapados de muy pocos ciclos (desde 2014), así que solo orientan.
"""

from __future__ import annotations

import logging

import pandas as pd

from src.core.errors import MarketDataError
from src.market.service import MarketDataService
from src.models import BitcoinChart, BitcoinCycleResult, BitcoinZoneStat
from src.quant.trend import round_or_none

logger = logging.getLogger(__name__)

TICKER = "BTC-USD"
TICKER_EUR = "BTC-EUR"
HALVINGS = ["2012-11-28", "2016-07-09", "2020-05-11", "2024-04-20"]
NEXT_HALVING = "2028-04 (estimado)"
FORWARD_DAYS = {"3m": 91, "12m": 365}
MAYER_ZONES = [(0.0, 0.8, "< 0,8 · muy barato"), (0.8, 1.0, "0,8-1,0 · barato"), (1.0, 1.5, "1,0-1,5 · neutral"),
               (1.5, 2.4, "1,5-2,4 · caro"), (2.4, 99.0, "> 2,4 · euforia")]
DRAWDOWN_ZONES = [(-100.0, -70.0, "más de −70 %"), (-70.0, -50.0, "−70 % a −50 %"), (-50.0, -30.0, "−50 % a −30 %"),
                  (-30.0, -15.0, "−30 % a −15 %"), (-15.0, 0.01, "menos de −15 %")]
HALVING_ZONES = [(0, 365, "año 1 tras el halving"), (365, 730, "año 2"), (730, 1095, "año 3"), (1095, 1700, "año 4")]
CHART_WEEKS = 52 * 6


def _usd(value: float) -> str:
    return f"{value:,.0f}".replace(",", " ") + " $"


def valuation_zone(mayer: float, price_to_200w: float | None) -> str:
    if mayer < 1.0 or (price_to_200w is not None and price_to_200w < 1.2):
        return "barato"
    if mayer < 1.5:
        return "neutral"
    return "caro" if mayer < 2.4 else "euforia"


VERDICTS = {
    ("barato", "alcista"): ("acumular", "Buen momento para acumular"),
    ("barato", "bajista"): ("acumular_poco_a_poco", "Acumular poco a poco, en tramos"),
    ("neutral", "alcista"): ("mantener", "Mantener y seguir con aportaciones periódicas"),
    ("neutral", "bajista"): ("esperar", "Mantener sin ampliar; esperar mejor precio o giro de tendencia"),
    ("caro", "alcista"): ("no_ampliar", "Mantener, no ampliar"),
    ("caro", "bajista"): ("no_ampliar", "Mantener, no ampliar"),
    ("euforia", "alcista"): ("vender_parcial", "Recoger beneficios parcialmente"),
    ("euforia", "bajista"): ("vender_parcial", "Recoger beneficios parcialmente"),
}


def weekly_rsi(weekly: pd.Series, window: int = 14) -> float | None:
    diff = weekly.diff()
    up = diff.clip(lower=0).ewm(alpha=1 / window, adjust=False).mean()
    down = (-diff.clip(upper=0)).ewm(alpha=1 / window, adjust=False).mean()
    if len(weekly) <= window or down.iloc[-1] == 0:
        return None
    return float(100 - 100 / (1 + up.iloc[-1] / down.iloc[-1]))


def days_since_halving(day: pd.Timestamp) -> int | None:
    past = [pd.Timestamp(h) for h in HALVINGS if pd.Timestamp(h) <= day]
    return (day - past[-1]).days if past else None


def zone_stats(metric: pd.Series, close: pd.Series, zones: list[tuple[float, float, str]], current: float | None) -> list[BitcoinZoneStat]:
    """Mediana de la rentabilidad a 3 y 12 meses de los días en cada zona (solo días con 12 meses de futuro)."""
    by_date = close.index.searchsorted
    fwd = {}
    for key, days in FORWARD_DAYS.items():
        target = close.index + pd.Timedelta(days=days)
        pos = by_date(target)
        values = [close.iloc[p] / c - 1 if p < len(close) else None for p, c in zip(pos, close)]
        fwd[key] = pd.Series(values, index=close.index, dtype="float64") * 100
    frame = pd.DataFrame({"m": metric, **fwd}).dropna()
    out = []
    for lo, hi, label in zones:
        sub = frame[(frame["m"] >= lo) & (frame["m"] < hi)]
        n = len(sub)
        out.append(BitcoinZoneStat(
            label=label, current=current is not None and lo <= current < hi, days=n,
            median_3m_pct=round_or_none(sub["3m"].median(), 1) if n else None,
            median_12m_pct=round_or_none(sub["12m"].median(), 1) if n else None,
            up_share_12m_pct=round_or_none((sub["12m"] > 0).mean() * 100, 0) if n else None,
            worst_12m_pct=round_or_none(sub["12m"].min(), 1) if n else None,
        ))
    return out


def evaluate(close: pd.Series, price_eur: float | None = None) -> BitcoinCycleResult:
    close = close.dropna().astype("float64")
    close.index = pd.DatetimeIndex(close.index).tz_localize(None).normalize()
    if len(close) < 200 * 7:
        return BitcoinCycleResult(error=f"Historia insuficiente: {len(close)} sesiones (hacen falta 200 semanas)")
    sma200d = close.rolling(200).mean()
    weekly = close.resample("W-SUN").last().dropna()
    sma200w_weekly = weekly.rolling(200).mean()
    sma50w_weekly = weekly.rolling(50).mean()
    sma200w = sma200w_weekly.reindex(close.index, method="ffill")
    mayer = close / sma200d
    ath = close.cummax()
    drawdown = (close / ath - 1) * 100
    since_halving = pd.Series([days_since_halving(d) for d in close.index], index=close.index, dtype="float64")

    last = close.index[-1]
    price, m, p200w = float(close.iloc[-1]), float(mayer.iloc[-1]), float(close.iloc[-1] / sma200w.iloc[-1])
    sma50w_now, sma50w_prev = float(sma50w_weekly.iloc[-1]), float(sma50w_weekly.iloc[-5])
    rising = sma50w_now > sma50w_prev
    trend = "alcista" if price > sma50w_now and rising else "bajista"
    zone = valuation_zone(m, p200w)
    kind, verdict = VERDICTS[(zone, trend)]
    dd = float(drawdown.iloc[-1])
    days_h = days_since_halving(last)
    below = (close < sma200w).loc[sma200w.notna()]

    explanation = [
        f"Múltiplo de Mayer {m:.2f} (precio / SMA 200 días): {'por debajo de 1, zona históricamente barata' if m < 1 else 'por encima de 1'}"
        f"{'; por encima de 2,4 ha marcado techos de ciclo' if m >= 2.4 else ''}.",
        f"Precio a {p200w:.2f} veces la SMA 200 semanas ({_usd(sma200w.iloc[-1])}): "
        + ("por debajo, algo que solo ha pasado en los suelos de los mercados bajistas" if p200w < 1 else
           "cerca de la media que ha hecho de suelo en cada ciclo" if p200w < 1.2 else "lejos del suelo histórico") + ".",
        f"Caída del {-dd:.0f} % desde el máximo de {_usd(ath.iloc[-1])} ({ath.idxmax():%Y-%m-%d}).",
        f"Tendencia semanal {trend}: precio {'sobre' if price > sma50w_now else 'bajo'} la SMA 50 semanas ({_usd(sma50w_now)}), "
        f"que {'sube' if rising else 'baja'}.",
    ]
    if days_h is not None:
        explanation.append(f"Día {days_h} tras el halving de {HALVINGS[-1]}: en los ciclos anteriores el techo llegó entre los días "
                           f"~370 y ~550 y el suelo hacia los días 900-1 000.")
    explanation.append({
        "acumular": "Barato y con la tendencia a favor: históricamente la mejor combinación para comprar.",
        "acumular_poco_a_poco": "Barato pero todavía cayendo: comprar en varios tramos (p. ej. mensuales) en vez de todo de golpe, "
                                "porque el suelo puede tardar meses y bajar más.",
        "mantener": "Ni caro ni barato con tendencia alcista: mantener y seguir aportando de forma periódica.",
        "esperar": "Sin ventaja clara por precio y con tendencia bajista: no hay prisa por comprar.",
        "no_ampliar": "Caro respecto a sus medias: no conviene ampliar; mantener lo que se tenga.",
        "vender_parcial": "Euforia: en los techos de ciclo anteriores el múltiplo de Mayer superó 2,4; vender una parte limita la caída posterior.",
    }[kind])

    start = max(0, len(weekly) - CHART_WEEKS)
    week_idx = weekly.index[start:]
    chart = BitcoinChart(
        dates=[d.strftime("%Y-%m-%d") for d in week_idx],
        close=[round(float(v), 2) for v in weekly.iloc[start:]],
        sma200d=[round_or_none(v, 2) for v in sma200d.reindex(week_idx, method="ffill")],
        sma200w=[round_or_none(v, 2) for v in sma200w_weekly.iloc[start:]],
    )
    return BitcoinCycleResult(
        ticker=TICKER, last_date=last.strftime("%Y-%m-%d"), price_usd=round(price, 2), price_eur=round_or_none(price_eur, 2),
        sma200d=round(float(sma200d.iloc[-1]), 2), sma200w=round(float(sma200w.iloc[-1]), 2), sma50w=round(sma50w_now, 2),
        sma50w_rising=rising, mayer=round(m, 2), price_to_200w=round(p200w, 2), ath=round(float(ath.iloc[-1]), 2),
        ath_date=ath.idxmax().strftime("%Y-%m-%d"), drawdown_pct=round(dd, 1), rsi_weekly=round_or_none(weekly_rsi(weekly), 1),
        halving_date=HALVINGS[-1], days_since_halving=days_h, next_halving=NEXT_HALVING,
        share_days_below_200w_pct=round(float(below.mean() * 100), 1) if len(below) else None,
        valuation_zone=zone, trend=trend, verdict=verdict, verdict_kind=kind, explanation=explanation,  # type: ignore[arg-type]
        mayer_zones=zone_stats(mayer, close, MAYER_ZONES, m),
        drawdown_zones=zone_stats(drawdown, close, DRAWDOWN_ZONES, dd),
        halving_zones=zone_stats(since_halving, close, HALVING_ZONES, days_h),
        since=close.index[0].strftime("%Y-%m-%d"), chart=chart,
    )


def build_bitcoin_cycle(service: MarketDataService) -> BitcoinCycleResult:
    """Nunca lanza: los fallos quedan en `error`."""
    try:
        close = service.get_ohlc(TICKER, "max").ohlc["close"]
    except MarketDataError as exc:
        logger.error("Sin histórico de %s: %s", TICKER, exc)
        return BitcoinCycleResult(error=str(exc))
    price_eur = None
    try:
        price_eur = float(service.get_ohlc(TICKER_EUR, "1mo").ohlc["close"].dropna().iloc[-1])
    except (MarketDataError, IndexError) as exc:
        logger.warning("Sin precio de %s: %s", TICKER_EUR, exc)
    try:
        return evaluate(close, price_eur)
    except Exception as exc:  # un cálculo inesperado no debe tumbar la web
        logger.exception("Error calculando el ciclo de bitcoin")
        return BitcoinCycleResult(error=f"Error interno: {exc}")
