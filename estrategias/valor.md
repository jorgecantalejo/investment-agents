# Screening de valor: energía y materias primas (fase pequeña del sistema multiagente)

Primer filtro, cuantitativo y reproducible, de un sistema de agentes que busca empresas infravaloradas. Las candidatas pasan
después a dos agentes: un **investigador** (por qué está barata y qué podría hacerla subir) y un **crítico** con veto.

```
python -m src.main --valor                         # reports/valor_AAAA-MM-DD.csv y data/runs/valor_*.json
python -m src.main --valor --tickers XOM,TTE.PA    # prueba (la mediana del sector no es comparable)
```

## Universo

Acciones del universo VCP (`vcp_universo.csv`) cuyo sector en el CSV menciona energía, materiales, acero, química, petróleo,
minería o metales, confirmadas con el sector de Yahoo: solo **Energy** y **Basic Materials**. Las eléctricas que el CSV
etiqueta como «Energy» quedan fuera (`fuera_sector`).

## Condiciones (src/quant/valor.py, `ValorParams`)

| Condición | Regla |
|---|---|
| Barata | PER (esperado; si no hay, el actual) o EV/EBITDA al menos un 20 % bajo la mediana de su sector (≥ 5 empresas con dato) |
| Datos coherentes | Si una métrica sale barata y la otra un 20 % más cara que el sector, se descarta: suele ser un dato erróneo |
| Caja | Flujo de caja libre positivo |
| Deuda | Deuda neta / EBITDA < 3 |
| Tendencia | Cierre sobre la SMA50: barata **y** empezando a subir; barata a secas suele seguir cayendo |
| Liquidez | ≥ 5 M de negociación media diaria (50 sesiones) |

Estados: **candidata** (cumple todo; las 5 de mayor descuento medio van a los agentes), **vigilar** (cumple todo salvo la
tendencia), **descartada**, **fuera_sector**, **sin_datos**.

Avisos sin descartar: PER esperado > 10 % sobre el actual (el consenso espera menos beneficio: en cíclicas un PER bajo
puede ser el pico del ciclo) y divisa contable distinta de la de cotización.

## Límites conocidos

- Fundamentales de Yahoo (`info`): huecos y errores ocasionales. Revisar a mano las candidatas antes de darles crédito.
- Mediana del sector sobre unas 30 empresas de EE. UU. y Europa juntas: comparación gruesa, sin distinguir subsector.
- Es una foto: no compara con la valoración histórica de cada empresa.

## Evaluación de la fase pequeña (3 semanas desde 2026-12-14)

Pasa a la fase 2 si cada semana hay candidatas con datos correctos, el crítico descarta con motivos verificables, las fichas
aportan algo más que un resumen rápido y cada ejecución tarda menos de ~30 min. Las aprobadas se registran como compra
simulada (`python -m src.cartera comprar`) y las vetadas aparte, como grupo de control.

## Agentes (skill `/valor`, src/valor_fichas.py)

```
python -m src.valor_fichas preparar [--vigilar 2]   # peticiones en data/valor/AAAA-MM-DD/requests
python -m src.valor_fichas estado DIR               # valida las respuestas JSON
python -m src.valor_fichas cerrar DIR               # fichas.md y alta en data/valor_registro.csv
python -m src.valor_fichas seguimiento              # aprobadas y vetadas frente a IWDA desde su fecha
```

Se analizan las candidatas (hasta 5) y las 2 primeras en vigilancia. Investigador y crítico son subagentes con como
mucho 6 búsquedas cada uno; el investigador contrasta PER y deuda con otra fuente. El crítico no puede aprobar con una
objeción de gravedad alta. Las aprobadas **no** van a `cartera` (sus stops son los del VCP, para operaciones de semanas):
aprobadas y vetadas quedan en el registro con su precio y el de IWDA, y las vetadas sirven de grupo de control.

## Diario

**Semana 1 (2026-12-14).** Primera ejecución: 70 preseleccionadas, 55 del sector, **1 candidata** (Buzzi, BZU.MI) y 15 en vigilancia:
energía y materiales llevaban semanas corrigiendo (42 de 55 bajo la SMA50).

Agentes: Buzzi → vigilar (caja neta ~1.100 M€ y recompras, pero beneficio a la baja en EE. UU.; esperar la guía de 2027,
marzo); Repsol y LyondellBasell → descartar (beneficio de pico de ciclo). Cinco datos de Yahoo no coincidían con otra
fuente (>15 %). **Lección:** el PER esperado de Yahoo en cíclicas extrapola el pico (LYB 7,4 frente a 11-12 con el
consenso actual); candidata a mejora del filtro si se repite en las semanas 2 y 3. Coste: ~60k tokens y ~1 min por agente.
