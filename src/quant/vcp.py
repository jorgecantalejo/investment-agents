"""Patrón de contracción de volatilidad (VCP, Mark Minervini) sobre velas diarias. Cálculos puros, sin red.

Dos pasos por acción:
  1 TREND TEMPLATE  cierre > SMA50 > SMA150 > SMA200 · SMA200 subiendo frente a hace `sma_long_slope_days` sesiones ·
                    cierre ≥ mínimo de 52 semanas × (1 + min_above_low_pct) · cierre ≥ máximo de 52 semanas × (1 − max_below_high_pct) ·
                    fuerza relativa (percentil dentro de su mercado, se calcula fuera: necesita todo el universo) ≥ rs_min_percentile
  2 VCP             base = desde el máximo de las últimas `base_max_sessions` sesiones (al menos `base_min_sessions` antes del final).
                    Dentro de la base, cada contracción va de un máximo de giro al mínimo siguiente. Se exigen al menos
                    `min_contractions` contracciones seguidas, cada una como mucho `contraction_ratio_max` veces la anterior, la primera ≤ max_first_depth_pct y la
                    última ≤ max_last_depth_pct, y (opcional) menos volumen medio en la última contracción que en la primera.
                    Pivote = máximo desde el inicio de la última contracción; stop = mínimo de la última contracción.

Detectar un VCP con un algoritmo es aproximado (es un patrón visual): el resultado son candidatos para revisar en el gráfico.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

STATUSES = ("ruptura", "cerca_pivote", "en_formacion", "extendida", "sin_patron", "fuera_tendencia", "iliquida", "sin_datos")


@dataclass(frozen=True)
class VcpParams:
    sma_short: int = 50
    sma_mid: int = 150
    sma_long: int = 200
    sma_long_slope_days: int = 22
    min_above_low_pct: float = 30.0
    max_below_high_pct: float = 25.0
    rs_min_percentile: float = 70.0
    min_avg_turnover: float = 5_000_000.0
    swing_window: int = 5
    base_min_sessions: int = 20
    base_max_sessions: int = 130
    min_contractions: int = 2
    max_contractions: int = 6
    min_depth_pct: float = 2.0
    contraction_ratio_max: float = 0.9
    max_first_depth_pct: float = 35.0
    max_last_depth_pct: float = 10.0
    require_volume_dryup: bool = True
    near_pivot_pct: float = 5.0
    max_extended_pct: float = 5.0
    breakout_lookback: int = 5
    breakout_volume_ratio: float = 1.4
    vol_short: int = 10
    vol_long: int = 50


@dataclass
class Contraction:
    start: pd.Timestamp  # máximo de giro donde empieza
    end: pd.Timestamp  # mínimo de la contracción
    high: float
    low: float
    avg_volume: float

    @property
    def depth_pct(self) -> float:
        return (1 - self.low / self.high) * 100


@dataclass
class TrendTemplate:
    close: float
    sma_short: float
    sma_mid: float
    sma_long: float
    sma_long_prev: float
    low_52w: float
    high_52w: float
    rs_score: float  # rentabilidad ponderada (40% último trimestre, 20% cada uno de los tres anteriores)
    avg_turnover: float  # precio × volumen medio de `vol_long` sesiones, en la divisa de cotización
    rs_percentile: float | None = None

    @property
    def above_low_pct(self) -> float:
        return (self.close / self.low_52w - 1) * 100

    @property
    def below_high_pct(self) -> float:
        return (1 - self.close / self.high_52w) * 100

    def failures(self, p: VcpParams) -> list[str]:
        """Criterios del Trend Template que no se cumplen (vacío = lo supera)."""
        out = []
        if not self.close > self.sma_short > self.sma_mid > self.sma_long:
            out.append(f"medias desordenadas (cierre > SMA{p.sma_short} > SMA{p.sma_mid} > SMA{p.sma_long})")
        if not self.sma_long > self.sma_long_prev:
            out.append(f"SMA{p.sma_long} no sube en {p.sma_long_slope_days} sesiones")
        if self.above_low_pct < p.min_above_low_pct:
            out.append(f"solo +{self.above_low_pct:.0f}% sobre el mínimo de 52 semanas (< {p.min_above_low_pct:g}%)")
        if self.below_high_pct > p.max_below_high_pct:
            out.append(f"−{self.below_high_pct:.0f}% bajo el máximo de 52 semanas (> {p.max_below_high_pct:g}%)")
        if self.rs_percentile is None:
            out.append("sin fuerza relativa")
        elif self.rs_percentile < p.rs_min_percentile:
            out.append(f"fuerza relativa P{self.rs_percentile:.0f} (< P{p.rs_min_percentile:g})")
        return out


@dataclass
class VcpPattern:
    contractions: list[Contraction]
    base_start: pd.Timestamp
    base_sessions: int
    pivot: float
    stop: float
    volume_dryup: bool  # volumen medio de la última contracción < el de la primera

    @property
    def depths(self) -> list[float]:
        return [c.depth_pct for c in self.contractions]

    @property
    def risk_pct(self) -> float:
        return (1 - self.stop / self.pivot) * 100


@dataclass
class VcpReading:
    status: str
    trend: TrendTemplate | None = None
    pattern: VcpPattern | None = None
    reasons: list[str] = field(default_factory=list)
    breakout_date: pd.Timestamp | None = None
    breakout_volume_ratio: float | None = None
    pivot_distance_pct: float | None = None  # cierre frente al pivote (negativo = por debajo)
    volume_ratio: float | None = None  # volumen medio de `vol_short` / `vol_long` sesiones
    last_volume: float | None = None  # volumen de la última sesión
    avg_volume: float | None = None  # volumen medio de `vol_long` sesiones: referencia del volumen de ruptura
    breakout_volume: float | None = None  # volumen del día de la ruptura
    heavy_down_days: list[tuple[pd.Timestamp, float]] = field(default_factory=list)  # bajadas con volumen alto tras romper (día, × media)


def rs_score(close: pd.Series) -> float | None:
    """Rentabilidad ponderada a 3, 6, 9 y 12 meses (estilo IBD); None si falta un año de historia."""
    if len(close) < 253:
        return None
    last = close.iloc[-1]
    r = [last / close.iloc[-1 - n] - 1 for n in (63, 126, 189, 252)]
    return float(0.4 * r[0] + 0.2 * r[1] + 0.2 * r[2] + 0.2 * r[3])


def trend_template(ohlcv: pd.DataFrame, p: VcpParams) -> TrendTemplate | None:
    """Lectura del Trend Template en la última sesión; None si falta historia (≥ un año y la SMA larga con su pendiente)."""
    close = ohlcv["close"]
    score = rs_score(close)
    if score is None or len(close) < p.sma_long + p.sma_long_slope_days:
        return None
    sma_long = close.rolling(p.sma_long).mean()
    year = ohlcv.iloc[-252:]
    return TrendTemplate(
        close=float(close.iloc[-1]), sma_short=float(close.iloc[-p.sma_short:].mean()), sma_mid=float(close.iloc[-p.sma_mid:].mean()),
        sma_long=float(sma_long.iloc[-1]), sma_long_prev=float(sma_long.iloc[-1 - p.sma_long_slope_days]),
        low_52w=float(year["low"].min()), high_52w=float(year["high"].max()), rs_score=score,
        avg_turnover=float((close * ohlcv["volume"]).iloc[-p.vol_long:].mean()),
    )


def rs_percentiles(scores: dict[str, float]) -> dict[str, float]:
    """Percentil (0-100) de cada puntuación dentro del grupo: 100 = la más fuerte."""
    if not scores:
        return {}
    ranks = pd.Series(scores).rank(pct=True, method="average")
    return {k: round(float(v) * 100, 1) for k, v in ranks.items()}


def swing_points(high: np.ndarray, low: np.ndarray, k: int) -> list[tuple[int, str]]:
    """Máximos y mínimos de giro alternos: el extremo de una ventana de ±k sesiones (solo confirmados, con k sesiones detrás).

    Si salen dos del mismo tipo seguidos se queda el más extremo.
    """
    n, out = len(high), []
    for i in range(k, n - k):
        for kind, arr, extreme in (("H", high, np.max), ("L", low, np.min)):
            if arr[i] != extreme(arr[i - k:i + k + 1]):
                continue
            if out and out[-1][1] == kind:
                j = out[-1][0]
                if (kind == "H" and arr[i] > arr[j]) or (kind == "L" and arr[i] < arr[j]):
                    out[-1] = (i, kind)
            else:
                out.append((i, kind))
    return out


def contractions_in_base(base: pd.DataFrame, p: VcpParams) -> list[Contraction]:
    """Contracciones de una base que empieza en su máximo (fila 0): de cada máximo de giro al mínimo antes del siguiente.

    Las de menos de `min_depth_pct` se funden con la siguiente (ruido dentro de una contracción mayor). La última puede
    estar en curso: su mínimo es el más bajo desde su máximo hasta el final de la base.
    """
    high, low, volume = base["high"].to_numpy(), base["low"].to_numpy(), base["volume"].to_numpy()
    highs = [0] + [i for i, kind in swing_points(high, low, p.swing_window) if kind == "H" and i > 0]
    pairs = []  # (índice del máximo, índice del mínimo, índice final exclusivo)
    for a, h in enumerate(highs):
        end = highs[a + 1] if a + 1 < len(highs) else len(base)
        if end - h < 2:
            continue
        lo = h + 1 + int(np.argmin(low[h + 1:end]))
        pairs.append([h, lo, end])
    merged: list[list[int]] = []
    for pair in pairs:
        if merged and (1 - low[merged[-1][1]] / high[merged[-1][0]]) * 100 < p.min_depth_pct:
            prev = merged[-1]  # la anterior era ruido: la contracción sigue desde su máximo
            prev[1] = prev[1] if low[prev[1]] <= low[pair[1]] else pair[1]
            prev[2] = pair[2]
            continue
        merged.append(pair)
    out = []
    for h, lo, end in merged:
        if (1 - low[lo] / high[h]) * 100 < p.min_depth_pct:
            continue  # la última, sin retroceso apreciable: el precio sigue en el pivote
        out.append(Contraction(start=base.index[h], end=base.index[lo], high=float(high[h]), low=float(low[lo]),
                               avg_volume=float(volume[h:lo + 1].mean())))
    return out


def decreasing_tail(contractions: list[Contraction], ratio_max: float = 1.0) -> list[Contraction]:
    """El tramo final más largo en el que cada contracción es como mucho `ratio_max` veces la anterior."""
    tail = contractions[-1:]
    for c in reversed(contractions[:-1]):
        if tail[0].depth_pct > c.depth_pct * ratio_max:
            break
        tail.insert(0, c)
    return tail


def find_pattern(ohlcv: pd.DataFrame, p: VcpParams) -> tuple[VcpPattern | None, str]:
    """VCP que termina en la última sesión de `ohlcv`, o None con el motivo."""
    window = ohlcv.iloc[-p.base_max_sessions:]
    start = int(np.argmax(window["high"].to_numpy()))
    sessions = len(window) - start
    if sessions < p.base_min_sessions:
        return None, f"sin base: el máximo es de hace {sessions} sesiones (< {p.base_min_sessions})"
    base = window.iloc[start:]
    found = contractions_in_base(base, p)
    if len(found) < p.min_contractions:
        return None, f"{len(found)} contracción(es) en la base (< {p.min_contractions})"
    tail = decreasing_tail(found, p.contraction_ratio_max)[-p.max_contractions:]
    depths = " → ".join(f"{c.depth_pct:.0f}%" for c in found)
    if len(tail) < p.min_contractions:
        return None, f"contracciones que no se estrechan ({depths})"
    if tail[0].depth_pct > p.max_first_depth_pct:
        return None, f"primera contracción del {tail[0].depth_pct:.0f}% (> {p.max_first_depth_pct:g}%)"
    if tail[-1].depth_pct > p.max_last_depth_pct:
        return None, f"última contracción del {tail[-1].depth_pct:.0f}% (> {p.max_last_depth_pct:g}%): aún no está tensa"
    dryup = tail[-1].avg_volume < tail[0].avg_volume
    if p.require_volume_dryup and not dryup:
        return None, "el volumen no se seca: la última contracción tiene más volumen que la primera"
    pivot = float(base.loc[tail[-1].start:, "high"].max())
    return VcpPattern(contractions=tail, base_start=base.index[0], base_sessions=sessions, pivot=pivot, stop=tail[-1].low,
                      volume_dryup=dryup), ""


def classify(ohlcv: pd.DataFrame, trend: TrendTemplate, p: VcpParams) -> VcpReading:
    """Estado de una acción que ya tiene su percentil de fuerza relativa."""
    vol = ohlcv["volume"]
    reading = VcpReading(status="fuera_tendencia", trend=trend,
                         volume_ratio=round(float(vol.iloc[-p.vol_short:].mean() / vol.iloc[-p.vol_long:].mean()), 2),
                         last_volume=float(vol.iloc[-1]), avg_volume=float(vol.iloc[-p.vol_long:].mean()))
    if trend.avg_turnover < p.min_avg_turnover:
        reading.status, reading.reasons = "iliquida", [f"negociación media de {trend.avg_turnover / 1e6:.1f} M al día (< {p.min_avg_turnover / 1e6:g} M)"]
        return reading
    failures = trend.failures(p)
    if failures:
        reading.reasons = failures
        return reading
    close = float(ohlcv["close"].iloc[-1])
    # ¿Ha roto hace poco? Se busca el patrón tal y como estaba antes, empezando por el más antiguo: tras la ruptura el
    # pivote del patrón actual incluiría los máximos de la propia ruptura.
    avg_vol = vol.rolling(p.vol_long).mean().shift(1)
    for back in range(p.breakout_lookback, 0, -1):
        earlier, _ = find_pattern(ohlcv.iloc[:-back], p)
        if earlier is None:
            continue
        after = ohlcv.iloc[-back:]
        crossed = after.index[after["close"] > earlier.pivot]
        if len(crossed) == 0:
            continue
        day = crossed[0]
        reading.pattern = earlier
        reading.pivot_distance_pct = round((close / earlier.pivot - 1) * 100, 2)
        reading.breakout_date, reading.breakout_volume = day, float(vol.loc[day])
        reading.breakout_volume_ratio = round(float(vol.loc[day] / avg_vol.loc[day]), 2) if avg_vol.loc[day] > 0 else None
        # Posible venta institucional: sesiones de bajada con volumen de ruptura después del día de la ruptura
        closes = ohlcv["close"]
        for d in ohlcv.index[ohlcv.index > day]:
            ratio = vol.loc[d] / avg_vol.loc[d] if avg_vol.loc[d] > 0 else 0.0
            if closes.loc[d] < closes.shift(1).loc[d] and ratio >= p.breakout_volume_ratio:
                reading.heavy_down_days.append((d, round(float(ratio), 2)))
        if reading.pivot_distance_pct > p.max_extended_pct:
            reading.status = "extendida"
            reading.reasons = [f"rompió el {day:%Y-%m-%d} y ya está un {reading.pivot_distance_pct:.1f}% sobre el pivote"]
        elif close < earlier.pivot:
            reading.status = "sin_patron"
            reading.reasons = [f"ruptura fallida: rompió el {day:%Y-%m-%d} y ha vuelto bajo el pivote"]
        else:
            reading.status = "ruptura"
        return reading
    pattern, why = find_pattern(ohlcv, p)
    if pattern is None:
        reading.status, reading.reasons = "sin_patron", [why]
        return reading
    reading.pattern = pattern
    reading.pivot_distance_pct = round((close / pattern.pivot - 1) * 100, 2)
    reading.status = "cerca_pivote" if reading.pivot_distance_pct >= -p.near_pivot_pct else "en_formacion"
    return reading
