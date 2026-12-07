"""Screening VCP: Trend Template, contracciones, pivote, rupturas y orquestación con el universo en CSV."""

from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd

from src.config.models import VcpScreenConfig
from src.core.errors import MarketDataError
from src.market.service import OhlcResult, PriceResult
from src.models import VcpCandidate
from src.quant.vcp import VcpParams, classify, decreasing_tail, find_pattern, rs_percentiles, swing_points, trend_template
from src.quant.vcp_snapshot import build_vcp_screen, load_latest, load_universe, save_result, write_csv

P = VcpParams()


def path(points: list[tuple[int, float]]) -> list[float]:
    """Cierres que unen linealmente (sesiones, precio) a partir del primer precio."""
    out = [points[0][1]]
    for days, target in points[1:]:
        start = out[-1]
        out += list(np.linspace(start, target, days + 1)[1:])
    return out


def frame(close: list[float], volume: list[float] | None = None) -> pd.DataFrame:
    idx = pd.bdate_range("2024-01-01", periods=len(close))
    c = pd.Series(close, index=idx, dtype=float)
    v = pd.Series(volume if volume is not None else [1_000_000.0] * len(close), index=idx, dtype=float)
    return pd.DataFrame({"open": c, "high": c * 1.004, "low": c * 0.996, "close": c, "volume": v})


# Subida de 40 a 100 en un año y base de ~60 sesiones con tres contracciones: −25%, −12%, −5%
UPTREND = [(0, 40.0), (260, 100.0)]
BASE = [(12, 75.0), (12, 97.0), (9, 85.5), (9, 96.0), (6, 91.2), (6, 95.5), (4, 95.0)]


def vcp_frame(extra: list[tuple[int, float]] | None = None, dry: bool = True, breakout_volume: float = 1.0) -> pd.DataFrame:
    close = path(UPTREND + BASE + (extra or []))
    n_up = UPTREND[1][0] + 1
    n_base = sum(d for d, _ in BASE)
    volume = [1_000_000.0] * n_up
    volume += list(np.linspace(1_000_000, 400_000 if dry else 1_600_000, n_base))
    volume += [1_000_000.0 * breakout_volume] * (len(close) - len(volume))
    return frame(close, volume)


def reading_for(df: pd.DataFrame, rs: float = 90.0, p: VcpParams = P):
    trend = trend_template(df, p)
    assert trend is not None
    trend.rs_percentile = rs
    return classify(df, trend, p)


def test_swing_points_alternate_and_keep_extremes():
    high = np.array([1, 2, 5, 2, 1, 2, 6, 2, 1, 0.5, 1, 2, 1], dtype=float)
    low = high - 0.1
    assert swing_points(high, low, 2) == [(2, "H"), (4, "L"), (6, "H"), (9, "L")]


class C:
    def __init__(self, d):
        self.depth_pct = d


def test_decreasing_tail_keeps_only_the_tightening_end():
    tail = decreasing_tail([C(10), C(30), C(15), C(6)])
    assert [c.depth_pct for c in tail] == [30, 15, 6]


def test_decreasing_tail_requires_real_tightening():
    assert [c.depth_pct for c in decreasing_tail([C(19), C(6.5), C(5.7)], 0.9)] == [19, 6.5, 5.7]  # 0,88
    assert [c.depth_pct for c in decreasing_tail([C(12), C(7.3), C(6.9)], 0.9)] == [6.9]  # 0,95: casi iguales


def test_rs_percentiles_rank_within_group():
    assert rs_percentiles({"a": 0.1, "b": 0.5, "c": -0.2, "d": 0.3}) == {"a": 50.0, "b": 100.0, "c": 25.0, "d": 75.0}


def test_trend_template_passes_on_strong_uptrend_and_lists_failures():
    trend = trend_template(vcp_frame(), P)
    trend.rs_percentile = 90.0
    assert trend.failures(P) == []
    trend.rs_percentile = 50.0
    assert trend.failures(P) == ["fuerza relativa P50 (< P70)"]
    falling = trend_template(frame(path([(0, 100.0), (300, 60.0)])), P)
    falling.rs_percentile = 10.0
    assert len(falling.failures(P)) == 5


def test_trend_template_needs_a_year_of_history():
    assert trend_template(frame(path([(0, 50.0), (200, 100.0)])), P) is None


def test_detects_three_tightening_contractions_near_the_pivot():
    r = reading_for(vcp_frame())
    assert r.status == "cerca_pivote"
    depths = [round(d) for d in r.pattern.depths]
    assert depths == [26, 13, 6]  # con máximos y mínimos diarios (±0,4% sobre el cierre)
    assert r.pattern.pivot == round(r.pattern.pivot, 6) and 96 < r.pattern.pivot < 96.5  # máximo de la última contracción
    assert 90.5 < r.pattern.stop < 91.0  # mínimo de la última contracción
    assert -2 < r.pivot_distance_pct < 0
    assert r.pattern.volume_dryup


def test_far_below_the_pivot_is_still_forming():
    p = VcpParams(near_pivot_pct=0.5)
    assert reading_for(vcp_frame(), p=p).status == "en_formacion"


def test_volume_must_dry_up_unless_disabled():
    r = reading_for(vcp_frame(dry=False))
    assert r.status == "sin_patron" and "volumen" in r.reasons[0]
    assert reading_for(vcp_frame(dry=False), p=VcpParams(require_volume_dryup=False)).status == "cerca_pivote"


def test_loose_last_contraction_is_not_a_setup():
    r = reading_for(vcp_frame(), p=VcpParams(max_last_depth_pct=4.0))
    assert r.status == "sin_patron" and "última contracción" in r.reasons[0]


def test_widening_contractions_are_rejected():
    close = path(UPTREND + [(12, 90.0), (12, 99.0), (9, 93.0), (9, 98.0), (6, 80.0), (6, 97.0)])  # −10%, −5%, −18%
    pattern, why = find_pattern(frame(close), P)
    assert pattern is None and "no se estrechan" in why


def test_new_highs_without_a_base_are_not_a_pattern():
    r = reading_for(frame(path(UPTREND)))
    assert r.status == "sin_patron" and "sin base" in r.reasons[0]


def test_recent_breakout_above_the_pivot_with_volume():
    r = reading_for(vcp_frame(extra=[(2, 97.5)], breakout_volume=2.0))
    assert r.status == "ruptura"
    assert r.breakout_date is not None and r.breakout_volume_ratio > 1.4
    assert r.breakout_volume == 2_000_000 and r.last_volume == 2_000_000 and r.avg_volume > 0
    assert 0 < r.pivot_distance_pct < 5
    assert [round(d) for d in r.pattern.depths] == [26, 13, 6]  # el patrón de antes de romper


def test_breakout_far_above_the_pivot_is_extended():
    assert reading_for(vcp_frame(extra=[(3, 104.0)])).status == "extendida"


def test_failed_breakout_back_below_the_pivot():
    r = reading_for(vcp_frame(extra=[(1, 97.2), (2, 94.0)]))
    assert r.status == "sin_patron" and "ruptura fallida" in r.reasons[0]


def test_illiquid_stocks_are_flagged_before_the_pattern():
    r = reading_for(vcp_frame(), p=VcpParams(min_avg_turnover=1e12))
    assert r.status == "iliquida"


# ---------------------------------------------------------------- orquestación

class FakePrices:
    name = "fake"


class FakeService:
    prices = FakePrices()

    def __init__(self, data, fx=None):
        self.data, self.fx = data, fx or {}

    def get_close(self, ticker):
        if ticker not in self.fx:
            raise MarketDataError(f"sin {ticker}")
        return PriceResult(pd.Series([self.fx[ticker]], index=pd.to_datetime(["2030-01-02"])))

    def get_ohlcv_many(self, tickers, period):
        found = {t: OhlcResult(self.data[t]) for t in tickers if t in self.data}
        return found, {t: "Sin datos" for t in tickers if t not in self.data}


def write_universe(tmp_path: Path, rows: list[str]) -> Path:
    f = tmp_path / "universo.csv"
    f.write_text("ticker,nombre,mercado,sector,indices\n" + "\n".join(rows) + "\n", encoding="utf-8")
    return f


def test_screen_keeps_every_ticker_and_ranks_candidates_first(tmp_path):
    universe = write_universe(tmp_path, ["WEAK,Weak,EE. UU.,X,S&P 500", "VCP,Vcp,EE. UU.,X,S&P 500", "NONE,None,EE. UU.,X,S&P 500",
                                         "SHORT,Short,EE. UU.,X,S&P 500", "VCP,Duplicada,EE. UU.,X,S&P 500"])
    data = {"VCP": vcp_frame(), "WEAK": frame(path([(0, 100.0), (300, 60.0)])), "SHORT": frame(path([(0, 50.0), (100, 60.0)]))}
    cfg = VcpScreenConfig(universe=str(universe), rs_min_percentile=0)
    res = build_vcp_screen(cfg, FakeService(data), tmp_path, now=datetime(2030, 1, 1))
    assert res.error is None and res.universe_size == 4
    assert [r.ticker for r in res.rows] == ["VCP", "WEAK", "NONE", "SHORT"]
    assert [r.status for r in res.rows] == ["cerca_pivote", "fuera_tendencia", "sin_datos", "sin_datos"]
    assert res.rows[0].chart is not None and res.rows[1].chart is None
    assert res.rows[2].reasons == ["Sin datos"] and "historia insuficiente" in res.rows[3].reasons[0]
    assert res.counts["cerca_pivote"] == 1 and res.counts["sin_datos"] == 2

    csv_path = write_csv(res, tmp_path / "out.csv")
    lines = csv_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 5 and lines[0].startswith("fecha_extraccion,fecha_datos,ticker")
    assert all(line.startswith("2030-01-01T00:00:00,") for line in lines[1:])
    assert "25.6 > 12.6 > 5.8" in lines[1]


def test_rs_is_ranked_within_each_market(tmp_path):
    universe = write_universe(tmp_path, ["US1,a,EE. UU.,,", "US2,b,EE. UU.,,", "EU1,c,Europa,,"])
    data = {"US1": vcp_frame(), "US2": frame(path([(0, 40.0), (260, 60.0), (60, 62.0)])), "EU1": frame(path([(0, 40.0), (260, 60.0), (60, 62.0)]))}
    res = build_vcp_screen(VcpScreenConfig(universe=str(universe)), FakeService(data), tmp_path)
    rs = {r.ticker: r.rs_percentile for r in res.rows}
    assert rs == {"US1": 100.0, "US2": 50.0, "EU1": 100.0}


def test_partial_runs_are_not_published(tmp_path):
    universe = write_universe(tmp_path, ["VCP,Vcp,EE. UU.,,"])
    service = FakeService({"VCP": vcp_frame()})
    full = build_vcp_screen(VcpScreenConfig(universe=str(universe)), service, tmp_path)
    partial = build_vcp_screen(VcpScreenConfig(universe=str(universe)), service, tmp_path, tickers=["VCP"])
    save_result(full, tmp_path, "20300101-000000-a")
    save_result(partial, tmp_path, "20300102-000000-b")
    latest = load_latest(tmp_path)
    assert latest is not None and not latest.params.get("partial")


def test_bad_universe_and_unknown_market_are_reported(tmp_path):
    bad = tmp_path / "malo.csv"
    bad.write_text("symbol\nAAPL\n", encoding="utf-8")
    assert "faltan las columnas" in build_vcp_screen(VcpScreenConfig(universe=str(bad)), FakeService({}), tmp_path).error
    universe = write_universe(tmp_path, ["X,x,Asia,,"])
    assert "Asia" in build_vcp_screen(VcpScreenConfig(universe=str(universe)), FakeService({}), tmp_path).error


def test_load_universe_skips_blank_and_duplicate_tickers(tmp_path):
    universe = write_universe(tmp_path, ["A,a,EE. UU.,,", ",vacía,EE. UU.,,", "A,otra,EE. UU.,,", "B,b,Europa,,"])
    assert [r["ticker"] for r in load_universe(universe)] == ["A", "B"]


def test_repo_universe_file_is_valid():
    rows = load_universe(Path(__file__).resolve().parent.parent / "estrategias" / "vcp_universo.csv")
    assert len(rows) > 500 and {r["mercado"] for r in rows} <= set(VcpScreenConfig().markets)


def test_site_page_shows_candidates_with_chart_and_reasons(tmp_path):
    from src.reporting.site import build_site

    universe = write_universe(tmp_path, ["VCP,Vcp Corp,EE. UU.,Tech,S&P 500", "WEAK,Weak,EE. UU.,,", "BRK,Breakout,Europa,,DAX"])
    data = {"VCP": vcp_frame(), "WEAK": frame(path([(0, 100.0), (300, 60.0)])), "BRK": vcp_frame(extra=[(2, 97.5)], breakout_volume=2.0)}
    res = build_vcp_screen(VcpScreenConfig(universe=str(universe), rs_min_percentile=0), FakeService(data), tmp_path)
    templates = Path(__file__).resolve().parent.parent / "templates"
    build_site(tmp_path / "runs", templates, tmp_path / "site", None, None, vcp=res)
    page = (tmp_path / "site" / "vcp.html").read_text(encoding="utf-8")
    assert "Vcp Corp" in page and "Cerca del pivote" in page and "Ruptura" in page
    assert page.count('class="tchart"') == 2  # un gráfico por candidato
    assert "medias desordenadas" in page  # el motivo de la descartada
    assert "Volumen última sesión" in page and "Objetivo de ruptura" in page and "Día de ruptura" in page
    vcp_row = next(r for r in res.rows if r.ticker == "VCP")
    assert vcp_row.volume_target == round(vcp_row.avg_volume * 1.4)


def test_us_prices_get_a_eur_orientation(tmp_path):
    from src.reporting.site import build_site

    universe = write_universe(tmp_path, ["VCP,Vcp Corp,EE. UU.,Tech,S&P 500", "BRK,Breakout,Europa,,DAX"])
    data = {"VCP": vcp_frame(), "BRK": vcp_frame(extra=[(2, 97.5)], breakout_volume=2.0)}
    res = build_vcp_screen(VcpScreenConfig(universe=str(universe), rs_min_percentile=0), FakeService(data, {"EURUSD=X": 1.25}), tmp_path)
    assert res.eur_rates == {"USD": 1.25} and res.eur_rates_date == "2030-01-02"
    us, eu = (next(r for r in res.rows if r.ticker == t) for t in ("VCP", "BRK"))
    assert (us.currency, eu.currency) == ("USD", "EUR")
    assert res.in_eur(us.pivot, us.currency) == us.pivot / 1.25 and res.in_eur(eu.pivot, eu.currency) is None

    lines = write_csv(res, tmp_path / "out.csv").read_text(encoding="utf-8").splitlines()
    header = lines[0].split(",")
    row = dict(zip(header, next(line for line in lines[1:] if ",VCP," in line).split(",")))
    assert float(row["pivote_eur"]) == round(us.pivot / 1.25, 2) and row["divisa"] == "USD"

    templates = Path(__file__).resolve().parent.parent / "templates"
    build_site(tmp_path / "runs", templates, tmp_path / "site", None, None, vcp=res, holdings=["BRK", "OLD"])
    page = (tmp_path / "site" / "vcp.html").read_text(encoding="utf-8")
    assert "1.2500" in page and page.count("≈ ") >= 3  # cierre, pivote y stop de la estadounidense
    summary = page[page.index('id="resumen"'):page.index('id="candidatos"')]
    held = summary[summary.index("En cartera"):summary.index("</tr>", summary.index("En cartera"))]
    assert 'href="#c-BRK"' in held and "OLD" in held and "VCP" not in held and 'id="c-BRK"' in page


def test_missing_fx_rate_keeps_local_prices_only(tmp_path):
    universe = write_universe(tmp_path, ["VCP,Vcp Corp,EE. UU.,Tech,S&P 500"])
    res = build_vcp_screen(VcpScreenConfig(universe=str(universe), rs_min_percentile=0), FakeService({"VCP": vcp_frame()}), tmp_path)
    assert res.error is None and res.eur_rates == {} and res.in_eur(res.rows[0].pivot, "USD") is None


def test_situation_says_what_to_do_when_and_why(tmp_path):
    universe = write_universe(tmp_path, ["VCP,Vcp,EE. UU.,,", "BRK,Brk,EE. UU.,,", "WEAK_BRK,Weak brk,EE. UU.,,"])
    data = {"VCP": vcp_frame(), "BRK": vcp_frame(extra=[(2, 97.5)], breakout_volume=2.0),
            "WEAK_BRK": vcp_frame(extra=[(2, 97.5)], breakout_volume=0.3)}
    res = build_vcp_screen(VcpScreenConfig(universe=str(universe), rs_min_percentile=0), FakeService(data), tmp_path)
    rows = {r.ticker: r for r in res.rows}
    assert rows["VCP"].situation.what.startswith("Vigilar") and "pivote" in rows["VCP"].situation.when
    assert rows["BRK"].situation.what == "Entrada posible." and "× el volumen medio" in rows["BRK"].situation.why
    assert rows["WEAK_BRK"].situation.what.startswith("Esperar") and "con solo" in rows["WEAK_BRK"].situation.why


def test_breakout_waits_for_a_pullback_after_heavy_selling_or_a_far_stop(tmp_path):
    def row_for(name, df, **cfg):
        (tmp_path / name).mkdir()
        universe = write_universe(tmp_path / name, ["X,X,EE. UU.,,"])
        return build_vcp_screen(VcpScreenConfig(universe=str(universe), rs_min_percentile=0, **cfg), FakeService({"X": df}), tmp_path).rows[0]

    sold = vcp_frame(extra=[(2, 97.5), (1, 97.0)], breakout_volume=2.0)  # tras romper, una bajada con volumen alto
    r = reading_for(sold)
    assert r.status == "ruptura" and len(r.heavy_down_days) == 1
    row = row_for("sold", sold)
    assert row.situation.what.startswith("Esperar un retroceso") and "venta institucional" in row.situation.why
    assert row.heavy_down_days and row.entry_risk_pct > row.risk_pct > 0
    far = row_for("far", vcp_frame(extra=[(2, 97.5)], breakout_volume=2.0), max_entry_risk_pct=1.0)  # stop demasiado lejos
    assert far.situation.what == "No entrar." and "incluso desde el pivote" in far.situation.why
    assert "$" in row.situation.when  # precio máximo de compra en la divisa de la acción


def test_max_entry_is_capped_by_extension_and_by_stop_risk():
    from src.quant.vcp_snapshot import max_entry

    cfg = VcpScreenConfig(universe="x.csv")
    row = VcpCandidate(ticker="X", status="cerca_pivote", pivot=100.0, stop=95.0)
    assert max_entry(row, cfg) == 103.26  # stop / 0,92 < pivote × 1,05
    assert max_entry(row.model_copy(update={"stop": 99.0}), cfg) == 105.0  # stop muy cerca: manda el 5 % sobre el pivote
    assert max_entry(row.model_copy(update={"stop": 90.0}), cfg) is None  # stop a −10 % desde el pivote: sin entrada


def test_summary_lists_portfolio_r_and_sorted_watchlist(tmp_path):
    from src.reporting.site import build_site

    universe = write_universe(tmp_path, ["VCP,Vcp Corp,EE. UU.,Tech,S&P 500", "BRK,Breakout,Europa,,DAX"])
    data = {"VCP": vcp_frame(), "BRK": vcp_frame(extra=[(2, 97.5)], breakout_volume=2.0)}
    res = build_vcp_screen(VcpScreenConfig(universe=str(universe), rs_min_percentile=0), FakeService(data), tmp_path)
    portfolio = [{"ticker": "BRK", "name": "Breakout", "buy_date": "2030-01-01", "r": 0.42, "last_date": "2030-01-02", "sessions": 1},
                 {"ticker": "OLD", "name": "Vieja", "buy_date": "2029-12-01", "r": -0.5, "last_date": "2030-01-02", "sessions": 20}]
    templates = Path(__file__).resolve().parent.parent / "templates"
    build_site(tmp_path / "runs", templates, tmp_path / "site", None, None, vcp=res, holdings=["BRK", "OLD"], portfolio=portfolio)
    page = (tmp_path / "site" / "vcp.html").read_text(encoding="utf-8")
    summary = page[page.index('id="resumen"'):page.index('id="candidatos"')]
    assert "+0,42R" in summary and "-0,50R" in summary and "2029-12-01" in summary and "ya no sale en el screening" in summary
    assert "€" not in summary  # sin importes en la web pública
    watch = summary[summary.index("Vigilar"):]
    assert 'href="#c-VCP"' in watch and "del pivote" in watch
