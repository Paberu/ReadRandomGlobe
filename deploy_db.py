#!/usr/bin/env python3
"""Собирает catalog.db из готовых JSON-файлов. Интернет при деплое не нужен.

Что читается:
  catalog.json           страны, надкатегории, подкатегории  -> items
  data/genres.json       базовые жанры                       -> genres
  data/books/<ISO>.json  книги одной страны (файл = страна)  -> books, book_countries, book_genres

Файлы в data/ создаёт build_refs.py: он запускается локально, с сетью, и результат
коммитится в git. data/state_map.json читает только build_refs.py, в базу он не попадает.

Идемпотентен: схема создаётся через IF NOT EXISTS, данные пересоздаются целиком.

    python deploy_db.py
    python deploy_db.py --catalog catalog.json --data data --db catalog.db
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

CREATE TABLE IF NOT EXISTS genres (
    qid        TEXT PRIMARY KEY,
    name_ru    TEXT NOT NULL,
    -- DEFERRABLE: родитель может стоять в файле после потомка
    parent_qid TEXT REFERENCES genres(qid) DEFERRABLE INITIALLY DEFERRED,
    sort_order INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS books (
    qid        TEXT PRIMARY KEY,
    title_ru   TEXT,                 -- варианты через ', ' или NULL
    title_orig TEXT NOT NULL,
    author_qid TEXT,
    author     TEXT,
    year       INTEGER,
    sitelinks  INTEGER NOT NULL DEFAULT 0
);

-- Одна книга может относиться к нескольким странам (писатель из RU и UA и т.п.).
-- Выборка для страны: WHERE iso_alpha2 = ? по индексу, без обхода всей таблицы.
CREATE TABLE IF NOT EXISTS book_countries (
    book_qid   TEXT NOT NULL REFERENCES books(qid) ON DELETE CASCADE,
    iso_alpha2 TEXT NOT NULL,
    reason     TEXT NOT NULL,        -- author | setting
    PRIMARY KEY (book_qid, iso_alpha2)
);
CREATE INDEX IF NOT EXISTS idx_book_countries_iso ON book_countries(iso_alpha2);

-- genre_qid без внешнего ключа: поджанры будут подтягиваться позже,
-- и их может ещё не быть в таблице genres.
CREATE TABLE IF NOT EXISTS book_genres (
    book_qid  TEXT NOT NULL REFERENCES books(qid) ON DELETE CASCADE,
    genre_qid TEXT NOT NULL,
    PRIMARY KEY (book_qid, genre_qid)
);
"""


def warn(msg: str) -> None:
    print(f"WARNING: {msg}", file=sys.stderr)


def read_json(path: Path):
    with path.open(encoding="utf-8") as f:
        return json.load(f)


def load_items(conn: sqlite3.Connection, catalog: dict) -> None:
    order = 0
    for item in catalog["items"]:
        order += 1
        conn.execute(
            "INSERT INTO items (id, name, type, iso_alpha2, parent_id, sort_order) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (item["id"], item["name"], item["type"], item.get("iso_alpha2"), None, order),
        )
        for child in item.get("children", []):
            order += 1
            conn.execute(
                "INSERT INTO items (id, name, type, iso_alpha2, parent_id, sort_order) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (child["id"], child["name"], "subcategory", None, item["id"], order),
            )


def load_genres(conn: sqlite3.Connection, path: Path) -> None:
    if not path.exists():
        warn(f"нет {path}: жанров в базе не будет")
        return
    genres = read_json(path)
    conn.executemany(
        "INSERT INTO genres (qid, name_ru, parent_qid, sort_order) VALUES (?, ?, ?, ?)",
        [(g["qid"], g["name_ru"], g.get("parent_qid"), i) for i, g in enumerate(genres, 1)],
    )


def load_books(conn: sqlite3.Connection, folder: Path) -> None:
    if not folder.is_dir():
        warn(f"нет папки {folder}: книг в базе не будет")
        return
    files = sorted(folder.glob("*.json"))
    if not files:
        warn(f"в {folder} нет файлов книг")
    for path in files:
        iso = path.stem.upper()  # RU.json -> RU
        for b in read_json(path):
            # Книга из нескольких стран встречается в нескольких файлах: OR IGNORE.
            conn.execute(
                "INSERT OR IGNORE INTO books "
                "(qid, title_ru, title_orig, author_qid, author, year, sitelinks) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (b["qid"], b.get("title_ru"), b["title_orig"], b.get("author_qid"),
                 b.get("author"), b.get("year"), b.get("sitelinks", 0)),
            )
            conn.execute(
                "INSERT OR REPLACE INTO book_countries (book_qid, iso_alpha2, reason) "
                "VALUES (?, ?, ?)",
                (b["qid"], iso, b.get("reason", "author")),
            )
            conn.executemany(
                "INSERT OR IGNORE INTO book_genres (book_qid, genre_qid) VALUES (?, ?)",
                [(b["qid"], g) for g in b.get("genres", [])],
            )


def build(catalog: dict, data_dir: Path, db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        conn.executescript(SCHEMA)

        with conn:  # единая транзакция: либо всё, либо ничего
            conn.execute("DELETE FROM items WHERE parent_id IS NOT NULL")
            conn.execute("DELETE FROM items WHERE parent_id IS NULL")
            load_items(conn, catalog)

            conn.execute("DELETE FROM book_genres")
            conn.execute("DELETE FROM book_countries")
            conn.execute("DELETE FROM books")
            conn.execute("DELETE FROM genres")
            load_genres(conn, data_dir / "genres.json")
            load_books(conn, data_dir / "books")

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
        transl = q("SELECT COUNT(*) FROM items WHERE type = 'transnational'")
        subs = q("SELECT COUNT(*) FROM items WHERE type = 'subcategory'")
        genres = q("SELECT COUNT(*) FROM genres")
        books = q("SELECT COUNT(*) FROM books")
        links = q("SELECT COUNT(*) FROM book_countries")
        covered = q("SELECT COUNT(DISTINCT iso_alpha2) FROM book_countries")
        orphans = q(
            "SELECT COUNT(*) FROM book_countries WHERE iso_alpha2 NOT IN "
            "(SELECT iso_alpha2 FROM items WHERE type = 'country')"
        )
        print(f"countries     : {countries}")
        print(f"transnational : {transl}")
        print(f"subcategories : {subs}")
        print(f"genres        : {genres}")
        print(f"books         : {books}")
        print(f"book links    : {links}")
        print(f"стран с книгами: {covered} из {countries}")
        if orphans:
            warn(f"{orphans} связей книга-страна ссылаются на несуществующий ISO-код")
        if countries != 195:
            warn(f"expected 195 countries, got {countries}")
            return 1
        return 0
    finally:
        conn.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Build catalog.db from prepared JSON files")
    parser.add_argument("--catalog", type=Path, default=Path("catalog.json"))
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--db", type=Path, default=Path("catalog.db"))
    args = parser.parse_args()

    if not args.catalog.exists():
        print(f"error: catalog not found: {args.catalog}", file=sys.stderr)
        return 2

    build(read_json(args.catalog), args.data, args.db)
    print(f"built {args.db}")
    return verify(args.db)


if __name__ == "__main__":
    sys.exit(main())
