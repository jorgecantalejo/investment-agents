#!/usr/bin/env bash
# Regenera la web (docs/) y la publica en GitHub Pages: commit + push de docs/ únicamente.
# Sin LLM ni búsquedas: usa el último análisis semanal guardado, lanza el screening VCP y recalcula las estrategias y los factores del oro.
# Pensado para cron a diario tras el cierre de Xetra, y tras cada análisis semanal.
# Uso: scripts/publish_site.sh
set -euo pipefail
PROJECT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_DIR"
# Si el screening falla, la web publica el último completo que haya guardado
"$PROJECT_DIR/.venv/bin/python" -m src.main --vcp || echo "Screening VCP con errores: la web usará el último completo"
"$PROJECT_DIR/.venv/bin/python" -m src.main --site
# Cartera de seguimiento (privada: data/ y reports/ no se suben)
"$PROJECT_DIR/.venv/bin/python" -m src.cartera || echo "Cartera con errores: revisa python -m src.cartera"
# Avisos de nivel y recordatorios por email (privados: data/alertas_niveles.json)
"$PROJECT_DIR/.venv/bin/python" -m src.alertas --solo-niveles --enviar || echo "Avisos de nivel con errores: revisa python -m src.alertas --solo-niveles"
git add docs
if git diff --cached --quiet -- docs; then
  echo "Sin cambios en docs/: nada que publicar"
  exit 0
fi
git commit -q -m "Actualizar web $(date '+%F %H:%M')" -- docs
git push -q origin HEAD
echo "Web publicada"
