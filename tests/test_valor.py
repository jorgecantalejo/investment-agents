"""Screening de valor: medianas por sector, descuentos, filtros de caja, deuda y tendencia, y estado «vigilar»."""

import pandas as pd

from src.quant.valor import ValorParams, evaluate, preselect

P = ValorParams(min_sector_peers=3)


def prices(trend: float, sessions: int = 80) -> pd.DataFrame:
    """Cierres lineales que suben (`trend` > 0) o bajan, con volumen suficiente para la liquidez."""
    idx = pd.bdate_range("2026-01-01", periods=sessions)
    close = pd.Series([100 + trend * i for i in range(sessions)], index=idx, dtype=float)
    return pd.DataFrame({"open": close, "high": close, "low": close, "close": close, "volume": 1_000_000.0})


def fund(pe: float, ev: float, fcf: float = 1e9, debt: float = 1e9, cash: float = 5e8, ebitda: float = 1e9,
         sector: str = "Energy", forward: float | None = None) -> dict:
    return {"sector": sector, "industry": "Oil", "forwardPE": forward if forward is not None else pe, "trailingPE": pe,
            "enterpriseToEbitda": ev, "freeCashflow": fcf, "ebitda": ebitda, "totalDebt": debt, "totalCash": cash,
            "financialCurrency": "USD"}


def meta(ticker: str) -> dict:
    return {"ticker": ticker, "nombre": ticker, "mercado": "EE. UU.", "sector": "Energy", "indices": ""}


def run(funds: dict[str, dict], trends: dict[str, float] | None = None):
    trends = trends or {}
    ohlcv = {t: prices(trends.get(t, 0.5)) for t in funds}
    rows, medians = evaluate([meta(t) for t in funds], funds, ohlcv, {}, P)
    return {r.ticker: r for r in rows}, medians


PEERS = {"P1": fund(10, 6), "P2": fund(10, 6), "P3": fund(12, 7)}


def test_cheap_healthy_rising_is_candidate():
    rows, medians = run({**PEERS, "CHEAP": fund(6, 3.5)})
    assert medians["Energy"]["per"] == 10 and medians["Energy"]["ev_ebitda"] == 6
    assert rows["CHEAP"].status == "candidata"
    assert rows["CHEAP"].pe_discount_pct == 40.0 and rows["CHEAP"].ev_discount_pct > 40
    assert rows["P3"].status == "descartada" and "no está barata" in rows["P3"].reasons[0]


def test_falling_but_otherwise_valid_goes_to_watchlist():
    rows, _ = run({**PEERS, "CHEAP": fund(6, 3.5)}, trends={"CHEAP": -0.5})
    assert rows["CHEAP"].status == "vigilar"
    assert rows["CHEAP"].above_sma_pct < 0


def test_negative_fcf_and_high_debt_are_rejected():
    rows, _ = run({**PEERS, "BURN": fund(6, 3.5, fcf=-1e8), "DEBT": fund(6, 3.5, debt=5e9, cash=0)}, trends={"BURN": -0.5})
    assert rows["BURN"].status == "descartada"  # bajo la SMA y además sin caja: no es solo cuestión de tendencia
    assert any("flujo de caja libre negativo" in r for r in rows["BURN"].reasons)
    assert any("deuda neta/EBITDA 5,0" in r for r in rows["DEBT"].reasons)


def test_contradictory_metrics_are_rejected():
    rows, _ = run({**PEERS, "ODD": fund(3, 20)})
    assert rows["ODD"].status == "descartada"
    assert any("se contradicen" in r for r in rows["ODD"].reasons)


def test_earnings_drop_warning_and_other_sectors():
    rows, _ = run({**PEERS, "PEAK": fund(5, 3.5, forward=7), "UTIL": fund(6, 3.5, sector="Utilities")})
    assert rows["PEAK"].status == "candidata" and "pico de ciclo" in rows["PEAK"].warnings[0]
    assert rows["UTIL"].status == "fuera_sector"


def test_no_median_with_too_few_peers():
    rows, medians = run({"A": fund(6, 3.5), "B": fund(10, 6)})
    assert medians["Energy"]["per"] is None
    assert rows["A"].status == "descartada" and "sin PER ni EV/EBITDA comparables" in rows["A"].reasons


def test_preselect_by_universe_sector():
    universe = [{"ticker": "X", "sector": "Oil and Gas"}, {"ticker": "Y", "sector": "Banks"}, {"ticker": "Z", "sector": "Materials"}]
    assert [u["ticker"] for u in preselect(universe, P)] == ["X", "Z"]  # type: ignore[arg-type]
