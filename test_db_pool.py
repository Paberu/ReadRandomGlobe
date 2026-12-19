"""Проверка random_books / count_books на временной catalog.db.

Запуск из корня проекта:
    python -m unittest test_db_pool -v
"""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

import db  # noqa: E402
import deploy_db  # noqa: E402

CATALOG = {
    "version": 1,
    "items": [
        {"id": "RU", "name": "Россия", "type": "country", "iso_alpha2": "RU"},
        {"id": "GB", "name": "Великобритания", "type": "country", "iso_alpha2": "GB"},
        {"id": "TH", "name": "Таиланд", "type": "country", "iso_alpha2": "TH"},
        {"id": "ANC", "name": "Древние культуры", "type": "transnational"},
    ],
}

GENRES = [
    {"qid": "Q1", "name_ru": "поэзия", "parent_qid": None},
    {"qid": "Q2", "name_ru": "роман", "parent_qid": None},
]

BOOKS_RU = [
    {"qid": "Q100", "title_ru": "Война и мир", "title_orig": "Война и мир",
     "author_qid": "Q200", "author": "Толстой", "year": 1869, "sitelinks": 90,
     "genres": ["Q2"]},
    {"qid": "Q101", "title_ru": None, "title_orig": "Stikhi",
     "author_qid": "Q201", "author": "Поэт", "year": None, "sitelinks": 5,
     "genres": ["Q1", "Q999"]},  # Q999 нет в genres: книга не выкидывается
    {"qid": "Q102", "title_ru": "Без жанра", "title_orig": "No genre",
     "author_qid": "Q201", "author": "Поэт", "year": 1990, "sitelinks": 1,
     "genres": []},
]

# Та же книга Q100 во второй стране: в books одна строка, в book_countries две.
BOOKS_GB = [
    {"qid": "Q100", "title_ru": "Война и мир", "title_orig": "Война и мир",
     "author_qid": "Q200", "author": "Толстой", "year": 1869, "sitelinks": 90,
     "genres": ["Q2"], "reason": "setting"},
]


class PoolTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        tmp = Path(cls._tmp.name)
        data = tmp / "data"
        (data / "books").mkdir(parents=True)
        (data / "genres.json").write_text(json.dumps(GENRES, ensure_ascii=False), encoding="utf-8")
        (data / "books" / "RU.json").write_text(json.dumps(BOOKS_RU, ensure_ascii=False), encoding="utf-8")
        (data / "books" / "GB.json").write_text(json.dumps(BOOKS_GB, ensure_ascii=False), encoding="utf-8")
        # TH: файла книг нет, страна без книг.
        cls.db_path = tmp / "catalog.db"
        deploy_db.build(CATALOG, data, cls.db_path)

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def setUp(self):
        self._patch = mock.patch.object(db, "CATALOG_DB", self.db_path)
        self._patch.start()

    def tearDown(self):
        self._patch.stop()

    def test_count_books(self):
        self.assertEqual(db.count_books("RU"), 3)
        self.assertEqual(db.count_books("GB"), 1)
        self.assertEqual(db.count_books("TH"), 0)
        self.assertEqual(db.count_books(None), 0)

    def test_random_books_returns_all_when_k_large(self):
        books = db.random_books("RU", k=20)
        self.assertEqual(len(books), 3)
        self.assertEqual({b["title_orig"] for b in books},
                         {"Война и мир", "Stikhi", "No genre"})

    def test_random_books_respects_k(self):
        self.assertEqual(len(db.random_books("RU", k=2)), 2)
        self.assertEqual(db.random_books("RU", k=0), [])

    def test_empty_country_gives_empty_list(self):
        self.assertEqual(db.random_books("TH"), [])

    def test_transnational_gives_empty_list(self):
        self.assertEqual(db.random_books(None), [])
        self.assertEqual(db.count_books(None), 0)

    def test_book_in_two_countries_is_one_row(self):
        books_ru = {b["title_orig"] for b in db.random_books("RU")}
        books_gb = {b["title_orig"] for b in db.random_books("GB")}
        self.assertIn("Война и мир", books_ru)
        self.assertIn("Война и мир", books_gb)
        with db._connect(self.db_path) as conn:
            n = conn.execute("SELECT COUNT(*) FROM books WHERE qid = 'Q100'").fetchone()[0]
        self.assertEqual(n, 1)

    def test_display_and_genres(self):
        by_orig = {b["title_orig"]: b for b in db.random_books("RU")}
        self.assertEqual(by_orig["Война и мир"]["title_display"], "Война и мир")
        self.assertEqual(by_orig["Stikhi"]["title_display"], "Stikhi")
        self.assertEqual(by_orig["Война и мир"]["genres"], ["роман"])
        # Q999 нет в справочнике: в список названий не попадает, книга на месте.
        self.assertEqual(by_orig["Stikhi"]["genres"], ["поэзия"])
        self.assertEqual(by_orig["No genre"]["genres"], [])

    def test_random_entry_has_iso(self):
        for _ in range(20):
            e = db.random_entry()
            if e["type"] == "country":
                self.assertIsNotNone(e["iso_alpha2"])
            else:
                self.assertIsNone(e["iso_alpha2"])


if __name__ == "__main__":
    unittest.main()
