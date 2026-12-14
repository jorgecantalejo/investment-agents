---
name: valor
description: Ciclo semanal del screening de valor (energía y materias primas) con agentes: filtro cuantitativo, un investigador y un crítico por empresa en paralelo, fichas y registro para medir frente a IWDA. Usar cuando el usuario pida lanzar el screening de valor, los agentes de valor o las fichas de la semana.
argument-hint: "[--vigilar N] [seguimiento]"
allowed-tools: Bash(.venv/bin/python -m src.main --valor*), Bash(.venv/bin/python -m src.valor_fichas *), Bash(date *), Bash(ls *), Read, Agent
---

# /valor — oportunidades de valor con investigador y crítico

Fase pequeña del sistema multiagente (ver `estrategias/valor.md`). Python filtra, prepara las peticiones y valida;
los subagentes solo escriben JSON. Tú no escribes las respuestas.

Argumentos: `$ARGUMENTS`. Si es `seguimiento`, ejecuta solo `.venv/bin/python -m src.valor_fichas seguimiento`,
muestra la tabla y resume aprobadas frente a vetadas frente a IWDA. Fin.

## 1. Filtro

`.venv/bin/python -m src.main --valor --log-level WARNING` (timeout amplio). Si falla, muestra el error y para.

## 2. Preparar

`.venv/bin/python -m src.valor_fichas preparar [--vigilar N]` (por defecto 2). Devuelve la carpeta (`dir`) y las
etiquetas (`TICKER.investigador`, `TICKER.critico`).

## 3. Investigadores (en paralelo)

En **un solo mensaje**, un subagente `general-purpose` por cada `TICKER.investigador` con este prompt:

> Eres el agente «<TICKER>.investigador» de un sistema de análisis de inversión. Lee la petición completa en
> `<DIR>/requests/<TICKER>_investigador.md` y sigue exactamente sus instrucciones y reglas: como mucho 6 búsquedas web,
> fuentes reales con URL, nada inventado, textos en español. Escribe **solo JSON válido** en la ruta que indica y
> comprueba con el comando de estado que queda `answered`. No modifiques ningún otro fichero. Responde solo con una
> línea: temporal/estructural y la tesis en una frase.

## 4. Críticos (en paralelo, cuando estén todos los investigadores)

Comprueba con `.venv/bin/python -m src.valor_fichas estado <DIR>` que los investigadores están `answered` (relanza los
`invalid` con su `error`). Después, en un solo mensaje, un subagente por cada `TICKER.critico` con el mismo prompt
cambiando «investigador» por «critico» y la línea final por: «el veredicto y su motivo en una frase».

## 5. Cerrar

Cuando `complete` sea true: `.venv/bin/python -m src.valor_fichas cerrar <DIR>`. Si un agente falla dos veces con la
misma etiqueta, díselo al usuario en lugar de escribir tú la respuesta.

Presenta: ruta de `fichas.md`, tabla breve (empresa, estado del screening, veredicto, motivo en una línea) y cualquier
dato marcado como «NO COINCIDE». Recuerda que las aprobadas quedan registradas para medirlas, no son orden de compra.
