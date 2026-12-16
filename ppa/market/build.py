"""Build pack.sqlite from the local TrueData files. Read-only on the source.

Memory: one symbol is buffered at a time, and the destination cache is capped at 200 MB
in ppa.market.paths.connect. The stock file is about 2.3 GB; it is scanned once, in order,
never loaded whole.
"""
from __future__ import annotations

import json
import time
from datetime import date, datetime, timezone
from pathlib import Path

import pandas as pd

from ppa.market.dates import parse_d, to_d
from ppa.market.paths import open_db, open_ro
from ppa.market.schema import SCHEMA
from ppa.market.stitch import alias_table, stitch_closes, stitching_map

SIZE_LIMIT = 600 * 1024 * 1024
RAW_DROP_BEFORE = 20160101


def source_paths(root: Path) -> dict[str, Path]:
    return {
        "cash": root / "raw" / "nse" / "cash_eod" / "NSE_cash_eod_15yr.db",
        "index": root / "raw" / "nse" / "index_eod" / "NSE_index_eod.db",
        "shares": root / "data" / "fundamentals" / "bvps_pit.csv",
    }


def build_pack(truedata_root: Path, pack: Path, from_date: date | None = None, log=print) -> dict:
    """Write `pack` / pack.sqlite and manifest.json. Replaces an existing pack atomically."""
    paths = source_paths(truedata_root)
    missing = [str(p) for p in paths.values() if not p.is_file()]
    if missing:
        raise FileNotFoundError("TrueData source missing: " + "; ".join(missing))
    pack.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    destination = pack / "pack.sqlite.building"
    if destination.exists():
        destination.unlink()
    for suffix in ("-wal", "-shm"):
        side = Path(str(destination) + suffix)
        if side.exists():
            side.unlink()
    from_d = to_d(from_date) if from_date else None
    log_path = pack / "build.log"

    def say(message: str) -> None:
        line = datetime.now().isoformat(timespec="seconds") + " " + message
        log(line)
        with log_path.open("a", encoding="utf-8") as fh:
            fh.write(line + "\n")

    say(f"build start from={from_date or 'all'}")
    with open_db(destination, readonly=False) as conn:
        conn.executescript(SCHEMA)
        mask = _load_mask(paths["cash"])
        say(f"return mask rows {len(mask)}")
        _copy_prices(conn, paths["cash"], mask, from_d, say)
        _, stitching = _copy_indices(conn, paths["index"], from_d)
        _copy_actions(conn, paths["cash"])
        _copy_shares(conn, paths["shares"], from_d)
        _fill_securities(conn)
        _apply_reference_files(conn, pack / "reference")
        conn.commit()
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    elapsed = time.monotonic() - started
    dropped = _shrink_if_needed(destination, say)
    final = pack / "pack.sqlite"
    if final.exists():
        final.unlink()
    destination.replace(final)
    manifest = {
        "built_at_utc": datetime.now(timezone.utc).isoformat(),
        "build_seconds": round(elapsed, 1),
        "pack_bytes": final.stat().st_size,
        "from_date": from_date.isoformat() if from_date else None,
        "close_raw_dropped_before": dropped,
        "sources": [
            {"path": str(p), "bytes": p.stat().st_size}
            for p in paths.values()
        ],
        "stitching": stitching,
        "coverage": _coverage(final),
    }
    (pack / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    _write_meta(final, manifest)
    say(f"build done bytes={manifest['pack_bytes']} seconds={manifest['build_seconds']}")
    return manifest


def _load_mask(cash_db: Path) -> set[tuple[str, int]]:
    with open_ro(cash_db) as conn:
        rows = conn.execute("SELECT symbol, date FROM return_mask").fetchall()
    return {(symbol, parse_d(day)) for symbol, day in rows}


def _copy_prices(conn, cash_db: Path, mask: set[tuple[str, int]], from_d: int | None, say) -> None:
    inserted = 0
    symbols = 0
    buf: list[tuple] = []
    current: str | None = None
    started = time.monotonic()

    def flush() -> None:
        nonlocal inserted, symbols
        if not buf:
            return
        inserted += _flush_prices(conn, buf)
        symbols += 1
        buf.clear()
        if symbols % 200 == 0:
            conn.commit()
            rate = symbols / max(time.monotonic() - started, 0.001)
            say(f"prices symbols={symbols} rows={inserted} per_sec={rate:.1f}")

    with open_ro(cash_db) as src:
        cur = src.execute("SELECT symbol, timestamp, raw_close, adj_close FROM eod_adjusted_v2")
        while True:
            chunk = cur.fetchmany(8000)
            if not chunk:
                break
            for symbol, timestamp, raw_close, adj_close in chunk:
                if current is not None and symbol != current:
                    flush()
                current = symbol
                day = parse_d(timestamp)
                if from_d is not None and day < from_d:
                    continue
                buf.append((symbol, day, adj_close, raw_close, 1 if (symbol, day) in mask else 0))
        flush()
    conn.commit()
    say(f"prices done symbols={symbols} rows={inserted}")


def _flush_prices(conn, buf: list[tuple]) -> int:
    if not buf:
        return 0
    conn.executemany(
        "INSERT OR REPLACE INTO prices (symbol, d, close_adj, close_raw, masked) VALUES (?, ?, ?, ?, ?)",
        buf,
    )
    return len(buf)


def _copy_indices(conn, index_db: Path, from_d: int | None) -> tuple[int, list[dict]]:
    with open_ro(index_db) as src:
        raw_rows = src.execute("SELECT index_name, date, close FROM nse_index_eod").fetchall()
    parsed: list[tuple[str, int, float]] = []
    names: set[str] = set()
    for name, day, close in raw_rows:
        if close is None:
            continue
        ymd = parse_d(str(day))
        if from_d is not None and ymd < from_d:
            continue
        parsed.append((name, ymd, float(close)))
        names.add(name)
    mapping = stitching_map(names, alias_table())
    merged, report = stitch_closes(parsed, mapping)
    conn.executemany(
        "INSERT OR REPLACE INTO indices (index_name, d, close) VALUES (?, ?, ?)",
        merged,
    )
    kept = [row for row in report if row["source_rows"]]
    return len(merged), kept


def _copy_actions(conn, cash_db: Path) -> int:
    with open_ro(cash_db) as src:
        rows = src.execute(
            "SELECT symbol, ex_date, raw_ratio, snapped_factor, status FROM corporate_action_events"
        ).fetchall()
    payload = [
        (symbol, ex_date, raw_ratio, snapped_factor, status, parse_d(ex_date))
        for symbol, ex_date, raw_ratio, snapped_factor, status in rows
    ]
    conn.executemany(
        "INSERT INTO corporate_actions (symbol, ex_date, raw_ratio, snapped_factor, status, ex_d) VALUES (?, ?, ?, ?, ?, ?)",
        payload,
    )
    return len(payload)


def _copy_shares(conn, csv_path: Path, from_d: int | None) -> int:
    frame = pd.read_csv(csv_path, dtype=str, usecols=lambda c: c in {
        "symbol", "fiscal_period_end", "consolidated", "shares_outstanding", "source_file",
    })
    payload = []
    for record in frame.to_dict(orient="records"):
        outstanding = record.get("shares_outstanding")
        if outstanding is None or (isinstance(outstanding, float) and pd.isna(outstanding)):
            continue
        text = str(outstanding).strip()
        if text == "" or text.casefold() == "nan":
            continue
        period = str(record.get("fiscal_period_end") or "")
        if not period or period.casefold() == "nan":
            continue
        day = parse_d(period)
        if from_d is not None and day < from_d:
            continue
        flag = str(record.get("consolidated") or "")
        consolidated = 1 if flag.strip().casefold().startswith("consolidated") else 0
        source = record.get("source_file")
        source_text = None if source is None or (isinstance(source, float) and pd.isna(source)) else str(source)
        if source_text is not None and source_text.casefold() == "nan":
            source_text = None
        payload.append((str(record["symbol"]), day, float(text), consolidated, source_text))
    conn.executemany(
        "INSERT OR REPLACE INTO shares (symbol, period_end_d, shares_outstanding, consolidated, source_file) VALUES (?, ?, ?, ?, ?)",
        payload,
    )
    return len(payload)


def _fill_securities(conn) -> None:
    conn.execute(
        """
        INSERT INTO securities (symbol, first_d, last_d, source)
        SELECT symbol, MIN(d), MAX(d), 'prices' FROM prices GROUP BY symbol
        """
    )


def _apply_reference_files(conn, folder: Path) -> int:
    """Fill name, ISIN and industry from files already saved under reference/. Returns rows updated."""
    if not folder.is_dir():
        return 0
    from ppa.market.reference import read_reference_table

    updated = 0
    for path in sorted(folder.glob("*.csv")):
        for row in read_reference_table(path):
            symbol = row.get("symbol")
            if not symbol:
                continue
            current = conn.execute(
                "SELECT isin, name, industry, basic_industry FROM securities WHERE symbol = ?",
                (symbol,),
            ).fetchone()
            if current is None:
                continue
            isin, name, industry, basic = current
            new_isin = isin or row.get("isin")
            new_name = name or row.get("name")
            new_industry = industry or row.get("industry")
            new_basic = basic or row.get("basic_industry")
            if (new_isin, new_name, new_industry, new_basic) == (isin, name, industry, basic):
                continue
            conn.execute(
                "UPDATE securities SET isin = ?, name = ?, industry = ?, basic_industry = ?, source = ? WHERE symbol = ?",
                (new_isin, new_name, new_industry, new_basic, path.name, symbol),
            )
            updated += 1
    return updated


def apply_reference(pack: Path) -> int:
    db = pack / "pack.sqlite"
    if not db.is_file():
        return 0
    with open_db(db, readonly=False) as conn:
        count = _apply_reference_files(conn, pack / "reference")
        conn.commit()
    return count


def _shrink_if_needed(db: Path, say) -> int | None:
    if db.stat().st_size <= SIZE_LIMIT:
        return None
    say(f"pack {db.stat().st_size} bytes exceeds {SIZE_LIMIT}; dropping close_raw before {RAW_DROP_BEFORE}")
    with open_db(db, readonly=False) as conn:
        conn.execute("UPDATE prices SET close_raw = NULL WHERE d < ?", (RAW_DROP_BEFORE,))
        conn.commit()
        conn.execute("VACUUM")
    say(f"pack after vacuum {db.stat().st_size} bytes")
    return RAW_DROP_BEFORE


def _coverage(db: Path) -> dict:
    with open_db(db, readonly=True) as conn:
        price = conn.execute("SELECT COUNT(*), COUNT(DISTINCT symbol), MIN(d), MAX(d) FROM prices").fetchone()
        index = conn.execute("SELECT COUNT(*), COUNT(DISTINCT index_name), MIN(d), MAX(d) FROM indices").fetchone()
        actions = conn.execute("SELECT COUNT(*) FROM corporate_actions").fetchone()
        shares = conn.execute("SELECT COUNT(*) FROM shares").fetchone()
    return {
        "prices": {"rows": price[0], "symbols": price[1], "min_d": price[2], "max_d": price[3]},
        "indices": {"rows": index[0], "names": index[1], "min_d": index[2], "max_d": index[3]},
        "corporate_actions": {"rows": actions[0]},
        "shares": {"rows": shares[0]},
    }


def _write_meta(db: Path, manifest: dict) -> None:
    with open_db(db, readonly=False) as conn:
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('manifest', ?)", (json.dumps(manifest),))
        conn.commit()
