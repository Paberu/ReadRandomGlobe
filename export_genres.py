#!/usr/bin/env python3
"""Выгрузка литературных жанров из Wikidata. Запускается локально, с сетью.

Шаг 1: все элементы с P31 = литературный жанр (Q223393): метки ru/en и прямой родитель (P279).
Шаг 2: для каждого жанра число книг с P136 = жанр. Книги = те же типы, что в sources.py,
       иначе в счёт попадут фильмы и игры с жанрами.

Выход:
  data/_work/genres_all.json   все жанры с числом книг, для просмотра глазами
  data/genres.json             жанры с числом книг >= --min, вход для deploy_db.py

Запуск:
    python export_genres.py              # порог 1000
    python export_genres.py --min 300    # посмотреть при другом пороге
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import requests

from sources import _qid, _query, _value

ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
WORK = DATA / "_work"
PAUSE_SEC = 2.0
COUNT_BATCH = 10          # агрегат COUNT тяжёлый: на 50 жанрах Wikidata дал 500
COUNTS_CHECKPOINT = WORK / "genre_counts.json"

# Класс "литературный жанр". Если счёт будет 0, проверьте Q-номер на wikidata.org.
GENRES = """
SELECT ?genre ?label ?parent WHERE {{
  ?genre wdt:P31 wd:Q223393.
  ?genre rdfs:label ?label.
  FILTER(LANG(?label) IN ("ru", "en"))
  OPTIONAL {{ ?genre wdt:P279 ?parent. }}
}}
"""

# Типы книг: те же, что в sources.py (роман, рассказ, повесть, стихотворение, поэма, пьеса, литпроизведение).
COUNTS = """
SELECT ?genre (COUNT(DISTINCT ?work) AS ?n) WHERE {{
  VALUES ?genre {{ {genres} }}
  ?work wdt:P136 ?genre;
        wdt:P31 ?type.
  VALUES ?type {{ wd:Q8261 wd:Q49084 wd:Q149537 wd:Q5185279 wd:Q1344 wd:Q7725634 }}
}}
GROUP BY ?genre
"""


def fetch_genres() -> dict[str, dict]:
    genres: dict[str, dict] = {}
    for b in _query(GENRES.format()):
        qid = _qid(_value(b, "genre"))
        text = _value(b, "label")
        lang = (b.get("label") or {}).get("xml:lang", "")
        g = genres.setdefault(qid, {"qid": qid, "name_ru": None, "name_en": None, "parents": set()})
        if lang == "ru":
            g["name_ru"] = text
        elif lang == "en":
            g["name_en"] = text
        parent = _qid(_value(b, "parent"))
        if parent:
            g["parents"].add(parent)
    return genres


def _count_batch(batch: list[str], counts: dict[str, int], failed: list[str]) -> None:
    """Считает пачку. Если пачка упала с ошибкой запроса, делит её на одиночные жанры.

    Так один тяжёлый жанр не теряет весь набор из 10 соседей.
    """
    values = " ".join(f"wd:{q}" for q in batch)
    try:
        rows = _query(COUNTS.format(genres=values), label="genre_count")
    except requests.RequestException as exc:
        if len(batch) > 1:
            print(f"  пачка из {len(batch)} упала ({exc.__class__.__name__}), делю на одиночные")
            time.sleep(PAUSE_SEC)
            for q in batch:
                _count_batch([q], counts, failed)
            return
        failed.append(batch[0])
        print(f"  жанр {batch[0]}: ОШИБКА {exc.__class__.__name__}, пропущен")
        time.sleep(PAUSE_SEC)
        return
    for q in batch:
        counts[q] = 0  # жанры без книг в ответе не приходят: это 0
    for b in rows:
        counts[_qid(_value(b, "genre"))] = int(_value(b, "n"))


def count_books(qids) -> dict[str, int]:
    """Счёт книг по жанрам. Прогресс сохраняется после каждой пачки.

    Если пачка упала, она пропускается, а её жанры остаются без счёта.
    Повторный запуск продолжит с сохранённой точки и повторит только недостающие.
    """
    WORK.mkdir(parents=True, exist_ok=True)
    counts: dict[str, int] = {}
    if COUNTS_CHECKPOINT.exists():
        counts = json.loads(COUNTS_CHECKPOINT.read_text(encoding="utf-8"))
        print(f"  контрольная точка: уже посчитано {len(counts)} жанров")

    todo = sorted(q for q in qids if q not in counts)
    total = len(todo)
    failed: list[str] = []
    for start in range(0, total, COUNT_BATCH):
        batch = todo[start:start + COUNT_BATCH]
        _count_batch(batch, counts, failed)
        COUNTS_CHECKPOINT.write_text(json.dumps(counts, ensure_ascii=False), encoding="utf-8")
        done = min(start + COUNT_BATCH, total)
        print(f"  подсчёт книг: {done}/{total}")
        time.sleep(PAUSE_SEC)

    if failed:
        print(f"\nНе посчитано жанров: {len(failed)}. Запустите скрипт ещё раз: "
              f"уже посчитанные пропустятся.")
    return counts


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Выгрузка литературных жанров из Wikidata")
    parser.add_argument("--min", type=int, default=1000, help="порог книг для data/genres.json")
    args = parser.parse_args()

    print("Загружаю жанры...")
    genres = fetch_genres()
    print(f"  жанров найдено: {len(genres)}")

    print("Считаю книги по жанрам...")
    counts = count_books(genres.keys())

    for q, g in genres.items():
        g["books"] = counts.get(q, 0)
    everything = sorted(genres.values(), key=lambda g: g["books"], reverse=True)

    WORK.mkdir(parents=True, exist_ok=True)
    dump_all = [
        {"qid": g["qid"], "name_ru": g["name_ru"], "name_en": g["name_en"],
         "books": g["books"], "parents": sorted(g["parents"])}
        for g in everything
    ]
    (WORK / "genres_all.json").write_text(
        json.dumps(dump_all, ensure_ascii=False, indent=1), encoding="utf-8")

    kept = [g for g in everything if g["books"] >= args.min]
    kept_qids = {g["qid"] for g in kept}
    out = []
    no_ru = 0
    for g in kept:
        if not g["name_ru"]:
            no_ru += 1
        out.append({
            "qid": g["qid"],
            "name_ru": g["name_ru"] or g["name_en"] or g["qid"],
            # Родитель пишется, только если он тоже в выборке: иначе нарушится внешний ключ.
            "parent_qid": next((p for p in sorted(g["parents"]) if p in kept_qids), None),
        })
    DATA.mkdir(parents=True, exist_ok=True)
    (DATA / "genres.json").write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")

    with_books = sum(1 for g in everything if g["books"] > 0)
    print(f"\nЖанров всего: {len(everything)}, с книгами: {with_books}")
    print(f"Порог {args.min} книг: {len(kept)} жанров -> data/genres.json")
    if no_ru:
        print(f"  без русской метки (взято английское или QID): {no_ru}")
    print(f"Полный список с числом книг: {WORK / 'genres_all.json'}")
    print("\nТоп-30:")
    for g in everything[:30]:
        name = g["name_ru"] or g["name_en"] or g["qid"]
        print(f"  {g['books']:>7}  {name}  ({g['qid']})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
