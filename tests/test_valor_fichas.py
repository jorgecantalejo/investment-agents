"""Agentes del screening de valor: peticiones, validación de respuestas, veto del crítico, fichas y registro."""

import csv
import json

import pytest
from pydantic import ValidationError

import src.valor_fichas as vf

ROW = {"ticker": "AAA", "name": "Alfa", "market": "Europa", "sector": "Energy", "industry": "Oil", "status": "candidata",
       "close": 10.0, "currency": "EUR", "last_date": "2026-12-14", "pe": 6.0, "pe_kind": "esperado", "pe_trailing": 6.2,
       "pe_discount_pct": 40.0, "ev_ebitda": 3.5, "ev_discount_pct": 42.0, "score": 41.0, "free_cashflow_m": 500,
       "financial_currency": "EUR", "net_debt_ebitda": 0.5, "above_sma_pct": 3.0, "avg_turnover_m": 20.0, "warnings": []}
SCREEN = {"generated_at": "2026-12-14T10:00:00", "params": {"top": 5}, "partial": False, "error": None,
          "sector_medians": {"Energy": {"per": 10, "ev_ebitda": 6, "empresas": 27}},
          "rows": [ROW, {**ROW, "ticker": "BBB", "name": "Beta", "status": "vigilar"}, {**ROW, "ticker": "CCC", "status": "descartada"}]}

INVESTIGACION = {
    "ticker": "AAA", "por_que_barata": [{"texto": "Márgenes de refino en mínimos de tres años", "fuente": "https://a.example"}],
    "temporal_o_estructural": "temporal",
    "disparadores": [{"evento": "Recompra de acciones anunciada", "plazo": "1T 2027", "probabilidad": "media", "fuente": None}],
    "tesis": "Cotiza con descuento por un ciclo de márgenes bajo que suele revertir en uno o dos años.",
    "invalidacion": "Que el margen siga en mínimos cuatro trimestres más",
    "datos_verificados": [{"dato": "PER", "screening": "6", "otra_fuente": "6,3", "coincide": True},
                          {"dato": "Deuda", "screening": "0,5", "otra_fuente": "0,6", "coincide": True}],
    "fuentes": ["https://a.example", "https://b.example"],
}
CRITICA = {"ticker": "AAA", "objeciones": [{"tipo": "ciclo", "texto": "El beneficio actual depende de un precio del crudo alto", "gravedad": "media"}],
           "sobre_disparadores": "La recompra es creíble porque ya se hizo en 2025.", "veredicto": "aprobar",
           "motivo_veredicto": "Descuento excesivo para una caja tan sólida.", "fuentes": ["https://c.example"]}


@pytest.fixture
def folder(tmp_path, monkeypatch):
    runs = tmp_path / "runs"
    runs.mkdir()
    (runs / "valor_20261214-1.json").write_text(json.dumps(SCREEN), encoding="utf-8")
    monkeypatch.setattr(vf, "_last_close", lambda ticker: 100.0 if ticker == vf.BENCHMARK else 11.0)
    return vf.prepare(tmp_path, runs, vigilar=1)


def write(folder, ticker, role, data):
    (folder / "responses" / f"{ticker}_{role}.json").write_text(json.dumps(data), encoding="utf-8")


def test_prepare_selects_candidates_and_watchlist(folder):
    assert sorted(p.name for p in (folder / "requests").iterdir()) == [
        "AAA_critico.md", "AAA_investigador.md", "BBB_critico.md", "BBB_investigador.md"]
    text = (folder / "requests" / "AAA_investigador.md").read_text(encoding="utf-8")
    assert "mediana del sector 10" in text and "AAA_investigador.json" in text
    assert vf.status(folder)["waiting_for"] == ["AAA.investigador", "AAA.critico", "BBB.investigador", "BBB.critico"]


def test_status_flags_invalid_and_wrong_ticker(folder):
    write(folder, "AAA", "investigador", {**INVESTIGACION, "datos_verificados": []})
    write(folder, "BBB", "investigador", INVESTIGACION)  # ticker AAA en la respuesta de BBB
    agents = vf.status(folder)["agents"]
    assert agents["AAA.investigador"]["state"] == "invalid"
    assert "no coincide" in agents["BBB.investigador"]["error"]


def test_critic_cannot_approve_with_severe_objection():
    with pytest.raises(ValidationError, match="gravedad alta"):
        vf.Critica.model_validate({**CRITICA, "objeciones": [{**CRITICA["objeciones"][0], "gravedad": "alta"}]})
    assert vf.Critica.model_validate({**CRITICA, "veredicto": "descartar", "objeciones": [{**CRITICA["objeciones"][0], "gravedad": "alta"}]})


def test_close_writes_cards_and_registry(folder, tmp_path):
    with pytest.raises(ValueError, match="Faltan"):
        vf.close(folder, tmp_path / "registro.csv")
    for t in ("AAA", "BBB"):
        write(folder, t, "investigador", {**INVESTIGACION, "ticker": t})
        write(folder, t, "critico", {**CRITICA, "ticker": t, "veredicto": "aprobar" if t == "AAA" else "descartar"})
    path, entries = vf.close(folder, tmp_path / "registro.csv")
    text = path.read_text(encoding="utf-8")
    assert "Alfa (AAA) — ✅ Aprobada" in text and "Beta (BBB) — ❌ Descartada" in text and "*(interpretación)*" in text
    with (tmp_path / "registro.csv").open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    assert [(r["ticker"], r["veredicto"], r["estado_screening"], r["precio"], r["precio_iwda"]) for r in rows] == [
        ("AAA", "aprobar", "candidata", "11.0", "100.0"), ("BBB", "descartar", "vigilar", "11.0", "100.0")]
    follow = vf.follow_up(tmp_path / "registro.csv")
    assert follow[0]["rentabilidad_pct"] == 0 and follow[0]["diferencia_pct"] == 0
