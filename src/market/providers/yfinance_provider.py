"""Proveedor basado en yfinance (Yahoo Finance, gratuito y sin clave)."""

from __future__ import annotations

import logging
from datetime import date

import pandas as pd
import requests
import yfinance as yf

from src.core.errors import InvalidTickerError, NetworkError
from src.core.retry import retry_call
from src.models import ValuationMetrics

logger = logging.getLogger(__name__)

_TRANSIENT: tuple[type[BaseException], ...] = (
    requests.exceptions.RequestException,
    ConnectionError,
    TimeoutError,
    yf.exceptions.YFRateLimitError,
)


def _positive(value: object) -> float | None:
    """Devuelve float positivo y finito, o None (yfinance a veces da 0, 'Infinity' o NaN)."""
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")) or number <= 0:
        return None
    return number


class YFinanceProvider:
    """Precios y fundamentales básicos desde Yahoo Finance."""

    name = "yfinance"

    def _history(self, ticker: str, period: str) -> pd.DataFrame:
        def fetch() -> pd.DataFrame:
            return yf.Ticker(ticker).history(period=period, auto_adjust=True)

        try:
            df = retry_call(fetch, retry_on=_TRANSIENT, attempts=3, label=f"yfinance {ticker}")
        except _TRANSIENT as exc:
            raise NetworkError(f"Fallo de red obteniendo {ticker}: {exc}") from exc
        except Exception as exc:  # yfinance lanza tipos variados según versión
            raise NetworkError(f"Error del proveedor para {ticker}: {exc}") from exc

        if df is None or df.empty or "Close" not in df:
            raise InvalidTickerError(f"Sin datos para '{ticker}' (ticker inválido, deslistado o proveedor caído)")
        index = pd.DatetimeIndex(df.index)
        if index.tz is not None:
            index = index.tz_localize(None)
        df = df.copy()
        df.index = index.normalize()
        return df[~df.index.duplicated(keep="last")].sort_index()

    def get_close_history(self, ticker: str, period: str) -> pd.Series:
        close = self._history(ticker, period)["Close"].dropna()
        close.name = ticker
        return close.astype(float)

    def get_ohlc_history(self, ticker: str, period: str) -> pd.DataFrame:
        """Velas diarias (open, high, low, close) sin filas incompletas."""
        df = self._history(ticker, period)
        missing = [c for c in ("Open", "High", "Low", "Close") if c not in df]
        if missing:
            raise InvalidTickerError(f"'{ticker}' no tiene columnas {missing} en el proveedor")
        ohlc = df[["Open", "High", "Low", "Close"]].dropna().astype(float)
        ohlc.columns = ["open", "high", "low", "close"]
        return ohlc

    def get_ohlcv_history(self, ticker: str, period: str) -> pd.DataFrame:
        """Velas diarias con volumen; descarta sesiones sin volumen (Yahoo a veces publica la del día con 0)."""
        df = self._history(ticker, period)
        if "Volume" not in df:
            raise InvalidTickerError(f"'{ticker}' no tiene volumen en el proveedor")
        ohlcv = df[["Open", "High", "Low", "Close", "Volume"]].dropna().astype(float)
        ohlcv.columns = ["open", "high", "low", "close", "volume"]
        return ohlcv[ohlcv["volume"] > 0]

    def get_ohlcv_many(self, tickers: list[str], period: str, chunk: int = 100) -> tuple[dict[str, pd.DataFrame], dict[str, str]]:
        """Velas diarias con volumen de muchos tickers en descargas por lotes. Devuelve (velas por ticker, error por ticker)."""
        frames: dict[str, pd.DataFrame] = {}
        errors: dict[str, str] = {}
        for start in range(0, len(tickers), chunk):
            batch = tickers[start:start + chunk]

            def fetch() -> pd.DataFrame:
                return yf.download(batch, period=period, interval="1d", auto_adjust=True, group_by="ticker",
                                   threads=True, progress=False)

            try:
                df = retry_call(fetch, retry_on=_TRANSIENT, attempts=3, label=f"yfinance lote {start // chunk + 1}")
            except Exception as exc:  # el lote entero falla: se marca cada ticker y se sigue
                errors.update({t: f"Fallo de descarga del lote: {exc}" for t in batch})
                continue
            for ticker in batch:
                if df is None or df.empty or ticker not in df.columns.get_level_values(0):
                    errors[ticker] = "Sin datos (ticker inválido, deslistado o proveedor caído)"
                    continue
                sub = df[ticker]
                if any(c not in sub for c in ("Open", "High", "Low", "Close", "Volume")):
                    errors[ticker] = "Faltan columnas de precio o volumen"
                    continue
                ohlcv = sub[["Open", "High", "Low", "Close", "Volume"]].dropna().astype(float)
                ohlcv.columns = ["open", "high", "low", "close", "volume"]
                index = pd.DatetimeIndex(ohlcv.index)
                ohlcv.index = (index.tz_localize(None) if index.tz is not None else index).normalize()
                ohlcv = ohlcv[~ohlcv.index.duplicated(keep="last")].sort_index()
                ohlcv = ohlcv[ohlcv["volume"] > 0]
                if ohlcv.empty:
                    errors[ticker] = "Sin sesiones con volumen"
                else:
                    frames[ticker] = ohlcv
        return frames, errors

    FUNDAMENTAL_KEYS = ("sector", "industry", "forwardPE", "trailingPE", "enterpriseToEbitda", "freeCashflow", "ebitda",
                        "totalDebt", "totalCash", "marketCap", "financialCurrency")

    def get_fundamentals(self, ticker: str) -> dict:
        """Campos de `info` para el screening de valor (sin validar: pueden faltar o venir a 0). Lanza NetworkError si falla."""
        try:
            info = retry_call(lambda: yf.Ticker(ticker).info or {}, retry_on=_TRANSIENT, attempts=2, label=f"yfinance info {ticker}")
        except Exception as exc:
            raise NetworkError(f"Sin fundamentales de {ticker}: {exc}") from exc
        return {k: info.get(k) for k in self.FUNDAMENTAL_KEYS}

    def get_valuation(self, ticker: str) -> ValuationMetrics:
        try:
            info = retry_call(lambda: yf.Ticker(ticker).info or {}, retry_on=_TRANSIENT, attempts=2, label=f"yfinance info {ticker}")
        except Exception as exc:
            logger.warning("No se pudieron obtener fundamentales de %s: %s", ticker, exc)
            info = {}
        # 'yield' (ETFs) y 'trailingAnnualDividendYield' vienen como fracción; 'dividendYield'
        # cambia de formato entre versiones de yfinance, por eso no se usa.
        dividend = _positive(info.get("yield")) or _positive(info.get("trailingAnnualDividendYield"))
        return ValuationMetrics(
            source_ticker=ticker,
            provider=self.name,
            as_of=date.today().isoformat(),
            trailing_pe=_positive(info.get("trailingPE")),
            forward_pe=_positive(info.get("forwardPE")),
            cape=None,  # yfinance no ofrece CAPE: requiere otro proveedor
            ev_ebitda=_positive(info.get("enterpriseToEbitda")),
            price_to_sales=_positive(info.get("priceToSalesTrailing12Months")),
            dividend_yield_pct=round(dividend * 100, 2) if dividend else None,
        )
