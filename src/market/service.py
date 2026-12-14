"""Acceso a datos de mercado con caché local y conversión de divisa.

Esta capa solo obtiene datos crudos; los cálculos están en `src.quant`.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

import pandas as pd

from src.core.cache import FileCache
from src.core.errors import MarketDataError
from src.market.providers.base import FundamentalsProvider, PriceProvider
from src.models import ValuationMetrics

logger = logging.getLogger(__name__)


@dataclass
class PriceResult:
    close: pd.Series
    from_stale_cache: bool = False


@dataclass
class OhlcResult:
    ohlc: pd.DataFrame
    from_stale_cache: bool = False


def _series_to_json(series: pd.Series) -> dict[str, float]:
    return {idx.strftime("%Y-%m-%d"): float(v) for idx, v in series.items()}


def _series_from_json(data: dict[str, float], name: str) -> pd.Series:
    series = pd.Series(data, dtype=float)
    series.index = pd.to_datetime(series.index)
    series.name = name
    return series.sort_index()


def _frame_to_json(df: pd.DataFrame) -> dict[str, list]:
    return {"index": [idx.strftime("%Y-%m-%d") for idx in df.index], **{c: [float(v) for v in df[c]] for c in df.columns}}


def _frame_from_json(data: dict[str, list]) -> pd.DataFrame:
    index = pd.to_datetime(data["index"])
    return pd.DataFrame({k: v for k, v in data.items() if k != "index"}, index=index, dtype=float).sort_index()


class MarketDataService:
    """Fachada sobre los proveedores: caché, fallback a caché caducada y FX."""

    def __init__(
        self,
        price_provider: PriceProvider,
        fundamentals_provider: FundamentalsProvider,
        price_cache: FileCache,
        fundamentals_cache: FileCache,
        period: str,
    ) -> None:
        self.prices = price_provider
        self.fundamentals = fundamentals_provider
        self.price_cache = price_cache
        self.fundamentals_cache = fundamentals_cache
        self.period = period
        self._memo: dict[str, PriceResult] = {}

    def get_close(self, ticker: str) -> PriceResult:
        """Cierres de `ticker`. Si el proveedor falla y hay caché caducada, la usa y lo marca."""
        if ticker in self._memo:
            return self._memo[ticker]
        key = f"prices:{self.prices.name}:{ticker}:{self.period}"
        cached = self.price_cache.get(key)
        if cached:
            logger.debug("Precios de %s desde caché", ticker)
            result = PriceResult(_series_from_json(cached, ticker))
        else:
            try:
                close = self.prices.get_close_history(ticker, self.period)
                self.price_cache.set(key, _series_to_json(close))
                result = PriceResult(close)
                logger.info("Precios de %s descargados (%d observaciones)", ticker, len(close))
            except MarketDataError:
                stale = self.price_cache.get(key, allow_stale=True)
                if not stale:
                    raise
                logger.warning("Proveedor no disponible para %s: usando caché caducada", ticker)
                result = PriceResult(_series_from_json(stale, ticker), from_stale_cache=True)
        self._memo[ticker] = result
        return result

    def get_ohlc(self, ticker: str, period: str | None = None) -> OhlcResult:
        """Velas diarias de `ticker`, con la misma caché y fallback a caché caducada que `get_close`."""
        return self._get_frame(ticker, period, "ohlc", "get_ohlc_history")

    def get_ohlcv(self, ticker: str, period: str | None = None) -> OhlcResult:
        """Velas diarias con volumen (columna `volume`)."""
        return self._get_frame(ticker, period, "ohlcv", "get_ohlcv_history")

    def _get_frame(self, ticker: str, period: str | None, kind: str, method: str) -> OhlcResult:
        period = period or self.period
        if not hasattr(self.prices, method):
            raise MarketDataError(f"El proveedor {self.prices.name} no ofrece {kind.upper()}")
        key = f"{kind}:{self.prices.name}:{ticker}:{period}"
        cached = self.price_cache.get(key)
        if cached:
            logger.debug("%s de %s desde caché", kind.upper(), ticker)
            return OhlcResult(_frame_from_json(cached))
        try:
            ohlc = getattr(self.prices, method)(ticker, period)
        except MarketDataError:
            stale = self.price_cache.get(key, allow_stale=True)
            if not stale:
                raise
            logger.warning("Proveedor no disponible para %s: usando %s de caché caducada", ticker, kind.upper())
            return OhlcResult(_frame_from_json(stale), from_stale_cache=True)
        self.price_cache.set(key, _frame_to_json(ohlc))
        logger.info("%s de %s descargado (%d sesiones)", kind.upper(), ticker, len(ohlc))
        return OhlcResult(ohlc)

    def get_ohlcv_many(self, tickers: list[str], period: str) -> tuple[dict[str, OhlcResult], dict[str, str]]:
        """Velas con volumen de muchos tickers: caché por ticker (la misma clave que `get_ohlcv`) y el resto por lotes.

        Devuelve (resultado por ticker, error por ticker). Si un ticker falla y tiene caché caducada, la usa y lo marca.
        """
        if not hasattr(self.prices, "get_ohlcv_many"):
            raise MarketDataError(f"El proveedor {self.prices.name} no ofrece descargas por lotes")
        key = lambda t: f"ohlcv:{self.prices.name}:{t}:{period}"  # noqa: E731
        results: dict[str, OhlcResult] = {}
        for ticker in tickers:
            cached = self.price_cache.get(key(ticker))
            if cached:
                results[ticker] = OhlcResult(_frame_from_json(cached))
        missing = [t for t in tickers if t not in results]
        errors: dict[str, str] = {}
        if missing:
            logger.info("Descargando velas de %d tickers (%d desde caché)", len(missing), len(results))
            frames, errors = self.prices.get_ohlcv_many(missing, period)
            for ticker, frame in frames.items():
                self.price_cache.set(key(ticker), _frame_to_json(frame))
                results[ticker] = OhlcResult(frame)
            for ticker in list(errors):
                stale = self.price_cache.get(key(ticker), allow_stale=True)
                if stale:
                    results[ticker] = OhlcResult(_frame_from_json(stale), from_stale_cache=True)
                    logger.warning("Sin datos nuevos para %s: usando caché caducada (%s)", ticker, errors.pop(ticker))
        return results, errors

    def get_close_in_currency(self, ticker: str, ticker_ccy: str, target_ccy: str) -> PriceResult:
        """Cierres convertidos a `target_ccy` usando el cruce de Yahoo `{target}{ticker_ccy}=X`."""
        base = self.get_close(ticker)
        if ticker_ccy == target_ccy:
            return base
        fx = self.get_close(f"{target_ccy}{ticker_ccy}=X")  # p. ej. EURUSD=X = USD por 1 EUR
        aligned_fx = fx.close.reindex(base.close.index, method="ffill")
        converted = (base.close / aligned_fx).dropna()
        converted.name = f"{ticker}@{target_ccy}"
        return PriceResult(converted, from_stale_cache=base.from_stale_cache or fx.from_stale_cache)

    def get_fundamentals(self, ticker: str) -> dict:
        """Fundamentales en bruto para el screening de valor, con caché. Lanza MarketDataError si no hay ni caché."""
        key = f"fundamentals:{self.fundamentals.name}:{ticker}"
        cached = self.fundamentals_cache.get(key)
        if cached:
            return cached
        try:
            data = self.fundamentals.get_fundamentals(ticker)  # type: ignore[attr-defined]
        except MarketDataError:
            stale = self.fundamentals_cache.get(key, allow_stale=True)
            if stale:
                return stale
            raise
        self.fundamentals_cache.set(key, data)
        return data

    def get_valuation(self, ticker: str) -> ValuationMetrics:
        key = f"valuation:{self.fundamentals.name}:{ticker}"
        cached = self.fundamentals_cache.get(key)
        if cached:
            return ValuationMetrics.model_validate(cached)
        metrics = self.fundamentals.get_valuation(ticker)
        self.fundamentals_cache.set(key, metrics.model_dump())
        return metrics
