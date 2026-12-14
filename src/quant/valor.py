"""Screening de valor (fase pequeña del sistema multiagente): energía y materias primas del universo VCP que cotizan
baratas frente a su sector, con flujo de caja libre positivo, deuda asumible y la tendencia girando al alza.

Es solo el primer filtro: las 5 mejores pasan a los agentes (investigador y crítico). Ver estrategias/valor.md.
"""

from __future__ import annotations

import csv
import json
import logging
import statistics
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path

import pandas as pd

from src.core.errors import MarketDataError
from src.market.service import MarketDataService
from src.quant.trend import round_or_none
from src.quant.vcp_snapshot import load_universe

logger = logging.getLogger(__name__)

FILE_PREFIX = "valor_"
CURRENCY = {"EE. UU.": "USD", "Europa": "EUR"}


@dataclass(frozen=True)
class ValorParams:
    sectors: tuple[str, ...] = ("Energy", "Basic Materials")  # sector según Yahoo (el del CSV mezcla eléctricas con «Energy»)
    universe_keywords: tuple[str, ...] = ("energy", "material", "steel", "chemical", "oil", "mining", "metal")  # preselección por el CSV
    min_discount_pct: float = 20.0       # PER o EV/EBITDA al menos este % bajo la mediana de su sector
    min_sector_peers: int = 5            # empresas con dato necesarias para calcular la mediana
    max_net_debt_ebitda: float = 3.0
    sma: int = 50                        # cierre por encima de esta media: la tendencia ya gira
    min_avg_turnover: float = 5_000_000  # negociación media diaria (precio × volumen, divisa local)
    turnover_days: int = 50
    earnings_drop_warning_pct: float = 10.0  # aviso si el PER esperado supera al actual en este %: beneficio a la baja
    top: int = 5
    history_period: str = "1y"


@dataclass
class ValorRow:
    ticker: str
    name: str
    market: str
    status: str = "sin_datos"  # candidata | vigilar (solo le falta la tendencia) | descartada | fuera_sector | sin_datos
    reasons: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    sector: str | None = None
    industry: str | None = None
    currency: str | None = None
    last_date: str | None = None
    close: float | None = None
    above_sma_pct: float | None = None
    avg_turnover_m: float | None = None
    pe: float | None = None
    pe_kind: str | None = None  # esperado | actual
    pe_trailing: float | None = None
    ev_ebitda: float | None = None
    pe_discount_pct: float | None = None
    ev_discount_pct: float | None = None
    score: float | None = None  # descuento medio frente al sector (%)
    free_cashflow_m: float | None = None
    net_debt_ebitda: float | None = None
    financial_currency: str | None = None


@dataclass
class ValorScreen:
    generated_at: str
    params: dict
    universe_size: int = 0
    partial: bool = False
    sector_medians: dict[str, dict[str, float | None]] = field(default_factory=dict)
    rows: list[ValorRow] = field(default_factory=list)
    error: str | None = None

    def top(self) -> list[ValorRow]:
        return [r for r in self.rows if r.status == "candidata"][: self.params["top"]]

    def watchlist(self) -> list[ValorRow]:
        return [r for r in self.rows if r.status == "vigilar"]


def _num(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    return number if number == number and abs(number) != float("inf") else None


def _positive(value: object) -> float | None:
    number = _num(value)
    return number if number is not None and number > 0 else None


def _n(value: float) -> str:
    return f"{value:.1f}".replace(".", ",")


def _median(values: list[float | None], min_peers: int) -> float | None:
    clean = [v for v in values if v is not None]
    return statistics.median(clean) if len(clean) >= min_peers else None


def _discount(value: float | None, median: float | None) -> float | None:
    return None if value is None or median is None else round((1 - value / median) * 100, 1)


def preselect(universe: list[dict[str, str]], p: ValorParams) -> list[dict[str, str]]:
    return [u for u in universe if any(k in u["sector"].lower() for k in p.universe_keywords)]


def evaluate(metas: list[dict[str, str]], fundamentals: dict[str, dict], ohlcv: dict[str, pd.DataFrame], errors: dict[str, str],
             p: ValorParams) -> tuple[list[ValorRow], dict[str, dict[str, float | None]]]:
    """Filas ordenadas (candidatas por descuento medio primero) y medianas por sector. Función pura: sin descargas."""
    rows: list[ValorRow] = []
    for meta in metas:
        t = meta["ticker"]
        row = ValorRow(ticker=t, name=meta["nombre"], market=meta["mercado"], currency=CURRENCY.get(meta["mercado"]))
        rows.append(row)
        f = fundamentals.get(t)
        if f is None:
            row.reasons.append(errors.get(t, "sin fundamentales"))
            continue
        row.sector, row.industry, row.financial_currency = f.get("sector"), f.get("industry"), f.get("financialCurrency")
        if row.sector not in p.sectors:
            row.status = "fuera_sector"
            row.reasons.append(f"sector {row.sector or 'desconocido'} en Yahoo")
            continue
        forward, trailing = _positive(f.get("forwardPE")), _positive(f.get("trailingPE"))
        row.pe, row.pe_kind = (forward, "esperado") if forward else (trailing, "actual" if trailing else None)
        row.pe_trailing = round_or_none(trailing, 2)
        row.pe = round_or_none(row.pe, 2)
        row.ev_ebitda = round_or_none(_positive(f.get("enterpriseToEbitda")), 2)
        fcf, ebitda = _num(f.get("freeCashflow")), _num(f.get("ebitda"))
        row.free_cashflow_m = round_or_none(fcf / 1e6 if fcf is not None else None, 0)
        if ebitda and ebitda > 0:
            net_debt = (_num(f.get("totalDebt")) or 0) - (_num(f.get("totalCash")) or 0)
            row.net_debt_ebitda = round(net_debt / ebitda, 2)
        frame = ohlcv.get(t)
        if frame is None or len(frame) < p.sma:
            row.reasons.append(errors.get(t, f"historia de precios insuficiente para la SMA{p.sma}"))
            continue
        close = frame["close"]
        sma = float(close.rolling(p.sma).mean().iloc[-1])
        row.close, row.last_date = round(float(close.iloc[-1]), 4), frame.index[-1].strftime("%Y-%m-%d")
        row.above_sma_pct = round((row.close / sma - 1) * 100, 1)
        tail = frame.iloc[-p.turnover_days:]
        row.avg_turnover_m = round(float((tail["close"] * tail["volume"]).mean()) / 1e6, 1)
        row.status = "evaluada"

    medians: dict[str, dict[str, float | None]] = {}
    for sector in p.sectors:
        peers = [r for r in rows if r.sector == sector and r.status == "evaluada"]
        medians[sector] = {"per": _median([r.pe for r in peers], p.min_sector_peers),
                           "ev_ebitda": _median([r.ev_ebitda for r in peers], p.min_sector_peers), "empresas": len(peers)}

    for row in rows:
        if row.status != "evaluada":
            continue
        m = medians[row.sector]  # type: ignore[index]
        row.pe_discount_pct, row.ev_discount_pct = _discount(row.pe, m["per"]), _discount(row.ev_ebitda, m["ev_ebitda"])
        discounts = [d for d in (row.pe_discount_pct, row.ev_discount_pct) if d is not None]
        row.score = round(sum(discounts) / len(discounts), 1) if discounts else None
        reasons = row.reasons
        if not discounts:
            reasons.append("sin PER ni EV/EBITDA comparables")
        elif max(discounts) < p.min_discount_pct:
            reasons.append(f"no está barata: descuento máximo {_n(max(discounts))} % frente al sector (mínimo {_n(p.min_discount_pct)} %)")
        elif min(discounts) <= -p.min_discount_pct:  # una métrica barata y la otra cara: suele ser un dato erróneo de Yahoo
            reasons.append(f"PER y EV/EBITDA se contradicen ({_n(row.pe_discount_pct or 0)} % y {_n(row.ev_discount_pct or 0)} % "
                           "frente al sector): revisar los datos")
        if row.free_cashflow_m is None:
            reasons.append("sin dato de flujo de caja libre")
        elif row.free_cashflow_m <= 0:
            reasons.append("flujo de caja libre negativo")
        if row.net_debt_ebitda is None:
            reasons.append("EBITDA negativo o sin dato: no se puede medir la deuda")
        elif row.net_debt_ebitda >= p.max_net_debt_ebitda:
            reasons.append(f"deuda neta/EBITDA {_n(row.net_debt_ebitda)} (máximo {_n(p.max_net_debt_ebitda)})")
        falling = row.above_sma_pct is not None and row.above_sma_pct <= 0
        if falling:
            reasons.append(f"bajo la SMA{p.sma} ({_n(row.above_sma_pct)} %): sigue cayendo")
        if row.avg_turnover_m is not None and row.avg_turnover_m * 1e6 < p.min_avg_turnover:
            reasons.append(f"poca liquidez: {_n(row.avg_turnover_m)} M de negociación diaria")
        if row.pe_kind == "esperado" and row.pe and row.pe_trailing and row.pe > row.pe_trailing * (1 + p.earnings_drop_warning_pct / 100):
            row.warnings.append(f"el consenso espera menos beneficio (PER esperado {_n(row.pe)} frente a {_n(row.pe_trailing)} actual): "
                                "posible pico de ciclo, el PER bajo puede ser engañoso")
        if row.financial_currency and row.currency and row.financial_currency != row.currency:
            row.warnings.append(f"cotiza en {row.currency} pero informa en {row.financial_currency}: riesgo de divisa")
        row.status = "candidata" if not reasons else ("vigilar" if falling and len(reasons) == 1 else "descartada")

    order = {"candidata": 0, "vigilar": 1, "descartada": 2, "fuera_sector": 3, "sin_datos": 4}
    rows.sort(key=lambda r: (order[r.status], -(r.score if r.score is not None else -999)))
    return rows, medians


def build_valor_screen(service: MarketDataService, project_root: Path, universe_path: str = "estrategias/vcp_universo.csv",
                       tickers: list[str] | None = None, p: ValorParams = ValorParams(), now: datetime | None = None) -> ValorScreen:
    """Screening completo (o solo de `tickers`, para pruebas: la mediana del sector entonces no es comparable). Nunca lanza."""
    now = now or datetime.now()
    result = ValorScreen(generated_at=now.isoformat(timespec="seconds"), params=asdict(p), partial=bool(tickers))
    try:
        universe = load_universe(project_root / universe_path)
    except (OSError, ValueError) as exc:
        result.error = f"Universo no válido: {exc}"
        return result
    if tickers:
        wanted = {t.upper() for t in tickers}
        metas = [u for u in universe if u["ticker"].upper() in wanted]
    else:
        metas = preselect(universe, p)
    result.universe_size = len(metas)
    fundamentals, errors = {}, {}
    for meta in metas:
        try:
            fundamentals[meta["ticker"]] = service.get_fundamentals(meta["ticker"])
        except MarketDataError as exc:
            errors[meta["ticker"]] = str(exc)
    in_sector = [t for t, f in fundamentals.items() if f.get("sector") in p.sectors]
    try:
        data, price_errors = service.get_ohlcv_many(in_sector, p.history_period) if in_sector else ({}, {})
    except MarketDataError as exc:
        result.error = str(exc)
        return result
    errors.update(price_errors)
    result.rows, result.sector_medians = evaluate(metas, fundamentals, {t: r.ohlc for t, r in data.items()}, errors, p)
    return result


CSV_COLUMNS = ["status", "ticker", "name", "market", "sector", "industry", "score", "pe", "pe_kind", "pe_trailing", "pe_discount_pct",
               "ev_ebitda", "ev_discount_pct", "free_cashflow_m", "net_debt_ebitda", "financial_currency", "close", "currency",
               "above_sma_pct", "avg_turnover_m", "last_date", "reasons", "warnings"]


def write_csv(result: ValorScreen, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(["fecha_extraccion", *CSV_COLUMNS])
        for row in result.rows:
            values = asdict(row)
            writer.writerow([result.generated_at] + ["; ".join(v) if isinstance(v := values[c], list) else ("" if v is None else v)
                                                     for c in CSV_COLUMNS])
    return path


def load_latest(runs_dir: Path) -> dict | None:
    """Último screening completo guardado (sin error y del universo entero), como dict."""
    for path in sorted(runs_dir.glob(f"{FILE_PREFIX}*.json"), reverse=True):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            logger.warning("No se pudo leer %s: %s", path.name, exc)
            continue
        if not data.get("error") and not data.get("partial"):
            return data
    return None


def save_result(result: ValorScreen, runs_dir: Path, run_id: str) -> Path:
    runs_dir.mkdir(parents=True, exist_ok=True)
    path = runs_dir / f"{FILE_PREFIX}{run_id}.json"
    path.write_text(json.dumps(asdict(result), ensure_ascii=False, indent=1), encoding="utf-8")
    return path
