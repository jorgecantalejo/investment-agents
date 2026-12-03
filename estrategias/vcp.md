# Acciones · Screening de patrones VCP (Mark Minervini)

Screening experimental. Busca acciones de **EE. UU. y Europa** en tendencia alcista fuerte que consolidan formando un
**patrón de contracción de volatilidad (VCP)**: retrocesos cada vez más pequeños, con el volumen secándose, justo debajo
de una resistencia (el **pivote**). Da una lista de candidatos con su pivote y su stop. **No es una señal de compra:**
cada candidato hay que revisarlo en el gráfico.

- Implementación de referencia: `src/quant/vcp.py` (reglas) y `src/quant/vcp_snapshot.py` (universo, descarga y CSV).
- Parámetros: `vcp_screen` en `config.yaml` (los valores de este documento son los de por defecto).
- Universo: [`vcp_universo.csv`](vcp_universo.csv), que se regenera con `scripts/build_vcp_universe.py`.
- Web: página `vcp.html`, con el último screening completo.
- TradingView: [`vcp.pine`](vcp.pine).

> Aviso: documento informativo y educativo. No es asesoramiento financiero.

---

## 1. Uso

```bash
python -m src.main --vcp                          # todo el universo → reports/vcp_AAAA-MM-DD.csv y data/runs/vcp_<id>.json
python -m src.main --vcp --tickers NVDA,SAP.DE    # prueba con pocos tickers → reports/vcp_AAAA-MM-DD_prueba.csv (no se publica)
python -m src.main --site                         # la web toma el último screening completo
.venv/bin/python scripts/build_vcp_universe.py    # regenera el universo desde Wikipedia (revisa el diff antes del commit)
```

Las velas se descargan por lotes de 100 tickers y se guardan en la caché de precios (`data.price_cache_ttl_hours`). Si
se repite el screening el mismo día, solo se descarga lo que no esté en caché.

## 2. Universo

Unas 700 acciones únicas, en formato de Yahoo Finance:

| Mercado | Índices | Acciones |
|---|---|---|
| EE. UU. | S&P 500, Nasdaq-100 | ~518 |
| Europa | DAX, CAC 40, IBEX 35, FTSE MIB, AEX, Euro Stoxx 50 | ~182 |

Por qué este universo:

- **El VCP necesita un universo amplio.** En cada momento solo una pequeña parte del mercado está en una base tensa.
  Con 80 acciones no saldría casi nada.
- **Grandes y medianas empresas líquidas.** Son las que tienen volumen fiable y se pueden operar en Trade Republic.
  Minervini también opera valores pequeños, pero con yfinance los datos de estos son peores y el diferencial de compra
  y venta se come el beneficio.
- **El FTSE 100 se deja fuera** porque cotiza en peniques (GBp), lo que complica los umbrales de negociación.

La fuerza relativa se mide **dentro de cada mercado**: una acción europea se compara con las europeas. Así no se mezclan
divisas ni las diferencias entre las bolsas de cada lado.

## 3. Reglas exactas (sobre el cierre diario)

### Paso 1 · Trend Template (todas deben cumplirse)

| # | Regla |
|---|---|
| 1 | Cierre > SMA50 > SMA150 > SMA200 |
| 2 | SMA200 más alta que hace 22 sesiones (un mes) |
| 3 | Cierre al menos un 30 % por encima del mínimo de 52 semanas |
| 4 | Cierre como mucho un 25 % por debajo del máximo de 52 semanas |
| 5 | Fuerza relativa ≥ percentil 70 de su mercado |
| — | Liquidez: negociación media de 50 sesiones ≥ 5 millones al día en su divisa (si no, «Poco líquida») |

**Fuerza relativa** = 40 % × rentabilidad de 3 meses + 20 % × 6 meses + 20 % × 9 meses + 20 % × 12 meses, al estilo del
RS Rating de IBD. Después se convierte en percentil dentro del mercado: 100 = la más fuerte.

### Paso 2 · Detección del VCP

1. **Base.** Empieza en el máximo de las últimas 130 sesiones (unos 6 meses), que tiene que ser de hace al menos 20
   sesiones (4 semanas). Si el máximo es más reciente, la acción está marcando máximos y todavía no hay base.
2. **Contracciones.** Un máximo de giro es el máximo de una ventana de ±5 sesiones. Cada contracción va de un máximo
   de giro al mínimo anterior al siguiente máximo de giro. La profundidad se mide con los máximos y mínimos diarios.
   Los retrocesos de menos del 2 % se funden con la contracción siguiente, porque son ruido.
3. **Validez.** Se toma el último tramo de contracciones en el que cada una mide **como mucho el 90 %** de la anterior
   (un 7 % → 7 % no es una contracción). Tiene que cumplir:
   - al menos **2 contracciones** (máximo 6);
   - la primera, de **35 % como mucho**;
   - la última, de **10 % como mucho** (tiene que estar tensa);
   - **volumen seco**: el volumen medio de la última contracción, menor que el de la primera.
4. **Pivote** = máximo desde el inicio de la última contracción. **Stop** = mínimo de la última contracción.
   **Riesgo** = distancia del pivote al stop, en %.

### Paso 3 · Estado

| Estado | Condición |
|---|---|
| **Ruptura** | En las últimas 5 sesiones cerró por encima del pivote y sigue a menos de un 5 % por encima. Se indica el volumen del día de la ruptura frente a la media de 50 sesiones; ≥ 1,4× confirma la ruptura. |
| **Cerca del pivote** | VCP válido y cierre como mucho un 5 % por debajo del pivote. Es la lista de vigilancia principal. |
| En formación | VCP válido, pero el cierre está a más de un 5 % del pivote |
| Extendida | Ya rompió y está a más de un 5 % por encima del pivote: comprar ahí empeora la relación entre el stop y la entrada |
| Sin patrón | Supera el Trend Template pero no tiene un VCP válido (se indica el motivo). Incluye las rupturas fallidas: rompió y volvió bajo el pivote. |
| Fuera de tendencia | No supera el Trend Template (se indica qué criterios fallan) |
| Poco líquida / Sin datos | Negociación insuficiente, o menos de un año de historia o error de descarga |

**Qué hacer, cuándo y por qué.** Cada candidato lleva una nota breve (también en el CSV: `que_hacer`, `cuando`,
`por_que`). Una ruptura con volumen solo es «Entrada posible» si, desde el cierre actual, el stop queda como mucho un
8 % por debajo (`max_entry_risk_pct`) y no ha habido después ninguna bajada con volumen ≥ 1,4× la media (posible venta
institucional). Si falla algo de eso, la nota dice «Esperar un retroceso al pivote» e indica el precio máximo de
compra para no arriesgar más de ese 8 %. Si ni comprando en el pivote el stop queda dentro de ese 8 %, la nota dice «No entrar». Una ruptura sin volumen es «Esperar», y cerca del pivote, «Vigilar y tener la
orden preparada».

**Precio máximo de compra** (`precio_max_compra` en el CSV, «Compra máxima» en la web): el menor entre el pivote + 5 %
y el precio al que el stop queda un 8 % por debajo. Es el límite de la orden limitada. Si sale por debajo del pivote,
no hay entrada aceptable («No entrar» o «Vigilar, sin entrada por ahora»).

**Ninguna acción se descarta sin dejar rastro.** El CSV tiene una fila por cada acción del universo, con su estado,
el motivo y la fecha de extracción. Si un dato no aplica a ese estado, la celda va vacía.

### Ajustes tras el primer screening completo (29-nov-2026)

Con la primera versión (base mínima de 15 sesiones y contracciones simplemente decrecientes) salieron 16 candidatos.
Varios no eran VCP: contracciones casi iguales (Air Products 7,0 % → 7,0 %, Marriott 6,4 % → 6,1 %) y siete bases de
solo 16 sesiones, pausas cortas tras el máximo de principios de noviembre. Se exigió que cada contracción mida como
mucho el 90 % de la anterior y una base de al menos 20 sesiones. Estos umbrales se eligieron viendo esos resultados y
no hay backtest que los valide.

## 4. Checklist antes de actuar sobre un candidato

1. **Mira el gráfico** (el de la web o TradingView con `vcp.pine`). ¿Se ven las contracciones de izquierda a derecha,
   cada una más pequeña? ¿El lado derecho está tenso, con velas pequeñas?
2. **Mercado.** Minervini solo compra rupturas con el mercado general en tendencia alcista. Consulta la página del
   S&P 500: si la estrategia de régimen está al 0 %, la mayoría de las rupturas fallan.
3. **Noticias.** Comprueba que no hay resultados en los próximos días y que la subida no se debe a una OPA o a una
   noticia puntual.
4. **Entrada.** Solo en la ruptura del pivote, idealmente con volumen ≥ 1,4× la media. No antes.
5. **Stop y tamaño.** El stop es el mínimo de la última contracción. Si el riesgo pasa del 8-10 %, el patrón no está lo
   bastante tenso. El tamaño lo da tu regla de riesgo (por ejemplo, el 1 % del capital ÷ la distancia al stop). La web
   no muestra importes.
6. **Ruptura fallida.** Si el precio vuelve bajo el pivote poco después de romper, Minervini sale rápido sin esperar al
   stop.
7. **Acciones en dólares desde un bróker en euros** (Trade Republic). El patrón se analiza en dólares, porque es ahí
   donde se forma; pasarlo a euros le añadiría el ruido de la divisa. La web pone bajo el pivote y el stop un
   «≈ X €» al último cierre de EUR/USD: es solo orientativo y se mueve cada día con el cambio. La señal es un cierre en
   dólares por encima del pivote. El stop en euros se coloca al mismo % de riesgo bajo el precio real de compra
   (`stop € = compra € × (1 − riesgo %)`). El CSV trae las columnas `divisa`, `pivote_eur` y `stop_eur`.

## 5. Indicador para TradingView (Pine Script v5)

[`vcp.pine`](vcp.pine) aplica las mismas reglas sobre el gráfico **diario** de cualquier acción:

- colorea el fondo cuando se cumple el Trend Template, sin la fuerza relativa, que necesita todo el universo;
- dibuja las contracciones de la base con su profundidad;
- traza el pivote y el stop;
- marca las rupturas del pivote con volumen.

Para usarlo: TradingView → Editor de Pine → pegar el código → «Añadir al gráfico».

Diferencias conocidas con Python:

- TradingView usa precios sin ajustar por dividendos, así que las medias pueden diferir ligeramente.
- Los máximos de giro se confirman igual (±5 sesiones), pero si los datos de partida difieren, la base puede empezar en
  otra vela.

## 6. Limitaciones

- **Es una aproximación algorítmica a un patrón visual.** Algunos VCP claros a la vista quedan fuera, por ejemplo con
  una contracción intermedia algo mayor que la anterior. Y algunos candidatos no lo son al mirar el gráfico. Por eso
  la web enseña el gráfico de cada candidato.
- **No hay backtest.** A diferencia de las estrategias del oro y del S&P 500, aquí no hay resultados históricos: es una
  herramienta de selección, no un sistema completo de entradas y salidas.
- **Sesgo de supervivencia en el universo.** Los índices se toman con su composición actual: las empresas que salieron
  del índice no aparecen.
- **Sin filtro fundamental.** Minervini exige también crecimiento de beneficios y de ventas. Aquí no se aplica, porque
  los fundamentales de yfinance solo dan unos 4 años y a menudo con huecos. Conviene revisarlo a mano en los candidatos.
- **Datos de Yahoo Finance**, con retraso y algún error ocasional. Antes del cierre de cada mercado se descarta la vela
  del día, porque aún está incompleta.
