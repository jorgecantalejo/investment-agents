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

Primera ejecución (2026-12-14): 70 preseleccionadas, 55 del sector, **1 candidata** (Buzzi, BZU.MI) y 15 en vigilancia:
energía y materiales llevaban semanas corrigiendo (42 de 55 bajo la SMA50).
