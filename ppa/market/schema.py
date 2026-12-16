"""Tables in pack.sqlite. Built once; later commands only append."""
from __future__ import annotations

SCHEMA = """
CREATE TABLE IF NOT EXISTS prices (
    symbol TEXT NOT NULL,
    d INTEGER NOT NULL,
    close_adj REAL,
    close_raw REAL,
    masked INTEGER NOT NULL,
    PRIMARY KEY (symbol, d)
);
CREATE TABLE IF NOT EXISTS indices (
    index_name TEXT NOT NULL,
    d INTEGER NOT NULL,
    close REAL,
    PRIMARY KEY (index_name, d)
);
CREATE TABLE IF NOT EXISTS securities (
    symbol TEXT PRIMARY KEY,
    isin TEXT,
    name TEXT,
    industry TEXT,
    basic_industry TEXT,
    first_d INTEGER,
    last_d INTEGER,
    source TEXT
);
CREATE TABLE IF NOT EXISTS corporate_actions (
    symbol TEXT,
    ex_date TEXT,
    raw_ratio REAL,
    snapped_factor REAL,
    status TEXT,
    ex_d INTEGER
);
CREATE TABLE IF NOT EXISTS shares (
    symbol TEXT NOT NULL,
    period_end_d INTEGER NOT NULL,
    shares_outstanding REAL,
    consolidated INTEGER NOT NULL,
    source_file TEXT,
    PRIMARY KEY (symbol, period_end_d, consolidated)
);
CREATE TABLE IF NOT EXISTS meta (
    key TEXT PRIMARY KEY,
    value TEXT
);
"""
