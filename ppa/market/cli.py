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


def _date(text: str) -> date:
    return date.fromisoformat(text)
