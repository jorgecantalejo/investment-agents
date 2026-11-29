"""Regenera el universo del screening VCP (estrategias/vcp_universo.csv) a partir de las listas de Wikipedia.

Índices: S&P 500 y Nasdaq-100 (EE. UU.); DAX, CAC 40, IBEX 35, FTSE MIB, AEX y Euro Stoxx 50 (Europa).
Los tickers quedan en formato Yahoo Finance. Revisa el diff antes de hacer commit: Wikipedia puede ir por detrás de los
cambios de composición o cambiar el formato de sus tablas.

Uso: .venv/bin/python scripts/build_vcp_universe.py [--out RUTA]
"""

from __future__ import annotations

import argparse
import csv
import io
import sys
from pathlib import Path

import pandas as pd
import requests

OUT = Path(__file__).resolve().parent.parent / "estrategias" / "vcp_universo.csv"
HEADERS = {"User-Agent": "Mozilla/5.0 (investment-agents; universo VCP)"}
# índice → (página de Wikipedia, mercado, columna del nombre, columna del sector, filas mínimas esperadas)
INDICES = {
    "S&P 500": ("List_of_S%26P_500_companies", "EE. UU.", "Security", "GICS Sector", 490),
    "Nasdaq-100": ("List_of_NASDAQ-100_companies", "EE. UU.", "Company", "ICB Industry", 95),
    "DAX": ("DAX", "Europa", "Company", "Prime Standard Sector", 40),
    "CAC 40": ("CAC_40", "Europa", "Company", "Sector", 40),
    "IBEX 35": ("IBEX_35", "Europa", "Company", "Sector", 35),
    "FTSE MIB": ("FTSE_MIB", "Europa", "Company", "ICB Sector", 40),
    "AEX": ("AEX_index", "Europa", "Company", "ICB Sector", 25),
    "Euro Stoxx 50": ("EURO_STOXX_50", "Europa", "Name", "Sector", 50),
}


def _column(table: pd.DataFrame, prefix: str) -> str | None:
    """Primera columna cuyo nombre empieza por `prefix` (Wikipedia añade notas como 'ICB Industry[2]')."""
    return next((str(c) for c in table.columns if str(c).startswith(prefix)), None)


def fetch_index(page: str, name_col: str, sector_col: str, min_rows: int) -> pd.DataFrame:
    html = requests.get(f"https://en.wikipedia.org/wiki/{page}", headers=HEADERS, timeout=30)
    html.raise_for_status()
    for table in pd.read_html(io.StringIO(html.text)):
        ticker = _column(table, "Ticker") or _column(table, "Symbol")
        name, sector = _column(table, name_col), _column(table, sector_col)
        if ticker and name and len(table) >= min_rows:
            out = table[[ticker, name] + ([sector] if sector else [])].copy()
            out.columns = ["ticker", "nombre"] + (["sector"] if sector else [])
            return out
    raise ValueError(f"No se encontró la tabla de componentes en {page} (¿ha cambiado el formato?)")


def build() -> list[dict[str, str]]:
    rows: dict[str, dict[str, str]] = {}
    for index, (page, market, name_col, sector_col, min_rows) in INDICES.items():
        table = fetch_index(page, name_col, sector_col, min_rows)
        for rec in table.to_dict("records"):
            ticker = str(rec["ticker"]).strip().upper()
            if market == "EE. UU.":
                ticker = ticker.replace(".", "-")  # BRK.B → BRK-B en Yahoo
            row = rows.setdefault(ticker, {"ticker": ticker, "nombre": str(rec["nombre"]).strip(), "mercado": market,
                                           "sector": str(rec.get("sector") or "").strip(), "indices": ""})
            row["indices"] = ";".join(filter(None, [row["indices"], index]))
        print(f"{index:<14} {len(table):>4} componentes", file=sys.stderr)
    return sorted(rows.values(), key=lambda r: (r["mercado"] != "EE. UU.", r["ticker"]))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, default=OUT)
    args = parser.parse_args()
    rows = build()
    with args.out.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.DictWriter(fh, fieldnames=["ticker", "nombre", "mercado", "sector", "indices"])
        writer.writeheader()
        writer.writerows(rows)
    by_market = pd.Series([r["mercado"] for r in rows]).value_counts().to_dict()
    print(f"{len(rows)} empresas únicas {by_market} → {args.out}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())
