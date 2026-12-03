"""Cartera de seguimiento: reglas de salida de las simuladas, avisos de las reales, valoración en euros y CLI."""

from pathlib import Path

import pandas as pd
import pytest

from src.cartera import __main__ as cli
from src.cartera.book import Book, Fill, Position, StopChange, evaluate, summarize


def bars(rows: list[tuple[float, float, float, float]], start: str = "2026-01-05", history: int = 60) -> pd.DataFrame:
    """`history` sesiones planas a 100 antes de la compra (para la SMA50) y luego las velas (open, high, low, close)."""
    data = [(100.0, 100.5, 99.5, 100.0)] * history + rows
    idx = pd.bdate_range(start, periods=len(data))
    return pd.DataFrame(data, index=idx, columns=["open", "high", "low", "close"])


def position(df: pd.DataFrame, kind: str = "simulada", entry: float = 100.0, stop: float = 95.0, pivot: float | None = 99.0,
             shares: float = 10.0, fx: float = 1.0, currency: str = "EUR") -> Position:
    buy_day = f"{df.index[59]:%Y-%m-%d}"  # la última sesión plana
    return Position(id=1, kind=kind, ticker="X", currency=currency, pivot=pivot, initial_stop=stop,
                    buy=Fill(date=buy_day, price=entry, shares=shares, fx=fx, fee=1.0, reason="Compra"))


def test_stop_closes_a_simulated_position_at_minus_one_r():
    df = bars([(99.0, 100.0, 97.0, 99.5), (98.0, 98.0, 94.0, 95.0)])
    v = evaluate(position(df), df, None)
    assert v.closed and v.fills[0].reason == "Stop" and v.fills[0].price == 95.0
    assert v.r_multiple == pytest.approx(-1.0)  # 50 € de caída + 2 € de comisiones = 1R


def test_gap_below_the_stop_sells_at_the_open():
    df = bars([(99.5, 100.0, 99.0, 99.6), (93.0, 94.0, 92.0, 93.5)])
    v = evaluate(position(df), df, None)
    assert v.fills[0].price == 93.0 and v.r_multiple < -1


def test_failed_breakout_sells_on_a_close_below_the_pivot():
    df = bars([(100.0, 101.0, 98.0, 98.5)])
    v = evaluate(position(df), df, None)
    assert v.closed and v.fills[0].reason == "Ruptura fallida" and v.fills[0].price == 98.5


def test_two_r_raises_the_stop_three_r_sells_half_and_sma50_closes_the_rest():
    up = [(100.0 + 2 * i, 101.0 + 2 * i, 99.5 + 2 * i, 101.0 + 2 * i) for i in range(8)]  # hasta 115: +3R
    df = bars(up + [(114.0, 114.0, 100.5, 101.0), (100.0, 100.0, 99.0, 99.0)])
    v = evaluate(position(df), df, None)
    reasons = [f.reason for f in v.fills]
    assert reasons[0] == "+3R" and v.fills[0].price == pytest.approx(115.0) and v.fills[0].shares == 5
    assert any("+2R" in e.text for e in v.events)
    assert reasons[1] == "Cierre bajo la SMA50" and v.fills[1].price == 101.0
    assert v.closed and v.pnl_eur > 0


def test_after_two_r_the_stop_is_the_entry_price():
    up = [(100.0 + 2 * i, 101.0 + 2 * i, 99.5 + 2 * i, 101.0 + 2 * i) for i in range(5)]  # máximo 109... y 111 al día siguiente
    df = bars(up + [(110.0, 111.0, 109.0, 110.0), (105.0, 105.0, 98.0, 99.0)])
    v = evaluate(position(df), df, None)
    assert [f.reason for f in v.fills] == ["Stop en la entrada"] and v.fills[0].price == 100.0
    assert v.r_multiple == pytest.approx(-2 / 52)  # solo se pierden las comisiones


def test_open_position_is_valued_with_the_live_bar_and_fx():
    df = bars([(100.0, 103.0, 99.5, 102.0)])
    fx = pd.Series(1.10, index=df.index)
    p = position(df, entry=100.0, stop=95.0, shares=11, fx=1.10, currency="USD")
    live = pd.concat([df, pd.DataFrame([(102.0, 104.0, 101.0, 104.0)], index=[df.index[-1] + pd.offsets.BDay()], columns=df.columns)])
    v = evaluate(p, df, fx, live=live)
    assert not v.closed and v.last_price == 104.0
    assert v.pnl_eur == pytest.approx(11 * 4 / 1.10 - 2, abs=0.01)  # 40 € de subida menos compra y venta


def test_real_positions_only_alert_and_respect_manual_stop_moves():
    up = [(100.0 + 2 * i, 101.0 + 2 * i, 99.5 + 2 * i, 101.0 + 2 * i) for i in range(6)]  # máximo 111: +2R
    df = bars(up)
    p = position(df, kind="real")
    v = evaluate(p, df, None)
    assert not v.closed and not v.fills and any("+2R" in a for a in v.alerts)
    p.stop_changes.append(StopChange(date=f"{df.index[-1]:%Y-%m-%d}", stop=100.0))
    assert not any("+2R" in a for a in evaluate(p, df, None).alerts)
    p.sells.append(Fill(date=f"{df.index[-1]:%Y-%m-%d}", price=111.0, shares=10, fee=1.0))
    v = evaluate(p, df, None)
    assert v.closed and v.pnl_eur == pytest.approx(110 - 2) and not v.alerts


def test_real_stop_touch_alert():
    df = bars([(99.0, 99.5, 94.5, 96.0)])
    v = evaluate(position(df, kind="real", pivot=None), df, None)
    assert any("Stop tocado" in a for a in v.alerts) and not v.closed


def test_summary_counts_wins_and_average_r():
    df_loss = bars([(98.0, 98.0, 94.0, 95.0)])
    df_open = bars([(100.0, 101.0, 99.5, 100.5)])
    vals = [evaluate(position(df_loss), df_loss, None), evaluate(position(df_open, pivot=None), df_open, None)]
    s = summarize("simulada", vals)
    assert (s.open, s.closed, s.wins) == (1, 1, 0) and s.avg_r == pytest.approx(-1.0)


class FakeMarket(cli.Market):
    def __init__(self, df: pd.DataFrame):
        super().__init__(cli.VcpScreenConfig())
        self.df = df

    def fx(self, currency):
        return None if currency == "EUR" else pd.Series(1.0, index=self.df.index)

    def bars(self, ticker, period="2y"):
        return self.df


def test_cli_buy_sell_and_report(tmp_path, monkeypatch, capsys):
    df = bars([(100.0, 101.0, 99.5, 100.5)])
    monkeypatch.setattr(cli, "Market", lambda cfg: FakeMarket(df))
    monkeypatch.setattr(cli, "load_latest", lambda runs_dir: None)  # sin depender de los screenings guardados
    book, report = tmp_path / "cartera.json", tmp_path / "cartera.html"
    base = ["--fichero", str(book), "--informe", str(report)]
    assert cli.main(base + ["comprar", "SAP.DE", "300", "--stop", "95"]) == 0
    saved = Book.model_validate_json(book.read_text())
    assert saved.positions[0].kind == "simulada" and saved.positions[0].buy.shares == pytest.approx(300 / 100.5, abs=1e-3)
    assert cli.main(base + ["comprar", "SAP.DE", "--real", "--precio", "100,5", "--acciones", "3", "--stop", "95"]) == 0
    assert cli.main(base + ["stop", "1", "99"]) == 2  # en las simuladas el stop no se toca a mano
    assert cli.main(base + ["vender", "2", "--precio", "101"]) == 0
    assert cli.main(base + ["comprar", "SAP.DE", "300"]) == 2  # sin stop en ningún screening
    page = report.read_text(encoding="utf-8")
    assert "Simuladas" in page and "Reales" in page and "SAP.DE" in page
    assert cli.main(base + ["borrar", "2"]) == 0
    assert len(Book.model_validate_json(book.read_text()).positions) == 1
