"""Construye el `VcpScreenResult`: universo en CSV, velas por lotes, Trend Template, fuerza relativa por mercado y VCP."""

from __future__ import annotations

import csv
import logging
from dataclasses import dataclass
from datetime import datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from src.config.models import VcpMarketConfig, VcpScreenConfig
from src.core.errors import MarketDataError
from src.market.service import MarketDataService
from src.models import VcpCandidate, VcpChart, VcpContraction, VcpScreenResult, VcpSituation
from src.quant.trend import round_or_none
from src.quant.trend_snapshot import drop_incomplete_bar
from src.quant.vcp import STATUSES, VcpParams, VcpReading, classify, rs_percentiles, trend_template

logger = logging.getLogger(__name__)

UNIVERSE_COLUMNS = ("ticker", "nombre", "mercado", "sector", "indices")
CHART_STATUSES = ("ruptura", "cerca_pivote", "en_formacion", "extendida")
FILE_PREFIX = "vcp_"


def params_from_config(cfg: VcpScreenConfig) -> VcpParams:
    fields = VcpParams.__dataclass_fields__
    return VcpParams(**{k: v for k, v in cfg.model_dump().items() if k in fields})


def load_universe(path: Path) -> list[dict[str, str]]:
    """Filas del CSV del universo (sin duplicados). Lanza ValueError si falta una columna o está vacío."""
    with path.open(encoding="utf-8", newline="") as fh:
        reader = csv.DictReader(fh)
        missing = [c for c in ("ticker", "mercado") if c not in (reader.fieldnames or [])]
        if missing:
            raise ValueError(f"{path.name}: faltan las columnas {missing}")
        rows, seen = [], set()
        for row in reader:
            ticker = (row.get("ticker") or "").strip()
            if ticker and ticker not in seen:
                seen.add(ticker)
                rows.append({c: (row.get(c) or "").strip() for c in UNIVERSE_COLUMNS})
    if not rows:
        raise ValueError(f"{path.name} no tiene ningún ticker")
    return rows


@dataclass
class _Session:
    """Para `drop_incomplete_bar`: solo necesita el huso y la hora de cierre."""

    exchange_tz: str
    session_close: str


def _sort_key(row: VcpCandidate) -> tuple:
    distance = row.pivot_distance_pct if row.pivot_distance_pct is not None else -999.0
    return STATUSES.index(row.status), -distance if row.status in CHART_STATUSES else 0, -(row.rs_percentile or -1)


def _chart(ohlcv: pd.DataFrame, cfg: VcpScreenConfig) -> VcpChart:
    sma = ohlcv["close"].rolling(cfg.sma_short).mean()
    tail = ohlcv.iloc[-cfg.chart_sessions:]
    return VcpChart(dates=[d.strftime("%Y-%m-%d") for d in tail.index], close=[round(float(v), 4) for v in tail["close"]],
                    high=[round(float(v), 4) for v in tail["high"]], low=[round(float(v), 4) for v in tail["low"]],
                    sma_short=[round_or_none(v, 4) for v in sma.loc[tail.index]])


def _n(value: float) -> str:
    return f"{value:g}".replace(".", ",")


def _pct(value: float) -> str:
    return f"{value:+.1f} %".replace(".", ",").replace("-", "−")


def max_entry(row: VcpCandidate, cfg: VcpScreenConfig) -> float | None:
    """Precio máximo de compra: como mucho un `max_extended_pct` sobre el pivote y con el stop a ≤ `max_entry_risk_pct`.
    None si ni comprando en el pivote el stop queda dentro de ese riesgo."""
    if row.pivot is None or row.stop is None:
        return None
    by_risk = row.stop / (1 - cfg.max_entry_risk_pct / 100)
    return None if by_risk < row.pivot else round(min(row.pivot * (1 + cfg.max_extended_pct / 100), by_risk), 2)


def _price(row: VcpCandidate, value: float) -> str:
    return f"{value:,.2f}".replace(",", " ").replace(".", ",") + " " + {"USD": "$", "EUR": "€"}.get(row.currency, row.currency)


def situation(row: VcpCandidate, cfg: VcpScreenConfig) -> VcpSituation | None:
    """Qué hacer, cuándo y por qué según el estado; None si no es candidata ni está en vigilancia."""
    if row.pivot is None or row.pivot_distance_pct is None:
        return None
    dist, mult, risk_max = _pct(row.pivot_distance_pct), _n(cfg.breakout_volume_ratio), _n(cfg.max_entry_risk_pct)
    stop = f"Stop en el mínimo de la última contracción, un {_n(row.risk_pct)} % bajo el pivote." if row.risk_pct else ""
    depths = " → ".join(f"{c.depth_pct:.0f} %" for c in row.contractions)
    limit = f"orden limitada a {_price(row, row.max_entry)} como máximo" if row.max_entry else ""
    too_wide = f"el stop queda a −{_n(row.risk_pct)} % incluso desde el pivote (más del {risk_max} % aceptable)"
    if row.status == "ruptura":
        ratio = row.breakout_volume_ratio
        if ratio is not None and ratio >= cfg.breakout_volume_ratio:
            broke = f"Rompió el pivote el {row.breakout_date} con {_n(ratio)}× el volumen medio"
            heavy = f"después bajó con volumen alto el {', '.join(row.heavy_down_days)}: posible venta institucional" if row.heavy_down_days else ""
            if row.max_entry is None:  # ni comprando en el pivote el riesgo sería aceptable
                return VcpSituation(what="No entrar.", when="Esperar a que forme una base nueva con un stop más cercano.",
                                    why=f"{broke}, pero {too_wide}" + (f"; {heavy}" if heavy else "") + ".")
            warnings = [w for w in (
                f"desde el cierre actual el stop queda a −{_n(row.entry_risk_pct)} % (más del {risk_max} % aceptable)"
                if row.close > row.max_entry else "", heavy) if w]
            if warnings:
                return VcpSituation(
                    what="Esperar un retroceso al pivote.",
                    when=f"Si retrocede hacia el pivote y aguanta sobre él, con {limit}; si cierra bajo el pivote, descartarla.",
                    why=f"{broke}, pero " + " y ".join(warnings) + ".")
            return VcpSituation(
                what="Entrada posible.",
                when=f"En la próxima sesión, con {limit} (hoy {dist} sobre el pivote).",
                why=f"{broke}: hay demanda real. Stop en el mínimo de la última contracción: −{_n(row.entry_risk_pct)} % desde el cierre "
                    f"(−{_n(row.risk_pct)} % desde el pivote).")
        vol = f"solo {_n(ratio)}×" if ratio is not None else "sin dato de"
        return VcpSituation(
            what="Esperar: no comprar todavía.",
            when=f"Solo si otra sesión cierra sobre el pivote con volumen ≥ objetivo ({mult}× la media)" + (f", con {limit}" if limit else "")
                 + "; si cierra bajo el pivote, descartarla.",
            why=f"Rompió el {row.breakout_date} con {vol} el volumen medio: sin respaldo, estas rupturas suelen fallar.")
    if row.status == "cerca_pivote" and row.max_entry is None:
        return VcpSituation(what="Vigilar, sin entrada por ahora.",
                            when=f"Solo si forma un punto de compra más tenso, con el stop a ≤ {risk_max} % del pivote.",
                            why=f"Base {depths}, pero {too_wide}.")
    if row.status == "cerca_pivote":
        dry = ", con el volumen seco" if row.volume_dryup else ""
        return VcpSituation(
            what="Vigilar y tener la orden preparada.",
            when=f"El día que cierre por encima del pivote (hoy a {dist}) con volumen ≥ objetivo ({mult}× la media), en la última hora de la sesión, con {limit}.",
            why=f"Base tensa ({depths}){dry}: solo falta la ruptura con volumen que confirme la demanda. {stop}".strip())
    if row.status == "en_formacion":
        return VcpSituation(what="Solo vigilar.", when=f"Cuando se acerque a menos de un {_n(cfg.near_pivot_pct)} % del pivote.",
                            why=f"Patrón válido, pero aún lejos del pivote ({dist}).")
    if row.status == "extendida":
        return VcpSituation(what="No perseguirla.", when="Esperar a que forme una base nueva.",
                            why=f"Ya está {dist} sobre el pivote: el stop quedaría demasiado lejos de la entrada.")
    return None


def _row(meta: dict[str, str], reading: VcpReading, ohlcv: pd.DataFrame, stale: bool, cfg: VcpScreenConfig) -> VcpCandidate:
    t, pat = reading.trend, reading.pattern
    row = VcpCandidate(
        ticker=meta["ticker"], name=meta["nombre"], market=meta["mercado"], sector=meta["sector"], indices=meta["indices"],
        status=reading.status, reasons=reading.reasons, last_date=ohlcv.index[-1].strftime("%Y-%m-%d"),
        close=round(float(ohlcv["close"].iloc[-1]), 4), volume_ratio=reading.volume_ratio, stale_cache=stale,
        last_volume=round_or_none(reading.last_volume, 0), avg_volume=round_or_none(reading.avg_volume, 0),
        volume_target=round_or_none(reading.avg_volume * cfg.breakout_volume_ratio if reading.avg_volume else None, 0),
        breakout_volume=round_or_none(reading.breakout_volume, 0),
    )
    if t is not None:
        row.rs_percentile = t.rs_percentile
        row.above_low_pct, row.below_high_pct = round(t.above_low_pct, 1), round(t.below_high_pct, 1)
        row.avg_turnover_m = round(t.avg_turnover / 1e6, 1)
    if pat is not None:
        row.contractions = [VcpContraction(start=c.start.strftime("%Y-%m-%d"), end=c.end.strftime("%Y-%m-%d"), high=round(c.high, 4),
                                           low=round(c.low, 4), depth_pct=round(c.depth_pct, 1)) for c in pat.contractions]
        row.base_start, row.base_sessions = pat.base_start.strftime("%Y-%m-%d"), pat.base_sessions
        row.pivot, row.stop, row.risk_pct = round(pat.pivot, 4), round(pat.stop, 4), round(pat.risk_pct, 1)
        row.entry_risk_pct = round((1 - pat.stop / row.close) * 100, 1)
        row.pivot_distance_pct, row.volume_dryup = reading.pivot_distance_pct, pat.volume_dryup
    if reading.breakout_date is not None:
        row.breakout_date, row.breakout_volume_ratio = reading.breakout_date.strftime("%Y-%m-%d"), reading.breakout_volume_ratio
        row.heavy_down_days = [f"{d:%Y-%m-%d} ({_n(r)}×)" for d, r in reading.heavy_down_days]
    if reading.status in CHART_STATUSES:
        row.chart = _chart(ohlcv, cfg)
    return row


def build_vcp_screen(cfg: VcpScreenConfig, service: MarketDataService, project_root: Path, tickers: list[str] | None = None,
                     now: datetime | None = None, intraday: bool = False) -> VcpScreenResult:
    """Screening completo (o solo de `tickers`, para pruebas). Nunca lanza: los fallos quedan en `error` o en cada fila.

    `intraday`: con la sesión abierta conserva la vela de hoy (precio en directo) y estima su volumen del día completo
    (ver `projected_volume`); es para las alertas, no se guarda."""
    now = now or datetime.now()
    path = (project_root / cfg.universe) if not Path(cfg.universe).is_absolute() else Path(cfg.universe)
    base = VcpScreenResult(name=cfg.name, generated_at=now.isoformat(timespec="seconds"), universe=cfg.universe,
                           provider=service.prices.name, period=cfg.history_period,
                           params=cfg.model_dump(exclude={"name", "enabled", "universe", "markets"}))
    try:
        universe = load_universe(path)
    except (OSError, ValueError) as exc:
        return base.model_copy(update={"error": f"Universo no válido: {exc}"})
    if tickers:
        wanted = {t.upper() for t in tickers}
        universe = [u for u in universe if u["ticker"].upper() in wanted]
        unknown = wanted - {u["ticker"].upper() for u in universe}
        if unknown:
            logger.warning("No están en el universo y se ignoran: %s", ", ".join(sorted(unknown)))
        base.params["partial"] = True  # prueba con pocos tickers: la web no la usa y la fuerza relativa no es comparable
    base.universe_size = len(universe)
    unknown_markets = sorted({u["mercado"] for u in universe} - set(cfg.markets))
    if unknown_markets:
        return base.model_copy(update={"error": f"Mercados sin horario en la config (vcp_screen.markets): {unknown_markets}"})
    try:
        data, errors = service.get_ohlcv_many([u["ticker"] for u in universe], cfg.history_period)
    except MarketDataError as exc:
        return base.model_copy(update={"error": str(exc)})
    try:
        result = _evaluate(base, cfg, universe, data, errors, intraday)
    except Exception as exc:  # un cálculo inesperado no debe tumbar la web
        logger.exception("Error calculando el screening VCP")
        return base.model_copy(update={"error": f"Error interno: {exc}"})
    return _with_eur_rates(result, service, {m.currency for m in cfg.markets.values()} - {"EUR"})


def _with_eur_rates(result: VcpScreenResult, service: MarketDataService, currencies: set[str]) -> VcpScreenResult:
    """Último cierre de EUR/divisa para dar la orientación en euros. Si falla, la web solo muestra la divisa local."""
    rates, dates = {}, []
    for ccy in sorted(currencies):
        try:
            close = service.get_close(f"EUR{ccy}=X").close.dropna()  # p. ej. EURUSD=X = USD por 1 EUR
        except MarketDataError as exc:
            logger.warning("Sin cambio EUR/%s: la web no dará la orientación en euros (%s)", ccy, exc)
            continue
        if len(close):
            rates[ccy] = round(float(close.iloc[-1]), 5)
            dates.append(close.index[-1].strftime("%Y-%m-%d"))
    return result.model_copy(update={"eur_rates": rates, "eur_rates_date": min(dates) if dates else None})


# Volumen acumulado típico (fracción del día) según la fracción de sesión transcurrida: curva en U, con la subasta de cierre
VOLUME_CURVE = [(0.0, 0.0), (0.05, 0.10), (0.25, 0.32), (0.5, 0.52), (0.75, 0.70), (0.9, 0.82), (1.0, 1.0)]


def session_fraction(market: VcpMarketConfig, now: datetime) -> float | None:
    """Fracción de la sesión de hoy transcurrida (0-1), o None si el mercado no está abierto."""
    local = now.astimezone(ZoneInfo(market.exchange_tz))
    start, end = (datetime.combine(local.date(), time.fromisoformat(t), local.tzinfo) for t in (market.session_open, market.market_close))
    if local.weekday() >= 5 or not start <= local < end:
        return None
    return (local - start) / (end - start)


def projected_volume(volume: float, fraction: float) -> float:
    """Volumen estimado del día completo a partir del acumulado hasta `fraction` de la sesión."""
    for (x0, y0), (x1, y1) in zip(VOLUME_CURVE, VOLUME_CURVE[1:]):
        if fraction <= x1:
            done = y0 + (y1 - y0) * (fraction - x0) / (x1 - x0)
            return volume / max(done, 0.05)
    return volume


def _evaluate(base: VcpScreenResult, cfg: VcpScreenConfig, universe: list[dict[str, str]], data: dict, errors: dict[str, str],
              intraday: bool = False) -> VcpScreenResult:
    p = params_from_config(cfg)
    rows: list[VcpCandidate] = []
    ready = []  # (meta, velas, caché caducada, trend template)
    for meta in universe:
        ticker = meta["ticker"]
        if ticker not in data:
            rows.append(VcpCandidate(ticker=ticker, name=meta["nombre"], market=meta["mercado"], sector=meta["sector"],
                                     indices=meta["indices"], status="sin_datos", reasons=[errors.get(ticker, "sin datos")]))
            continue
        market = cfg.markets[meta["mercado"]]
        now_local = datetime.now(ZoneInfo(market.exchange_tz))
        fraction = session_fraction(market, now_local) if intraday else None
        if fraction is not None and len(data[ticker].ohlc) and data[ticker].ohlc.index[-1].date() == now_local.date():
            ohlcv = data[ticker].ohlc.copy()
            ohlcv.iloc[-1, ohlcv.columns.get_loc("volume")] = projected_volume(float(ohlcv["volume"].iloc[-1]), fraction)
        else:
            ohlcv, _ = drop_incomplete_bar(data[ticker].ohlc, _Session(market.exchange_tz, market.session_close),  # type: ignore[arg-type]
                                           now_local)
        trend = trend_template(ohlcv, p) if len(ohlcv) else None
        if trend is None:
            rows.append(VcpCandidate(ticker=ticker, name=meta["nombre"], market=meta["mercado"], sector=meta["sector"],
                                     indices=meta["indices"], status="sin_datos", stale_cache=data[ticker].from_stale_cache,
                                     reasons=[f"historia insuficiente: {len(ohlcv)} sesiones (se necesitan {max(253, p.sma_long + p.sma_long_slope_days)})"]))
            continue
        ready.append((meta, ohlcv, data[ticker].from_stale_cache, trend))

    for market in {m["mercado"] for m, *_ in ready}:  # fuerza relativa dentro de cada mercado
        group = [(m["ticker"], t) for m, _, _, t in ready if m["mercado"] == market]
        pct = rs_percentiles({tk: t.rs_score for tk, t in group})
        for tk, t in group:
            t.rs_percentile = pct.get(tk)

    for meta, ohlcv, stale, trend in ready:
        rows.append(_row(meta, classify(ohlcv, trend, p), ohlcv, stale, cfg))
    for r in rows:
        r.currency = cfg.markets[r.market].currency
        if r.status in ("ruptura", "cerca_pivote", "en_formacion"):
            r.max_entry = max_entry(r, cfg)
        r.situation = situation(r, cfg)
    rows.sort(key=_sort_key)
    dates: dict[str, str] = {}
    for r in rows:
        if r.last_date and r.last_date > dates.get(r.market, ""):
            dates[r.market] = r.last_date
    counts = {s: sum(r.status == s for r in rows) for s in STATUSES}
    return base.model_copy(update={"rows": rows, "counts": counts, "data_dates": dates})


CSV_COLUMNS = [
    ("fecha_extraccion", lambda r, res: res.generated_at), ("fecha_datos", lambda r, res: r.last_date),
    ("ticker", lambda r, res: r.ticker), ("nombre", lambda r, res: r.name), ("mercado", lambda r, res: r.market),
    ("sector", lambda r, res: r.sector), ("estado", lambda r, res: r.status), ("motivo", lambda r, res: "; ".join(r.reasons)),
    ("divisa", lambda r, res: r.currency), ("cierre", lambda r, res: r.close), ("pivote", lambda r, res: r.pivot),
    ("distancia_pivote_pct", lambda r, res: r.pivot_distance_pct), ("stop", lambda r, res: r.stop),
    ("riesgo_pct", lambda r, res: r.risk_pct),
    ("pivote_eur", lambda r, res: _round(res.in_eur(r.pivot, r.currency))), ("stop_eur", lambda r, res: _round(res.in_eur(r.stop, r.currency))),
    ("contracciones_pct", lambda r, res: " > ".join(f"{c.depth_pct:g}" for c in r.contractions)),
    ("inicio_base", lambda r, res: r.base_start), ("sesiones_base", lambda r, res: r.base_sessions),
    ("volumen_seco", lambda r, res: r.volume_dryup), ("volumen_10_50", lambda r, res: r.volume_ratio),
    ("volumen_ultima_sesion", lambda r, res: r.last_volume), ("volumen_medio_50", lambda r, res: r.avg_volume),
    ("volumen_objetivo_ruptura", lambda r, res: r.volume_target), ("volumen_dia_ruptura", lambda r, res: r.breakout_volume),
    ("fecha_ruptura", lambda r, res: r.breakout_date), ("volumen_ruptura_x", lambda r, res: r.breakout_volume_ratio),
    ("fuerza_relativa_pct", lambda r, res: r.rs_percentile), ("sobre_minimo_52s_pct", lambda r, res: r.above_low_pct),
    ("bajo_maximo_52s_pct", lambda r, res: r.below_high_pct), ("negociacion_media_m", lambda r, res: r.avg_turnover_m),
    ("precio_max_compra", lambda r, res: r.max_entry), ("precio_max_compra_eur", lambda r, res: _round(res.in_eur(r.max_entry, r.currency))),
    ("riesgo_desde_cierre_pct", lambda r, res: r.entry_risk_pct), ("bajadas_volumen_alto", lambda r, res: "; ".join(r.heavy_down_days)),
    ("que_hacer", lambda r, res: r.situation and r.situation.what), ("cuando", lambda r, res: r.situation and r.situation.when),
    ("por_que", lambda r, res: r.situation and r.situation.why),
    ("cache_caducada", lambda r, res: r.stale_cache), ("indices", lambda r, res: r.indices),
]


def _round(value: float | None) -> float | None:
    return None if value is None else round(value, 2)


def write_csv(result: VcpScreenResult, path: Path) -> Path:
    """Todas las filas del screening, con la fecha de extracción en cada una. Vacío = no aplica a ese estado."""
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow([name for name, _ in CSV_COLUMNS])
        for row in result.rows:
            writer.writerow(["" if (v := get(row, result)) is None else v for _, get in CSV_COLUMNS])
    return path


def save_result(result: VcpScreenResult, runs_dir: Path, run_id: str) -> Path:
    runs_dir.mkdir(parents=True, exist_ok=True)
    path = runs_dir / f"{FILE_PREFIX}{run_id}.json"
    path.write_text(result.model_dump_json(indent=1), encoding="utf-8")
    return path


def load_latest(runs_dir: Path) -> VcpScreenResult | None:
    """Último screening completo guardado (sin error y del universo entero, no de una prueba con pocos tickers)."""
    for path in sorted(runs_dir.glob(f"{FILE_PREFIX}*.json"), reverse=True):
        try:
            result = VcpScreenResult.model_validate_json(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("No se pudo leer %s: %s", path.name, exc)
            continue
        if not result.error and not result.params.get("partial"):
            return result
    return None
