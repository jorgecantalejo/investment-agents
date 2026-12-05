from datetime import datetime
from zoneinfo import ZoneInfo

from src.alertas import describe, opportunities
from src.config.models import VcpMarketConfig
from src.models import VcpCandidate, VcpScreenResult, VcpSituation
from src.quant.vcp_snapshot import projected_volume, session_fraction

US = VcpMarketConfig(exchange_tz="America/New_York", session_close="16:30", session_open="09:30", market_close="16:00", currency="USD")


def test_session_fraction_only_while_open():
    ny = ZoneInfo("America/New_York")
    assert session_fraction(US, datetime(2026, 12, 4, 15, 15, tzinfo=ny)) == 5.75 / 6.5
    assert session_fraction(US, datetime(2026, 12, 4, 21, 15, tzinfo=ZoneInfo("Europe/Madrid"))) == 5.75 / 6.5
    assert session_fraction(US, datetime(2026, 12, 4, 16, 5, tzinfo=ny)) is None
    assert session_fraction(US, datetime(2026, 12, 5, 12, 0, tzinfo=ny)) is None  # sábado


def test_projected_volume_scales_partial_day():
    assert round(projected_volume(520, 0.5)) == 1000  # a mitad de sesión suele llevarse el 52 %
    assert round(projected_volume(820, 0.9)) == 1000
    assert projected_volume(1000, 1.0) == 1000
    assert projected_volume(10, 0.0) == 200  # recién abierto: sin dividir entre cero


def _row(ticker, what, market="EE. UU."):
    return VcpCandidate(ticker=ticker, name=ticker, market=market, status="ruptura", currency="USD", close=101, pivot=100,
                        stop=93, max_entry=101.5, breakout_volume_ratio=1.6, breakout_date="2026-12-04",
                        situation=VcpSituation(what=what, when="Hoy.", why="Porque sí."))


def test_opportunities_skip_holdings_other_markets_and_non_entries():
    res = VcpScreenResult(name="x", generated_at="2026-12-04T21:15:00", universe="u", provider="p", period="2y", eur_rates={"USD": 1.25},
                          rows=[_row("AAA", "Entrada posible."), _row("BBB", "Entrada posible."), _row("CCC", "Esperar: no comprar todavía."),
                                _row("DDD", "Entrada posible.", market="Europa")])
    found = opportunities(res, holdings=["BBB"], market="EE. UU.")
    assert [r.ticker for r in found] == ["AAA"]
    text = describe(res, found[0], estimated=True)
    assert "160 %" in text and "estimado" in text and "≈ 81,20 €" in text and "#c-AAA" in text
