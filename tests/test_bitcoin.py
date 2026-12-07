"""Ciclo de bitcoin: zonas, lectura, estadísticas por zona y página web."""

import numpy as np
import pandas as pd

from src.quant.bitcoin import VERDICTS, days_since_halving, evaluate, valuation_zone


def _close(values) -> pd.Series:
    return pd.Series(values, index=pd.date_range("2016-01-01", periods=len(values), freq="D"), dtype="float64")


def test_valuation_zones():
    assert valuation_zone(0.7, 2.0) == "barato"
    assert valuation_zone(1.2, 1.1) == "barato"  # cerca de la SMA 200 semanas
    assert valuation_zone(1.2, 2.0) == "neutral"
    assert valuation_zone(2.0, 3.0) == "caro"
    assert valuation_zone(3.0, 4.0) == "euforia"
    assert set(VERDICTS) == {(z, t) for z in ("barato", "neutral", "caro", "euforia") for t in ("alcista", "bajista")}


def test_days_since_halving():
    assert days_since_halving(pd.Timestamp("2024-04-21")) == 1
    assert days_since_halving(pd.Timestamp("2010-01-01")) is None


def test_crash_reads_cheap_and_bearish():
    up = np.geomspace(1000, 60000, 1500)
    down = np.geomspace(60000, 20000, 300)
    r = evaluate(_close(np.concatenate([up, down])), price_eur=18000)
    assert r.error is None
    assert r.valuation_zone == "barato" and r.trend == "bajista"
    assert r.verdict_kind == "acumular_poco_a_poco"
    assert r.drawdown_pct < -60 and r.price_eur == 18000
    assert sum(z.current for z in r.mayer_zones) == 1
    assert sum(z.days for z in r.mayer_zones) > 0
    assert r.chart.dates and len(r.chart.dates) == len(r.chart.close) == len(r.chart.sma200w)


def test_parabolic_rise_reads_euphoria():
    r = evaluate(_close(np.concatenate([np.full(1400, 10000.0), np.geomspace(10000, 150000, 200)])))
    assert r.valuation_zone == "euforia" and r.verdict_kind == "vender_parcial"


def test_short_history_is_an_error():
    assert evaluate(_close(np.linspace(1, 2, 300))).error
