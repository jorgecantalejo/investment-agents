"""Agentes del screening de valor: investigador y crítico por empresa, fichas y registro para medir hacia delante.

Python prepara las peticiones y valida las respuestas; los agentes (subagentes de Claude Code, skill /valor) solo escriben
JSON. Las aprobadas y las vetadas se registran con su precio y el de IWDA ese día para compararlas después.

  python -m src.valor_fichas preparar [--vigilar 2]   # carpeta data/valor/AAAA-MM-DD con las peticiones
  python -m src.valor_fichas estado DIR               # qué respuestas faltan o no son válidas (JSON)
  python -m src.valor_fichas cerrar DIR               # fichas.md y alta en data/valor_registro.csv
  python -m src.valor_fichas seguimiento              # rentabilidad de aprobadas y vetadas frente a IWDA
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import sys
from datetime import date
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, ValidationError, model_validator

from src.quant.valor import load_latest
from src.settings import load_settings

logger = logging.getLogger("src.valor_fichas")

BENCHMARK = "IWDA.AS"
ROLES = ("investigador", "critico")
REGISTRY_COLUMNS = ["fecha", "ticker", "nombre", "estado_screening", "veredicto", "precio", "divisa", "precio_iwda",
                    "descuento_sector_pct", "invalidacion", "carpeta"]


class Source(BaseModel):
    texto: str = Field(min_length=10)
    fuente: str | None = Field(None, description="URL consultada; null si es interpretación propia")


class Trigger(BaseModel):
    evento: str = Field(min_length=10)
    plazo: str = Field(min_length=3, description="p. ej. «resultados del 4T, febrero 2027» o «6-12 meses»")
    probabilidad: Literal["alta", "media", "baja"]
    fuente: str | None = None


class DataCheck(BaseModel):
    dato: str
    screening: str
    otra_fuente: str
    fuente: str | None = None
    coincide: bool


class Investigacion(BaseModel):
    ticker: str
    por_que_barata: list[Source] = Field(min_length=1, max_length=5)
    temporal_o_estructural: Literal["temporal", "estructural", "mixto"]
    disparadores: list[Trigger] = Field(min_length=1, max_length=4)
    tesis: str = Field(min_length=40, max_length=900)
    invalidacion: str = Field(min_length=10, description="Qué hecho o precio demostraría que la tesis es errónea")
    datos_verificados: list[DataCheck] = Field(min_length=2)
    fuentes: list[str] = Field(min_length=2)


class Objection(BaseModel):
    tipo: Literal["deuda", "ciclo", "competencia", "regulacion", "divisa", "gobierno", "datos", "valoracion", "macro", "otro"]
    texto: str = Field(min_length=20)
    gravedad: Literal["alta", "media", "baja"]
    fuente: str | None = None


class Critica(BaseModel):
    ticker: str
    objeciones: list[Objection] = Field(min_length=1)
    sobre_disparadores: str = Field(min_length=20, description="Qué disparadores del investigador son creíbles y cuáles no")
    veredicto: Literal["aprobar", "vigilar", "descartar"]
    motivo_veredicto: str = Field(min_length=20)
    fuentes: list[str] = Field(min_length=1)

    @model_validator(mode="after")
    def _no_approval_with_severe_objection(self) -> Critica:
        if self.veredicto == "aprobar" and any(o.gravedad == "alta" for o in self.objeciones):
            raise ValueError("no se puede aprobar con una objeción de gravedad alta: veredicto vigilar o descartar")
        return self


MODELS: dict[str, type[BaseModel]] = {"investigador": Investigacion, "critico": Critica}


def _schema(role: str) -> str:
    return json.dumps(MODELS[role].model_json_schema(), ensure_ascii=False, indent=1)


def _data_block(row: dict, medians: dict, generated_at: str) -> str:
    m = medians.get(row["sector"], {})
    lines = [
        f"- Empresa: {row['name']} ({row['ticker']}), {row['market']} · sector {row['sector']} · industria {row['industry']}",
        f"- Estado en el screening: **{row['status']}** (screening del {generated_at[:10]}, cierre {row['close']} {row['currency']} el {row['last_date']})",
        f"- PER {row['pe_kind']}: {row['pe']} (actual {row['pe_trailing']}) · mediana del sector {m.get('per')} → descuento {row['pe_discount_pct']} %",
        f"- EV/EBITDA: {row['ev_ebitda']} · mediana del sector {m.get('ev_ebitda')} → descuento {row['ev_discount_pct']} %",
        f"- Flujo de caja libre: {row['free_cashflow_m']} M {row['financial_currency']} · deuda neta/EBITDA {row['net_debt_ebitda']}",
        f"- Precio frente a la SMA50: {row['above_sma_pct']:+} % · negociación media diaria {row['avg_turnover_m']} M",
        f"- Mediana calculada sobre {m.get('empresas')} empresas de EE. UU. y Europa del mismo sector (fuente: Yahoo Finance)",
    ]
    lines += [f"- Aviso del screening: {w}" for w in row.get("warnings", [])]
    return "\n".join(lines)


COMMON_RULES = """\
## Reglas obligatorias

- Busca en la web (WebSearch/WebFetch), **como mucho 6 búsquedas**. Prioriza fuentes primarias (informes y presentaciones
  de la empresa, reguladores) y prensa financiera (Reuters, FT, Bloomberg, Expansión, Il Sole 24 Ore…).
- No inventes cifras ni URLs. Toda afirmación con dato lleva `fuente` (URL consultada); si es interpretación tuya, `fuente: null`.
- Fecha de hoy: {today}. Ignora noticias de más de 18 meses salvo para contexto estructural.
- Textos en español, concretos y breves. Nada de frases genéricas («el sector es cíclico») sin decir por qué importa aquí.
- Escribe **solo JSON válido** (sin bloque markdown) que cumpla el esquema del final en `{response}`.
- Después ejecuta `.venv/bin/python -m src.valor_fichas estado {dir}` y comprueba que `{key}` está `answered`; si sale
  `invalid`, corrige según `error` y repite. No modifiques ningún otro fichero.
"""


def investigator_request(row: dict, medians: dict, generated_at: str, folder: Path) -> str:
    t = row["ticker"]
    return f"""# Investigador · {row['name']} ({t})

Eres el **investigador** de un sistema que busca empresas infravaloradas. Un filtro cuantitativo ha marcado esta empresa
como barata frente a su sector. Tu trabajo: entender **por qué** está barata y **qué** podría hacer que el mercado la revalorice.
Después un crítico independiente intentará tumbar tu tesis, así que sé honesto: si el descuento está justificado, dilo.

## Datos del screening

{_data_block(row, medians, generated_at)}

## Qué tienes que hacer

1. `por_que_barata`: los motivos reales del descuento (1-5), con fuente. ¿Resultados en caída, deuda, litigios, país,
   negocio en declive, poca cobertura de analistas, simple ciclo del sector?
2. `temporal_o_estructural`: si esos motivos pueden desaparecer (temporal) o son permanentes (estructural).
3. `disparadores` (1-4): hechos concretos que harían subir la valoración, con plazo y probabilidad: resultados, recompras,
   venta de activos, fin de un litigio, cambio de ciclo del producto, regulación…
4. `tesis`: en 2-4 frases, por qué podría ser una oportunidad (o por qué no lo es).
5. `invalidacion`: qué hecho o precio demostraría que la tesis es errónea.
6. `datos_verificados` (≥ 2): contrasta con otra fuente al menos el PER y la deuda del screening (Yahoo tiene errores).
   Pon `coincide: false` si la diferencia es mayor de un ~15 %.

{COMMON_RULES.format(today=date.today().isoformat(), response=folder / 'responses' / f'{t}_investigador.json', dir=folder, key=f'{t}.investigador')}
## Esquema JSON

```json
{_schema('investigador')}
```
"""


def critic_request(row: dict, medians: dict, generated_at: str, folder: Path) -> str:
    t = row["ticker"]
    return f"""# Crítico · {row['name']} ({t})

Eres el **crítico** de un sistema que busca empresas infravaloradas. Tu trabajo es **descartar**: buscar los motivos
económicos, de competencia, de ciclo, de regulación, de divisa, de gobierno corporativo o de datos erróneos por los que
esta empresa barata seguirá barata o caerá más. La carga de la prueba está en la oportunidad: ante la duda, no se aprueba.

## Datos del screening

{_data_block(row, medians, generated_at)}

## Tesis del investigador

Léela en `{folder / 'responses' / f'{t}_investigador.json'}`. No te fíes de ella: comprueba sus fuentes clave y busca
por tu cuenta lo que el investigador pudo pasar por alto (trampas de valor típicas: beneficios en pico de ciclo,
dividendos pagados con deuda, competidor con costes menores, dependencia de un precio de materia prima o de un cliente).

## Qué tienes que hacer

1. `objeciones` (≥ 1), cada una con `tipo`, `gravedad` y fuente. Gravedad **alta** = basta por sí sola para no invertir.
2. `sobre_disparadores`: cuáles de los disparadores del investigador son creíbles y cuáles no, y por qué.
3. `veredicto`:
   - `aprobar`: el descuento no está justificado y hay un disparador creíble. Prohibido con alguna objeción alta.
   - `vigilar`: interesante pero falta una confirmación concreta (dila en el motivo).
   - `descartar`: el descuento está justificado o el riesgo es excesivo.
4. `motivo_veredicto`: 1-3 frases.

{COMMON_RULES.format(today=date.today().isoformat(), response=folder / 'responses' / f'{t}_critico.json', dir=folder, key=f'{t}.critico')}
## Esquema JSON

```json
{_schema('critico')}
```
"""


def _select(screen: dict, vigilar: int) -> list[dict]:
    top = screen["params"]["top"]
    rows = screen["rows"]
    return [r for r in rows if r["status"] == "candidata"][:top] + [r for r in rows if r["status"] == "vigilar"][:vigilar]


def prepare(data_dir: Path, runs_dir: Path, vigilar: int) -> Path:
    screen = load_latest(runs_dir)
    if screen is None:
        raise ValueError("No hay ningún screening de valor completo: ejecuta antes `python -m src.main --valor`")
    folder = data_dir / "valor" / date.today().isoformat()
    n = 2
    while (folder / "fichas.md").exists():  # ya cerrada: nueva carpeta
        folder = data_dir / "valor" / f"{date.today().isoformat()}_{n}"
        n += 1
    (folder / "requests").mkdir(parents=True, exist_ok=True)
    (folder / "responses").mkdir(exist_ok=True)
    selected = _select(screen, vigilar)
    if not selected:
        raise ValueError("El último screening no tiene candidatas ni empresas en vigilancia")
    for row in selected:
        (folder / "requests" / f"{row['ticker']}_investigador.md").write_text(
            investigator_request(row, screen["sector_medians"], screen["generated_at"], folder), encoding="utf-8")
        (folder / "requests" / f"{row['ticker']}_critico.md").write_text(
            critic_request(row, screen["sector_medians"], screen["generated_at"], folder), encoding="utf-8")
    (folder / "screening.json").write_text(json.dumps({**screen, "rows": selected}, ensure_ascii=False, indent=1), encoding="utf-8")
    return folder


def _load_response(folder: Path, ticker: str, role: str) -> tuple[str, BaseModel | None, str | None]:
    path = folder / "responses" / f"{ticker}_{role}.json"
    if not path.exists():
        return "pending", None, None
    try:
        model = MODELS[role].model_validate_json(path.read_text(encoding="utf-8"))
    except (ValidationError, ValueError) as exc:
        return "invalid", None, str(exc)[:1500]
    if model.ticker.upper() != ticker.upper():  # type: ignore[attr-defined]
        return "invalid", None, f"ticker {model.ticker} no coincide con {ticker}"  # type: ignore[attr-defined]
    return "answered", model, None


def status(folder: Path) -> dict:
    screen = json.loads((folder / "screening.json").read_text(encoding="utf-8"))
    agents, waiting = {}, []
    for row in screen["rows"]:
        for role in ROLES:
            state, _, error = _load_response(folder, row["ticker"], role)
            key = f"{row['ticker']}.{role}"
            agents[key] = {"state": state, **({"error": error} if error else {})}
            if state != "answered":
                waiting.append(key)
    return {"dir": str(folder), "agents": agents, "waiting_for": waiting, "complete": not waiting,
            "closed": (folder / "fichas.md").exists()}


def _link(url: str | None) -> str:
    return f" ([fuente]({url}))" if url else " *(interpretación)*"


def render_card(row: dict, inv: Investigacion, crit: Critica) -> str:
    verdict = {"aprobar": "✅ Aprobada", "vigilar": "👀 Vigilar", "descartar": "❌ Descartada"}[crit.veredicto]
    out = [f"## {row['name']} ({row['ticker']}) — {verdict}", "",
           f"Screening: **{row['status']}** · descuento medio {row['score']} % frente al sector · PER {row['pe']} · "
           f"EV/EBITDA {row['ev_ebitda']} · deuda neta/EBITDA {row['net_debt_ebitda']} · {row['above_sma_pct']:+} % sobre SMA50", "",
           f"**Tesis.** {inv.tesis}", "", f"**Por qué está barata** ({inv.temporal_o_estructural}):"]
    out += [f"- {s.texto}{_link(s.fuente)}" for s in inv.por_que_barata]
    out += ["", "**Disparadores:**"]
    out += [f"- {d.evento} — {d.plazo}, probabilidad {d.probabilidad}{_link(d.fuente)}" for d in inv.disparadores]
    out += ["", "**Objeciones del crítico:**"]
    out += [f"- [{o.gravedad} · {o.tipo}] {o.texto}{_link(o.fuente)}" for o in crit.objeciones]
    out += ["", f"**Sobre los disparadores.** {crit.sobre_disparadores}", "",
            f"**Veredicto.** {crit.motivo_veredicto}", "", f"**La tesis queda invalidada si:** {inv.invalidacion}", "",
            "**Datos contrastados:**"]
    out += [f"- {c.dato}: screening {c.screening} · otra fuente {c.otra_fuente} {'✓' if c.coincide else '✗ NO COINCIDE'}{_link(c.fuente)}"
            for c in inv.datos_verificados]
    return "\n".join(out)


@lru_cache(maxsize=1)
def _service():
    from src.config import load_config  # import diferido: solo hace falta al cerrar y en el seguimiento
    from src.pipeline import build_market_service
    from src.settings import PROJECT_ROOT
    return build_market_service(load_config(PROJECT_ROOT / "config.yaml"), load_settings())


def _last_close(ticker: str) -> float | None:
    try:
        return round(float(_service().get_close(ticker).close.dropna().iloc[-1]), 4)
    except Exception as exc:  # sin precio no se bloquea el cierre
        logger.warning("Sin precio de %s: %s", ticker, exc)
        return None


def close(folder: Path, registry: Path) -> tuple[Path, list[dict]]:
    st = status(folder)
    if not st["complete"]:
        raise ValueError(f"Faltan respuestas válidas: {', '.join(st['waiting_for'])}")
    screen = json.loads((folder / "screening.json").read_text(encoding="utf-8"))
    cards, entries = [], []
    benchmark = _last_close(BENCHMARK)
    for row in screen["rows"]:
        inv = _load_response(folder, row["ticker"], "investigador")[1]
        crit = _load_response(folder, row["ticker"], "critico")[1]
        cards.append(render_card(row, inv, crit))  # type: ignore[arg-type]
        entries.append({"fecha": date.today().isoformat(), "ticker": row["ticker"], "nombre": row["name"],
                        "estado_screening": row["status"], "veredicto": crit.veredicto,  # type: ignore[union-attr]
                        "precio": _last_close(row["ticker"]) or row["close"], "divisa": row["currency"], "precio_iwda": benchmark,
                        "descuento_sector_pct": row["score"], "invalidacion": inv.invalidacion, "carpeta": folder.name})  # type: ignore[union-attr]
    header = (f"# Fichas de valor · {screen['generated_at'][:10]}\n\nEnergía y materias primas. Investigador + crítico por empresa. "
              "Las aprobadas y las vetadas quedan en `data/valor_registro.csv` para compararlas con IWDA dentro de unos meses.\n")
    path = folder / "fichas.md"
    path.write_text(header + "\n\n---\n\n".join([""] + cards) + "\n", encoding="utf-8")
    new = not registry.exists()
    with registry.open("a", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=REGISTRY_COLUMNS)
        if new:
            writer.writeheader()
        writer.writerows(entries)
    return path, entries


def follow_up(registry: Path) -> list[dict]:
    """Rentabilidad de cada registro desde su fecha, frente a IWDA en el mismo periodo (en divisa local, sin comisiones)."""
    with registry.open(encoding="utf-8") as fh:
        rows = list(csv.DictReader(fh))
    bench_now = _last_close(BENCHMARK)
    out = []
    for r in rows:
        now = _last_close(r["ticker"])
        ret = (now / float(r["precio"]) - 1) * 100 if now and r["precio"] else None
        bench = (bench_now / float(r["precio_iwda"]) - 1) * 100 if bench_now and r["precio_iwda"] else None
        out.append({**r, "precio_actual": now, "rentabilidad_pct": ret, "iwda_pct": bench,
                    "diferencia_pct": ret - bench if ret is not None and bench is not None else None})
    return out


def _pct(v: float | None) -> str:
    return "—" if v is None else f"{v:+.1f} %".replace(".", ",")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m src.valor_fichas", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("preparar", help="Peticiones para los agentes a partir del último screening de valor")
    p.add_argument("--vigilar", type=int, default=2, help="Cuántas empresas en vigilancia se analizan además de las candidatas")
    sub.add_parser("estado", help="Estado de las respuestas (JSON)").add_argument("dir", type=Path)
    sub.add_parser("cerrar", help="Fichas y alta en el registro").add_argument("dir", type=Path)
    sub.add_parser("seguimiento", help="Aprobadas y vetadas frente a IWDA")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    settings = load_settings()
    registry = settings.data_dir / "valor_registro.csv"
    try:
        if args.cmd == "preparar":
            folder = prepare(settings.data_dir, settings.runs_dir, args.vigilar)
            print(json.dumps(status(folder), ensure_ascii=False, indent=1))
        elif args.cmd == "estado":
            print(json.dumps(status(args.dir), ensure_ascii=False, indent=1))
        elif args.cmd == "cerrar":
            path, entries = close(args.dir, registry)
            print(f"Fichas: {path}\nRegistro: {registry}")
            for e in entries:
                print(f"  {e['ticker']:<10}{e['nombre'][:26]:<28}{e['estado_screening']:<11}{e['veredicto']:<10}{e['precio']} {e['divisa']}")
        else:
            if not registry.exists():
                print("Todavía no hay registros: cierra antes alguna carpeta de fichas.")
                return 0
            for r in follow_up(registry):
                print(f"{r['fecha']}  {r['ticker']:<10}{r['veredicto']:<10}{r['estado_screening']:<11}"
                      f"{_pct(r['rentabilidad_pct']):>10}  IWDA {_pct(r['iwda_pct']):>9}  diferencia {_pct(r['diferencia_pct']):>9}")
    except (ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
