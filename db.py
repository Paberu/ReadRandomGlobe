"""Доступ к базам данных.

catalog.db  - справочник, создаётся deploy_db.py. Здесь только чтение.
reading.db  - пользователи и история чтения. Создаётся приложением.
"""

from __future__ import annotations

import random
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

BASE_DIR = Path(__file__).resolve().parent
CATALOG_DB = BASE_DIR / "catalog.db"
READING_DB = BASE_DIR / "reading.db"

READING_SCHEMA = """
CREATE TABLE IF NOT EXISTS readers (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    login         TEXT NOT NULL UNIQUE COLLATE NOCASE,
    password_hash TEXT NOT NULL,
    created_at    TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS readings (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    reader_id       INTEGER NOT NULL REFERENCES readers(id) ON DELETE CASCADE,
    country_id      TEXT NOT NULL,           -- id из catalog.db, без внешнего ключа
    book_title_ru   TEXT,
    book_title_orig TEXT NOT NULL,
    author          TEXT,
    year            INTEGER,
    genre           TEXT,
    source          TEXT,
    created_at      TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE UNIQUE INDEX IF NOT EXISTS ux_readings_reader_book
    ON readings(reader_id, book_title_orig);
CREATE INDEX IF NOT EXISTS idx_readings_country ON readings(country_id);
"""


@contextmanager
def _connect(path: Path) -> Iterator[sqlite3.Connection]:
    """Открывает соединение, коммитит при успехе, откатывает при ошибке, всегда закрывает."""
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        with conn:
            yield conn
    finally:
        conn.close()


# --- Справочник (catalog.db) -------------------------------------------------

def random_entry() -> dict:
    """Случайная страна или надкатегория с одинаковой вероятностью для каждой."""
    with _connect(CATALOG_DB) as conn:
        rows = conn.execute(
            "SELECT id, name, type, iso_alpha2 FROM items "
            "WHERE type IN ('country', 'transnational')"
        ).fetchall()
    if not rows:
        raise RuntimeError("В catalog.db нет стран и надкатегорий. Запустите deploy_db.py.")
    return dict(random.choice(rows))


def count_books(iso: str) -> int:
    """Сколько книг в пуле страны. Надкатегории и страны без книг дают 0."""
    if not iso:
        return 0
    with _connect(CATALOG_DB) as conn:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM book_countries WHERE iso_alpha2 = ?", (iso,)
        ).fetchone()
    return row["n"]


def random_books(iso: str, k: int = 20) -> list[dict]:
    """До k случайных книг из пула страны. Пустой список, если книг нет.

    Формат элемента совпадает с find_books в app.py. Жанры приходят списком
    названий через поле genres: для показа в app.py они не нужны, но нужны для
    порога «больше 20 книг» и группировки (это шаг 3).
    """
    if not iso or k <= 0:
        return []
    with _connect(CATALOG_DB) as conn:
        rows = conn.execute(
            """
            SELECT b.qid, b.title_ru, b.title_orig, b.author, b.year,
                   (SELECT GROUP_CONCAT(g.name_ru, '|')
                      FROM book_genres bg
                      JOIN genres g ON g.qid = bg.genre_qid
                     WHERE bg.book_qid = b.qid) AS genres
            FROM book_countries bc
            JOIN books b ON b.qid = bc.book_qid
            WHERE bc.iso_alpha2 = ?
            ORDER BY RANDOM()
            LIMIT ?
            """,
            (iso, k),
        ).fetchall()
    return [_book_row_to_dict(r) for r in rows]


def _book_row_to_dict(row: sqlite3.Row) -> dict:
    title_ru = row["title_ru"]
    title_orig = row["title_orig"]
    if title_ru and title_ru != title_orig:
        display = f"{title_ru} ({title_orig})"
    else:
        display = title_orig
    return {
        "title_display": display,
        "title_ru": title_ru,
        "title_orig": title_orig,
        "author": row["author"],
        "year": row["year"],
        "genre": None,  # выбор жанра в app.py появится на шаге 3
        "genres": row["genres"].split("|") if row["genres"] else [],
        "source": "wikidata",
    }


def get_item_name(item_id: str) -> str | None:
    with _connect(CATALOG_DB) as conn:
        row = conn.execute("SELECT name FROM items WHERE id = ?", (item_id,)).fetchone()
    return row["name"] if row else None


# --- Пользователи (reading.db) -----------------------------------------------

def init_reading_db() -> None:
    with _connect(READING_DB) as conn:
        conn.executescript(READING_SCHEMA)


def create_reader(login: str, password_hash: str) -> int | None:
    """Возвращает id нового читателя или None, если логин занят."""
    try:
        with _connect(READING_DB) as conn:
            cur = conn.execute(
                "INSERT INTO readers (login, password_hash) VALUES (?, ?)",
                (login, password_hash),
            )
            return cur.lastrowid
    except sqlite3.IntegrityError:
        return None


def get_reader_by_login(login: str) -> dict | None:
    with _connect(READING_DB) as conn:
        row = conn.execute(
            "SELECT id, login, password_hash FROM readers WHERE login = ?",
            (login,),
        ).fetchone()
    return dict(row) if row else None


# --- История чтения (reading.db) ---------------------------------------------

def add_reading(
    reader_id: int,
    country_id: str,
    book_title_orig: str,
    title_ru: str | None = None,
    author: str | None = None,
    year: int | None = None,
    genre: str | None = None,
    source: str | None = None,
) -> bool:
    """True, если запись добавлена. False, если книга уже есть у читателя.

    IntegrityError здесь означает дубликат (reader_id, book_title_orig),
    либо нарушение NOT NULL: поэтому book_title_orig обязателен.
    """
    try:
        with _connect(READING_DB) as conn:
            conn.execute(
                "INSERT INTO readings (reader_id, country_id, book_title_ru, "
                "book_title_orig, author, year, genre, source) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (reader_id, country_id, title_ru, book_title_orig,
                 author, year, genre, source),
            )
        return True
    except sqlite3.IntegrityError:
        return False


def list_readings(reader_id: int) -> list[dict]:
    with _connect(READING_DB) as conn:
        rows = conn.execute(
            "SELECT country_id, book_title_ru, book_title_orig, author, year, created_at "
            "FROM readings WHERE reader_id = ? ORDER BY created_at DESC, id DESC",
            (reader_id,),
        ).fetchall()
    return [dict(r) for r in rows]
