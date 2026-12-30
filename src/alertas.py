"""Alerta de oportunidades VCP durante la sesión: screening con el precio en directo y el volumen del día estimado.

Avisa (por pantalla y, con --enviar, por email) de los candidatos en «Entrada posible» que no están en cartera,
una sola vez por empresa y ruptura. No guarda el screening: la web sigue usando el del cierre.

  python -m src.alertas                    # comprobar ahora, solo por pantalla
  python -m src.alertas --mercado Europa --enviar
  python -m src.alertas --mercado "EE. UU." --enviar

Avisos de nivel y recordatorios (privados, en data/alertas_niveles.json; los manda publish_site.sh cada mañana
con --solo-niveles --enviar, porque a las 17:00 el equipo suele estar suspendido):
  [{"ticker": "IUSQ.DE", "nombre": "IUSQ", "precio": 100, "nota": "Adelantar 2 tramos"},
   {"fecha": "2027-01-15", "nombre": "Primer tramo", "nota": "Invertir 2.500 €"}]
  Cada aviso se manda una sola vez: el de precio cuando el mínimo del día toca el nivel; el de fecha desde ese día.

Email por SMTP (Gmail / Google Workspace con contraseña de aplicación), en .env:
  ALERT_SMTP_USER, ALERT_SMTP_PASSWORD, ALERT_TO (opcional: ALERT_SMTP_HOST, ALERT_SMTP_PORT)
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import smtplib
import sys
from datetime import date, datetime
from email.message import EmailMessage
from pathlib import Path

from src.cartera.book import Book
from src.config import load_config
from src.models import VcpCandidate, VcpScreenResult
from src.pipeline import build_market_service
from src.quant.vcp_snapshot import build_vcp_screen, session_fraction
from src.settings import PROJECT_ROOT, load_settings

logger = logging.getLogger(__name__)

SITE_URL = "https://jorgecantalejo.github.io/investment-agents/vcp.html"
SYMBOL = {"USD": "$", "EUR": "€"}


def _fmt(value: float | None, ccy: str = "") -> str:
    if value is None:
        return "—"
    text = f"{value:,.2f}".replace(",", " ").replace(".", ",")
    return f"{text} {SYMBOL.get(ccy, ccy)}".strip()


def _eur(res: VcpScreenResult, r: VcpCandidate, value: float | None) -> str:
    e = res.in_eur(value, r.currency)
    return f" (≈ {_fmt(e, 'EUR')})" if e is not None else ""


def opportunities(res: VcpScreenResult, holdings: list[str], market: str | None) -> list[VcpCandidate]:
    return [r for r in res.rows if r.situation and r.situation.what.startswith("Entrada posible")
            and r.ticker not in holdings and (market is None or r.market == market)]


def describe(res: VcpScreenResult, r: VcpCandidate, estimated: bool) -> str:
    risk = (1 - r.stop / r.max_entry) * 100 if r.max_entry and r.stop else r.risk_pct
    vol = f"{r.breakout_volume_ratio * 100:.0f} %" if r.breakout_volume_ratio else "—"
    return "\n".join([
        f"{r.ticker} · {r.name} ({r.market})",
        f"  {r.situation.what} {r.situation.when}",
        f"  Precio ahora:     {_fmt(r.close, r.currency)}{_eur(res, r, r.close)}",
        f"  Pivote:           {_fmt(r.pivot, r.currency)}{_eur(res, r, r.pivot)}",
        f"  Compra máxima:    {_fmt(r.max_entry, r.currency)}{_eur(res, r, r.max_entry)}",
        f"  Stop loss:        {_fmt(r.stop, r.currency)}{_eur(res, r, r.stop)} · −{risk:.1f} % desde la compra máxima",
        f"  Volumen ruptura:  {vol} de la media de 50 sesiones" + (" (estimado para el día completo)" if estimated else ""),
        f"  {r.situation.why}",
        f"  Ficha: {SITE_URL}#c-{r.ticker}",
    ])


def level_key(item: dict) -> str:
    return f"nivel|{item['ticker']}|{item['precio']}" if "precio" in item else f"fecha|{item['fecha']}|{item['nombre']}"


def due_levels(items: list[dict], lows: dict[str, float], today: date, sent: set[str]) -> list[dict]:
    """Avisos por mandar: precio con el mínimo del día en el nivel o por debajo, o fecha ya cumplida; sin repetir."""
    due = []
    for item in items:
        if level_key(item) in sent:
            continue
        if "precio" in item:
            low = lows.get(item["ticker"])
            if low is not None and low <= item["precio"]:
                due.append({**item, "minimo": low})
        elif date.fromisoformat(item["fecha"]) <= today:
            due.append(item)
    return due


def describe_level(item: dict) -> str:
    if "precio" in item:
        head = f"{item['nombre']} ({item['ticker']}) ha tocado {_fmt(item['precio'])} · mínimo de hoy {_fmt(item['minimo'])}"
    else:
        head = f"Recordatorio {item['fecha']}: {item['nombre']}"
    return f"{head}\n  {item.get('nota', '')}".rstrip()


def day_lows(tickers: list[str]) -> dict[str, float]:
    import yfinance as yf

    lows = {}
    for t in tickers:
        try:
            hist = yf.Ticker(t).history(period="5d").dropna(subset=["Low"])  # antes de la apertura, la fila de hoy viene vacía
            if not hist.empty:
                lows[t] = float(hist["Low"].iloc[-1])
        except Exception as exc:  # noqa: BLE001 - un fallo de datos no debe tumbar las alertas VCP
            logger.warning("Sin precio de %s: %s", t, exc)
    return lows


def check_levels(data_dir: Path, enviar: bool, today: date) -> None:
    path = data_dir / "alertas_niveles.json"
    if not path.exists():
        return
    items = json.loads(path.read_text(encoding="utf-8"))
    sent_path = data_dir / "alertas_enviadas.json"
    sent = set(json.loads(sent_path.read_text(encoding="utf-8"))) if sent_path.exists() else set()
    lows = day_lows(sorted({i["ticker"] for i in items if "precio" in i and level_key(i) not in sent}))
    due = due_levels(items, lows, today, sent)
    if not due:
        print(f"{today} · niveles: nada que avisar" + "".join(f" · {t} mínimo {_fmt(v)}" for t, v in lows.items()))
        return
    body = "\n\n".join(describe_level(i) for i in due)
    print(f"{today} · niveles:\n{body}")
    if enviar:
        send_email(f"Aviso de inversión: {', '.join(i['nombre'] for i in due)}", body)
        sent_path.write_text(json.dumps(sorted(sent | {level_key(i) for i in due}), indent=1), encoding="utf-8")
        print("Email de niveles enviado")


def send_email(subject: str, body: str) -> None:
    user, password = os.getenv("ALERT_SMTP_USER"), os.getenv("ALERT_SMTP_PASSWORD")
    if not user or not password:
        raise RuntimeError("Faltan ALERT_SMTP_USER y ALERT_SMTP_PASSWORD en .env")
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, user, os.getenv("ALERT_TO") or user
    msg.set_content(body)
    with smtplib.SMTP(os.getenv("ALERT_SMTP_HOST", "smtp.gmail.com"), int(os.getenv("ALERT_SMTP_PORT", "587")), timeout=30) as smtp:
        smtp.starttls()
        smtp.login(user, password)
        smtp.send_message(msg)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mercado", help="Solo este mercado («Europa» o «EE. UU.»); por defecto, todos")
    parser.add_argument("--enviar", action="store_true", help="Mandar el email (y recordar lo avisado)")
    parser.add_argument("--solo-niveles", action="store_true", help="Revisar solo los avisos de nivel y recordatorios")
    parser.add_argument("--prueba-email", action="store_true", help="Mandar un email de prueba y salir")
    args = parser.parse_args(argv)
    settings = load_settings()
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(name)s: %(message)s")
    if args.prueba_email:
        send_email("Alertas VCP: prueba", "Si lees esto, el envío de alertas funciona.")
        print("Email de prueba enviado")
        return 0
    if args.solo_niveles:
        check_levels(settings.data_dir, args.enviar, date.today())
        return 0
    config = load_config(PROJECT_ROOT / "config.yaml")
    cfg = config.vcp_screen
    if args.mercado and args.mercado not in cfg.markets:
        parser.error(f"Mercado desconocido: {args.mercado} (hay: {', '.join(cfg.markets)})")
    now = datetime.now().astimezone()
    open_markets = {m: f for m, c in cfg.markets.items() if (f := session_fraction(c, now)) is not None}
    if args.mercado and args.mercado not in open_markets:
        print(f"{args.mercado}: el mercado está cerrado ahora; se usa el último cierre")
    res = build_vcp_screen(cfg, build_market_service(config, settings, use_cache=False), PROJECT_ROOT, intraday=True)
    if res.error:
        print(f"Screening con errores: {res.error}", file=sys.stderr)
        return 1
    found = opportunities(res, Book.open_tickers(settings.data_dir / "cartera.json"), args.mercado)
    sent_path = settings.data_dir / "alertas_enviadas.json"
    sent = set(json.loads(sent_path.read_text(encoding="utf-8"))) if sent_path.exists() else set()
    new = [r for r in found if f"{r.ticker}|{r.breakout_date}" not in sent]
    stamp = f"{now:%Y-%m-%d %H:%M}"
    if not found:
        print(f"{stamp} · sin oportunidades{' en ' + args.mercado if args.mercado else ''}")
        return 0
    body = "\n\n".join(describe(res, r, r.market in open_markets) for r in found)
    print(f"{stamp} · {len(found)} oportunidad(es), {len(new)} sin avisar\n\n{body}")
    if args.enviar and new:
        text = "\n\n".join(describe(res, r, r.market in open_markets) for r in new)
        text += ("\n\nVolumen y precio en directo, con la sesión abierta: confirma en el gráfico antes de comprar. "
                 "Si el S&P 500 está en régimen bajista, la mayoría de las rupturas fallan.")
        send_email(f"Oportunidad VCP: {', '.join(r.ticker for r in new)}", text)
        sent_path.write_text(json.dumps(sorted(sent | {f"{r.ticker}|{r.breakout_date}" for r in new}), indent=1), encoding="utf-8")
        print("\nEmail enviado")
    return 0


if __name__ == "__main__":
    sys.exit(main())
