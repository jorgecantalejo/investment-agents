"""Cartera de seguimiento (simulada o real). Datos en data/cartera.json e informe privado en reports/cartera.html.

Ejemplos:
  python -m src.cartera                                     # actualizar y ver la cartera
  python -m src.cartera comprar ALLE 300                    # compra simulada de 300 € al precio de ahora
  python -m src.cartera comprar ALLE --real --precio 191,40 --acciones 2 --cambio 1,0817
  python -m src.cartera vender 3                            # vender todo al precio de ahora
  python -m src.cartera vender 3 --precio 205 --acciones 1  # venta parcial a un precio concreto
  python -m src.cartera stop 3 191,40                       # (reales) stop movido en Trade Republic
  python -m src.cartera borrar 3                            # eliminar un registro erróneo
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

from src.cartera.book import Book, Fill, Position, StopChange, Valuation, evaluate, summarize, today
from src.config import load_config
from src.config.models import VcpMarketConfig, VcpScreenConfig
from src.core.errors import ConfigError, MarketDataError
from src.market.providers.yfinance_provider import YFinanceProvider
from src.quant.trend_snapshot import drop_incomplete_bar
from src.quant.vcp_snapshot import load_latest, load_universe
from src.reporting.html import make_env
from src.settings import PROJECT_ROOT, load_settings

logger = logging.getLogger("src.cartera")

EU_SUFFIXES = (".DE", ".PA", ".AS", ".MI", ".MC", ".BR", ".LS", ".HE", ".VI", ".IR")
DEFAULT_FEE = 1.0


def _num(text: str) -> float:
    return float(text.replace(" ", "").replace(",", "."))


def _fmt(value: float | None, digits: int = 2) -> str:
    return "—" if value is None else f"{value:,.{digits}f}".replace(",", " ").replace(".", ",")


def _fmt_r(value: float) -> str:
    return f"{value:+.2f}R".replace(".", ",")


class Market:
    """Datos de mercado para la cartera: siempre frescos (son pocos tickers)."""

    def __init__(self, cfg: VcpScreenConfig) -> None:
        self.cfg = cfg
        self.provider = YFinanceProvider()
        self._fx: dict[str, pd.Series] = {}

    def market_for(self, ticker: str, market: str = "") -> VcpMarketConfig:
        if market in self.cfg.markets:
            return self.cfg.markets[market]
        europe = ticker.upper().endswith(EU_SUFFIXES)
        return next((m for m in self.cfg.markets.values() if (m.currency == "EUR") == europe), next(iter(self.cfg.markets.values())))

    def fx(self, currency: str) -> pd.Series | None:
        """Unidades de `currency` por 1 EUR, a diario; None si es EUR."""
        if currency == "EUR":
            return None
        if currency not in self._fx:
            self._fx[currency] = self.provider.get_close_history(f"EUR{currency}=X", "2y")
        return self._fx[currency]

    def bars(self, ticker: str, period: str = "2y") -> pd.DataFrame:
        return self.provider.get_ohlc_history(ticker, period)


def _describe(ticker: str, settings_runs: Path, cfg: VcpScreenConfig) -> dict:
    """Nombre, mercado, pivote y stop del último screening; si no está, del universo (sin pivote ni stop)."""
    vcp = load_latest(settings_runs)
    row = next((r for r in vcp.rows if r.ticker.upper() == ticker.upper()), None) if vcp else None
    if row is not None:
        return {"ticker": row.ticker, "name": row.name, "market": row.market, "pivot": row.pivot, "stop": row.stop, "status": row.status}
    try:
        meta = next((u for u in load_universe(PROJECT_ROOT / cfg.universe) if u["ticker"].upper() == ticker.upper()), None)
    except (OSError, ValueError):
        meta = None
    if meta:
        return {"ticker": meta["ticker"], "name": meta["nombre"], "market": meta["mercado"], "pivot": None, "stop": None, "status": None}
    return {"ticker": ticker.upper(), "name": "", "market": "", "pivot": None, "stop": None, "status": None}


def cmd_buy(args, book: Book, market: Market, runs_dir: Path) -> str:
    info = _describe(args.ticker, runs_dir, market.cfg)
    session = market.market_for(info["ticker"], info["market"])
    currency = session.currency
    stop = _num(args.stop) if args.stop else info["stop"]
    if stop is None:
        raise ValueError(f"{info['ticker']} no tiene stop en el último screening: indícalo con --stop")
    day = args.fecha or today()
    if args.precio:
        price = _num(args.precio)
    else:
        bars = market.bars(info["ticker"], "5d")
        price, day = float(bars["close"].iloc[-1]), args.fecha or f"{bars.index[-1]:%Y-%m-%d}"
    if args.cambio:
        fx = _num(args.cambio)
    else:
        series = market.fx(currency)
        fx = float(series.iloc[-1]) if series is not None else 1.0
    if args.acciones:
        shares = _num(args.acciones)
    elif args.euros:
        shares = _num(args.euros) * fx / price
        shares = round(shares, 4) if not args.real else int(shares)
    else:
        raise ValueError("Indica los euros a invertir o --acciones")
    if shares <= 0:
        raise ValueError("Con ese importe no llega para una acción entera: usa --acciones con fracciones o más euros")
    if stop >= price:
        raise ValueError(f"El stop ({_fmt(stop)}) debe quedar por debajo del precio de compra ({_fmt(price)})")
    pos = Position(id=book.next_id(), kind="real" if args.real else "simulada", ticker=info["ticker"], name=info["name"],
                   market=info["market"], currency=currency, pivot=info["pivot"], initial_stop=stop, note=args.nota or "",
                   buy=Fill(date=day, price=price, shares=shares, fx=fx, fee=args.comision, reason="Compra"))
    book.positions.append(pos)
    warn = ""
    if info["status"] not in (None, "ruptura", "cerca_pivote"):
        warn = f"\n  Ojo: en el último screening su estado es «{info['status']}», no es candidata a compra."
    elif info["pivot"] and price < info["pivot"]:
        warn = f"\n  Ojo: compras por debajo del pivote ({_fmt(info['pivot'])}): la regla es comprar solo tras la ruptura."
    sym = {"USD": "$", "EUR": "€"}.get(currency, currency)
    return (f"Registrada #{pos.id} ({pos.kind}): {str(shares).replace(".", ",")} acciones de {pos.ticker} a {_fmt(price)} {sym}"
            f" = {_fmt(pos.buy.eur)} € + {_fmt(pos.buy.fee)} € de comisión. Stop {_fmt(stop)} {sym}"
            f" · 1R = {_fmt(pos.risk_eur)} € · +2R {_fmt(pos.level(2))} · +3R {_fmt(pos.level(3))}.{warn}")


def cmd_sell(args, book: Book, market: Market) -> str:
    pos = book.find(args.ref)
    sold = sum(s.shares for s in pos.sells)
    shares = _num(args.acciones) if args.acciones else pos.buy.shares - sold
    if shares <= 0 or shares > pos.buy.shares - sold + 1e-9:
        raise ValueError(f"#{pos.id} tiene {pos.buy.shares - sold:g} acciones registradas sin vender")
    day = args.fecha or today()
    if args.precio:
        price = _num(args.precio)
    else:
        bars = market.bars(pos.ticker, "5d")
        price, day = float(bars["close"].iloc[-1]), args.fecha or f"{bars.index[-1]:%Y-%m-%d}"
    if args.cambio:
        fx = _num(args.cambio)
    else:
        series = market.fx(pos.currency)
        fx = float(series.iloc[-1]) if series is not None else 1.0
    pos.sells.append(Fill(date=day, price=price, shares=shares, fx=fx, fee=pos.buy.fee, reason=args.motivo or "Venta manual"))
    return f"Venta registrada en #{pos.id} {pos.ticker}: {str(shares).replace(".", ",")} acciones a {_fmt(price)}."


def cmd_stop(args, book: Book) -> str:
    pos = book.find(args.ref)
    if pos.kind == "simulada":
        raise ValueError("En las simuladas el stop lo mueven las reglas solas")
    pos.stop_changes.append(StopChange(date=args.fecha or today(), stop=_num(args.precio)))
    return f"Stop de #{pos.id} {pos.ticker} movido a {_fmt(pos.stop)}."


def cmd_delete(args, book: Book) -> str:
    pos = book.find(args.ref)
    book.positions.remove(pos)
    return f"Eliminada #{pos.id} {pos.ticker} ({pos.kind})."


def valuate(book: Book, market: Market) -> list[Valuation]:
    out = []
    for pos in book.positions:
        try:
            raw = market.bars(pos.ticker)
            session = market.market_for(pos.ticker, pos.market)
            complete, _ = drop_incomplete_bar(raw, session, datetime.now(ZoneInfo(session.exchange_tz)))
            out.append(evaluate(pos, complete, market.fx(pos.currency), live=raw))
        except MarketDataError as exc:
            out.append(Valuation(position=pos, fills=list(pos.sells), stop=pos.stop, shares_open=pos.buy.shares - sum(s.shares for s in pos.sells),
                                 error=str(exc)))
    return out


def open_positions_public(path: Path, cfg: VcpScreenConfig) -> list[dict]:
    """Posiciones reales abiertas para la web pública: solo ticker, fecha de compra y R (sin precios ni importes)."""
    book = load_book(path)
    real = Book(positions=[p for p in book.positions if p.kind == "real" and not p.sells_all()])
    if not real.positions:
        return []
    try:
        vals = valuate(real, Market(cfg))
    except Exception as exc:  # la web no debe caerse por la cartera
        logging.getLogger(__name__).warning("Cartera sin valorar para la web: %s", exc)
        vals = [Valuation(position=p, fills=[], stop=p.stop, shares_open=p.buy.shares, error=str(exc)) for p in real.positions]
    out = []
    for v in vals:
        p = v.position
        out.append({"ticker": p.ticker, "name": p.name, "buy_date": p.buy.date, "r": None if v.error else round(v.r_multiple, 2),
                    "last_date": v.last_date, "sessions": v.sessions})
    return sorted(out, key=lambda x: x["buy_date"])


def print_report(vals: list[Valuation]) -> None:
    if not vals:
        print("La cartera está vacía. Registra una compra con: python -m src.cartera comprar TICKER EUROS")
        return
    for kind in ("simulada", "real"):
        mine = [v for v in vals if v.position.kind == kind]
        if not mine:
            continue
        s = summarize(kind, vals)
        print(f"\n=== {s.label.upper()} · abiertas {s.open} · cerradas {s.closed}"
              + (f" · aciertos {s.wins}/{s.closed} · R medio {_fmt(s.avg_r)}" if s.closed else "")
              + f" · resultado cerrado {_fmt(s.realized_eur)} € · abierto {_fmt(s.open_eur)} €")
        for v in mine:
            p = v.position
            if v.error:
                print(f"  #{p.id} {p.ticker}: sin datos ({v.error})")
                continue
            state = f"cerrada {v.exit_date}" if v.closed else f"{_fmt(v.shares_open, 4).rstrip('0').rstrip(',')} acc. · stop {_fmt(v.stop)}"
            print(f"  #{p.id:<3}{p.ticker:<9}{p.buy.date}  entrada {_fmt(p.buy.price):>9}  último {_fmt(v.last_price):>9} ({v.last_date})"
                  f"  {_fmt(v.pnl_eur):>8} €  {_fmt_r(v.r_multiple)}  · {state}")
            for a in v.alerts:
                print(f"       ⚠ {a}")


def write_html(vals: list[Valuation], path: Path, templates: Path) -> Path:
    env = make_env(templates)
    html = env.get_template("cartera.html").render(
        vals=vals, summaries=[summarize(k, vals) for k in ("simulada", "real") if any(v.position.kind == k for v in vals)],
        generated_at=datetime.now().strftime("%Y-%m-%d %H:%M"), fmt=_fmt)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(html, encoding="utf-8")
    return path


def load_book(path: Path) -> Book:
    return Book.model_validate_json(path.read_text(encoding="utf-8")) if path.exists() else Book()


def save_book(book: Book, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(book.model_dump_json(indent=1), encoding="utf-8")
    tmp.replace(path)


def parse_args(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(prog="python -m src.cartera", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--fichero", type=Path, help="Cartera en JSON (por defecto data/cartera.json)")
    parser.add_argument("--informe", type=Path, help="Informe HTML (por defecto reports/cartera.html)")
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("ver", help="Actualizar y mostrar (lo mismo que sin orden)")
    b = sub.add_parser("comprar", help="Registrar una compra")
    b.add_argument("ticker")
    b.add_argument("euros", nargs="?", help="Euros a invertir (se convierten en acciones al precio y cambio de la compra)")
    b.add_argument("--real", action="store_true", help="Operación real (por defecto, simulada)")
    b.add_argument("--precio", help="Precio por acción en su divisa (por defecto, el de ahora)")
    b.add_argument("--acciones", help="Número de acciones (por defecto, euros ÷ precio)")
    b.add_argument("--cambio", help="EUR/USD de la compra (por defecto, el de ahora)")
    b.add_argument("--stop", help="Stop en su divisa (por defecto, el del último screening)")
    b.add_argument("--fecha", help="AAAA-MM-DD (por defecto, la de los datos)")
    b.add_argument("--comision", type=float, default=DEFAULT_FEE, help="EUR por orden (Trade Republic: 1)")
    b.add_argument("--nota")
    s = sub.add_parser("vender", help="Registrar una venta (total por defecto)")
    s.add_argument("ref", help="Número de la posición o ticker")
    s.add_argument("--precio")
    s.add_argument("--acciones")
    s.add_argument("--cambio")
    s.add_argument("--fecha")
    s.add_argument("--motivo")
    st = sub.add_parser("stop", help="(Reales) registrar que has movido el stop")
    st.add_argument("ref")
    st.add_argument("precio")
    st.add_argument("--fecha")
    d = sub.add_parser("borrar", help="Eliminar un registro erróneo")
    d.add_argument("ref")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(levelname)s %(message)s")
    settings = load_settings()
    try:
        config = load_config(PROJECT_ROOT / "config.yaml")
        cfg = config.vcp_screen or VcpScreenConfig()
        report_dir = PROJECT_ROOT / config.report.output_dir
    except ConfigError:
        cfg, report_dir = VcpScreenConfig(), PROJECT_ROOT / "reports"
    path = args.fichero or settings.data_dir / "cartera.json"
    book, market = load_book(path), Market(cfg)
    try:
        if args.cmd == "comprar":
            msg = cmd_buy(args, book, market, settings.runs_dir)
        elif args.cmd == "vender":
            msg = cmd_sell(args, book, market)
        elif args.cmd == "stop":
            msg = cmd_stop(args, book)
        elif args.cmd == "borrar":
            msg = cmd_delete(args, book)
        else:
            msg = ""
    except (ValueError, MarketDataError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    if msg:
        save_book(book, path)
        print(msg)
    vals = valuate(book, market)
    print_report(vals)
    if vals:
        print(f"\nInforme: {write_html(vals, args.informe or report_dir / 'cartera.html', settings.templates_dir)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
