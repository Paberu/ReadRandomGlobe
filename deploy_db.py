#!/usr/bin/env python3
"""Создаёт SQLite-базу из catalog.json.

Идемпотентен: схема создаётся через IF NOT EXISTS, данные перезаписываются.
Запускать при каждом деплое:

    python build_db.py --catalog catalog.json --db catalog.db
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS items (
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    type       TEXT NOT NULL CHECK (type IN ('transnational','subcategory','country')),
    iso_alpha2 TEXT,
    parent_id  TEXT REFERENCES items(id) ON DELETE CASCADE,
    sort_order INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_items_parent ON items(parent_id, sort_order);
CREATE INDEX IF NOT EXISTS idx_items_type   ON items(type);

CREATE TABLE IF NOT EXISTS meta (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE VIEW IF NOT EXISTS top_level AS
SELECT id, name, type, sort_order
FROM items
WHERE parent_id IS NULL
ORDER BY sort_order;
"""


def load_catalog(path: Path) -> dict:
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def build(catalog: dict, db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(SCHEMA)

        with conn:  # единая транзакция: либо всё, либо ничего
            conn.execute("DELETE FROM items WHERE parent_id IS NOT NULL")
            conn.execute("DELETE FROM items WHERE parent_id IS NULL")

            order = 0
            for item in catalog["items"]:
                order += 1
                conn.execute(
                    "INSERT INTO items (id, name, type, iso_alpha2, parent_id, sort_order) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (item["id"], item["name"], item["type"],
                     item.get("iso_alpha2"), None, order),
                )
                for child in item.get("children", []):
                    order += 1
                    conn.execute(
                        "INSERT INTO items (id, name, type, iso_alpha2, parent_id, sort_order) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (child["id"], child["name"], "subcategory",
                         None, item["id"], order),
                    )

            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                ("schema_version", str(catalog.get("version", 1))),
            )
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                ("generated_at", datetime.now(timezone.utc).isoformat(timespec="seconds")),
            )
    finally:
        conn.close()


def verify(db_path: Path) -> int:
    conn = sqlite3.connect(db_path)
    try:
        q = lambda sql: conn.execute(sql).fetchone()[0]
        countries = q("SELECT COUNT(*) FROM items WHERE type = 'country'")
        transl    = q("SELECT COUNT(*) FROM items WHERE type = 'transnational'")
        subs      = q("SELECT COUNT(*) FROM items WHERE type = 'subcategory'")
        print(f"countries     : {countries}")
        print(f"transnational : {transl}")
        print(f"subcategories : {subs}")
        if countries != 195:
            print(f"WARNING: expected 195 countries, got {countries}", file=sys.stderr)
            return 1
        return 0
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Build SQLite database from catalog.json")
    parser.add_argument("--catalog", type=Path, default=Path("catalog.json"))
    parser.add_argument("--db", type=Path, default=Path("catalog.db"))
    args = parser.parse_args()

    if not args.catalog.exists():
        print(f"error: catalog not found: {args.catalog}", file=sys.stderr)
        return 2

    build(load_catalog(args.catalog), args.db)
    print(f"built {args.db}")
    return verify(args.db)


if __name__ == "__main__":
    sys.exit(main())