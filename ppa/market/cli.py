"""`market` commands. Wave 1 wires this into `python -m ppa` by calling `register` and `run`.

Until that lands, `python -m ppa.market` runs the same commands.
"""
from __future__ import annotations

import argparse
import json
from datetime import date
from pathlib import Path

from ppa.market.paths import manifest_path, pack_dir


def register(subparsers) -> None:
    market = subparsers.add_parser("market", help="local prices, indices and rates")
    commands = market.add_subparsers(dest="market_cmd", required=True)

    build = commands.add_parser("build-pack", help="build the local price and index database")
    build.add_argument("--truedata-root", required=True, type=Path)
    build.add_argument("--from", dest="from_date", type=_date, default=None)

    rates = commands.add_parser("fetch-rates", help="download yield and premium files")
    rates.add_argument("--series", default=None)
    rates.add_argument("--from-file", type=Path, default=None)
    rates.add_argument("--weo-url", default=None)
    rates.add_argument("--weo-edition", default="latest")

    reference = commands.add_parser("fetch-reference", help="download the equity list and index constituents")
    reference.add_argument("--name", default=None)
    reference.add_argument("--from-file", type=Path, default=None)

    update = commands.add_parser("update", help="append prices and index closes after the last date on file")
    update.add_argument("--until", type=_date, default=None)

    us_prices = commands.add_parser("fetch-us-prices", help="download US share prices and index levels")
    us_prices.add_argument("--symbols", required=True)
    us_prices.add_argument("--index", default="SP500")
    us_prices.add_argument("--start", type=_date, default=None)
    us_prices.add_argument("--end", type=_date, required=True)

    us_betas = commands.add_parser("us-betas", help="weekly betas for US symbols")
    us_betas.add_argument("--symbols", required=True)
    us_betas.add_argument("--index", default="SP500")
    us_betas.add_argument("--as-of", type=_date, required=True)
    us_betas.add_argument("--years", default="2,3,5")
    us_betas.add_argument("--check-index", action="store_true")
    us_betas.add_argument("--with-leverage", action="store_true")

    us_leverage = commands.add_parser("us-leverage", help="debt, shares and D/E from EDGAR")
    us_leverage.add_argument("--symbols", required=True)
    us_leverage.add_argument("--as-of", type=_date, required=True)

    commands.add_parser("status", help="show what the database contains")


def run(args) -> int:
    if getattr(args, "cmd", None) not in (None, "market"):
        return 0
    command = args.market_cmd
    folder = pack_dir()
    if command == "build-pack":
        from ppa.market.build import build_pack
        manifest = build_pack(args.truedata_root, folder, args.from_date)
        print(json.dumps({
            "pack_bytes": manifest["pack_bytes"],
            "build_seconds": manifest["build_seconds"],
            "close_raw_dropped_before": manifest["close_raw_dropped_before"],
            "coverage": manifest["coverage"],
        }, indent=2))
        return 0
    if command == "fetch-rates":
        from ppa.market.rates import fetch_rates
        report = fetch_rates(folder, series=args.series, from_file=args.from_file,
                             weo_url=args.weo_url, weo_edition=args.weo_edition)
        return _print_fetch(report, "fetch-rates")
    if command == "fetch-reference":
        from ppa.market.rates import fetch_reference
        report = fetch_reference(folder, name=args.name, from_file=args.from_file)
        return _print_fetch(report, "fetch-reference")
    if command == "update":
        from ppa.market.update import update_pack
        print(json.dumps(update_pack(folder, args.until), indent=2))
        return 0
    if command == "fetch-us-prices":
        return _us_prices(args)
    if command == "us-betas":
        return _us_betas(args)
    if command == "us-leverage":
        return _us_leverage(args)
    if command == "status":
        path = manifest_path()
        if not path.is_file():
            print("market data package not installed")
            return 1
        print(path.read_text(encoding="utf-8"))
        return 0
    return 2


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="ppa")
    sub = parser.add_subparsers(dest="cmd", required=True)
    register(sub)
    return run(parser.parse_args(argv))


def _print_fetch(report, command: str) -> int:
    for path in report.saved:
        print(path)
    for line in report.skipped:
        print(f"skipped {line}")
    for line in report.failed:
        print(f"FAILED {line}")
        print(f"Place the file by hand and rerun: python -m ppa.market {command} --from-file PATH")
    return 0 if report.ok else 1


def _us_prices(args) -> int:
    from ppa.market.us_prices import MarketDataError, history_start, load_index, share_series
    end = args.end
    start = args.start or history_start(end, 5)
    try:
        index = load_index(args.index, start, end)
        shares = [share_series(symbol, start, end) for symbol in _symbols(args.symbols)]
    except MarketDataError as exc:
        print(str(exc))
        return 1
    print(json.dumps([_price_row(index), *[_price_row(series) for series in shares]], indent=2))
    return 0


def _us_betas(args) -> int:
    from ppa.market.us_filings import SecUserAgentMissing
    from ppa.market.us_prices import MarketDataError, index_overlap, weekly_betas
    years = [int(part) for part in args.years.split(",") if part.strip()]
    try:
        report = weekly_betas(_symbols(args.symbols), args.index, args.as_of, years, include_returns=False)
        if args.check_index:
            report["index_check"] = index_overlap(args.index, days=10, end=args.as_of)
        if args.with_leverage:
            report["leverage"] = _leverage_rows(_symbols(args.symbols), args.as_of)
    except (MarketDataError, SecUserAgentMissing) as exc:
        print(str(exc))
        return 1
    print(json.dumps(report, indent=2))
    return 0


def _us_leverage(args) -> int:
    from ppa.market.us_filings import SecUserAgentMissing
    from ppa.market.us_prices import MarketDataError
    try:
        rows = _leverage_rows(_symbols(args.symbols), args.as_of)
    except (MarketDataError, SecUserAgentMissing) as exc:
        print(str(exc))
        return 1
    print(json.dumps(rows, indent=2))
    return 0


def _leverage_rows(symbols: list[str], as_of: date) -> list[dict]:
    from ppa.market.us_filings import EdgarClient, company_leverage
    with EdgarClient() as client:
        return [company_leverage(symbol, as_of, client=client) for symbol in symbols]


def _price_row(series) -> dict:
    closes = series.as_series("close")
    return {
        "symbol": series.symbol,
        "source": series.source_id,
        "path": series.path,
        "cached": series.cached,
        "rows": int(len(closes)),
        "first": None if closes.empty else str(closes.index[0]),
        "last": None if closes.empty else str(closes.index[-1]),
    }


def _symbols(text: str) -> list[str]:
    return [part.strip().upper() for part in text.split(",") if part.strip()]


def _date(text: str) -> date:
    return date.fromisoformat(text)
