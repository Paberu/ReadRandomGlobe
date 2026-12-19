#!/usr/bin/env python3
"""Сборка данных для catalog.db. Запускается локально, с сетью, не при деплое.

Этап 1: режим report.
  Проходит по всем странам из catalog.json, собирает писателей и их связи:
  гражданство (P27), страна рождения (P19 -> P17), этническая группа (P172).
  Результат по каждой стране сохраняется в data/_work/<ISO>.json (контрольная точка).
  В конце печатает значения, которых нет в data/state_map.json. Этот список
  заполняет человек, после чего запускается следующий этап.

Этап 2 (pool): режим pool.
  Для каждой страны берёт топ-POOL_WRITERS писателей по sitelinks (правило отбора из sources.py,
  спорные пропускаются), до BOOKS_PER_WRITER книг на писателя по sitelinks книги.
  Пишет data/books/<ISO>.json (формат для deploy_db.py). Жанры: все P136 без фильтрации.
  Итог: data/_work/pool_report.txt, в консоли та же сводка.

Использование:
    python build_refs.py report            # продолжает с контрольных точек
    python build_refs.py report --force    # перекачать все страны заново
    python build_refs.py pool              # книги для всех стран, готовые пропускаются
    python build_refs.py pool --only RU GB TH   # проверка на нескольких странах
    python build_refs.py pool --force      # пересобрать все

Файлы:
    data/state_map.json      QID -> список ISO-кодов. Заполняете вы.
    data/_work/<ISO>.json    контрольные точки, можно удалять
    data/_work/report.txt    итоговый отчёт
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import defaultdict
from pathlib import Path

import requests

from sources import _qid, _query, _value, fetch_writers

ROOT = Path(__file__).resolve().parent
CATALOG = ROOT / "catalog.json"
DATA = ROOT / "data"
WORK = DATA / "_work"
STATE_MAP = DATA / "state_map.json"
REPORT = WORK / "report.txt"
PAUSE_SEC = 1.0
LABEL_BATCH = 100

# Пул книг (режим pool).
BOOKS_DIR = DATA / "books"
POOL_REPORT = WORK / "pool_report.txt"
POOL_WRITERS = 30        # топ писателей страны по sitelinks
BOOKS_PER_WRITER = 10    # топ книг писателя по sitelinks книги
POOL_BATCH = 10          # писателей в одном запросе книг
BOOK_TYPES = "wd:Q8261 wd:Q49084 wd:Q149537 wd:Q5185279 wd:Q1344 wd:Q7725634"

# Книги писателей с ru/en-метками, годом и жанрами (P136) в одной строке на книгу.
# Жанры агрегируем через GROUP_CONCAT, чтобы не плодить строки по жанрам.
BOOKS_POOL = """
SELECT ?book ?writer ?sitelinks ?lang ?title (MIN(?y) AS ?year)
       (GROUP_CONCAT(DISTINCT STR(?genre); separator=" ") AS ?genres) WHERE {{
  VALUES ?writer {{ {writers} }}
  ?book wdt:P50 ?writer;
        wdt:P31 ?type;
        wikibase:sitelinks ?sitelinks;
        rdfs:label ?title.
  VALUES ?type {{ {types} }}
  FILTER(LANG(?title) IN ("ru", "en"))
  BIND(LANG(?title) AS ?lang)
  OPTIONAL {{ ?book wdt:P577 ?date. BIND(YEAR(?date) AS ?y) }}
  OPTIONAL {{ ?book wdt:P136 ?genre. }}
}}
GROUP BY ?book ?writer ?sitelinks ?lang ?title
"""

# QID стран по ISO-коду (P297).
COUNTRY_QIDS = """
SELECT ?iso ?country WHERE {{
  VALUES ?iso {{ {isos} }}
  ?country wdt:P297 ?iso.
}}
"""

# Писатели страны по гражданству и по рождению отдельными запросами:
# один запрос с UNION на больших странах (GB) даёт 500 у Wikidata.
# Результаты сливаем в Python.
WRITERS_BY_CITIZENSHIP = """
SELECT DISTINCT ?writer ?cit ?birth ?eth WHERE {{
  ?country wdt:P297 "{iso}".
  ?writer wdt:P27 ?country;
          wdt:P106 wd:Q36180.
  OPTIONAL {{ ?writer wdt:P27 ?cit. }}
  OPTIONAL {{ ?writer wdt:P19/wdt:P17 ?birth. }}
  OPTIONAL {{ ?writer wdt:P172 ?eth. }}
}}
"""

WRITERS_BY_BIRTH = """
SELECT DISTINCT ?writer ?cit ?birth ?eth WHERE {{
  ?country wdt:P297 "{iso}".
  ?writer wdt:P19/wdt:P17 ?country;
          wdt:P106 wd:Q36180.
  OPTIONAL {{ ?writer wdt:P27 ?cit. }}
  OPTIONAL {{ ?writer wdt:P19/wdt:P17 ?birth. }}
  OPTIONAL {{ ?writer wdt:P172 ?eth. }}
}}
"""

# В отчёте показываем только значения, у которых не меньше стольких писателей.
MIN_WRITERS_IN_REPORT = 5

LABELS = """
SELECT ?item ?label WHERE {{
  VALUES ?item {{ {items} }}
  ?item rdfs:label ?label.
  FILTER(LANG(?label) IN ("ru", "en"))
}}
"""

KINDS = ("cit", "birth", "eth")
KIND_NAMES = {"cit": "гражданство", "birth": "рождение", "eth": "этнос"}


def load_countries() -> list[str]:
    catalog = json.loads(CATALOG.read_text(encoding="utf-8"))
    return [i["iso_alpha2"] for i in catalog["items"] if i["type"] == "country"]


def load_state_map(valid_isos: set[str]) -> tuple[set[str], list[str]]:
    """Возвращает (QID, которые корректно отображены в ISO, QID с ошибками)."""
    if not STATE_MAP.exists():
        DATA.mkdir(exist_ok=True)
        STATE_MAP.write_text("{}\n", encoding="utf-8")
        print(f"Создан шаблон {STATE_MAP}: заполните по отчёту.")
    raw = json.loads(STATE_MAP.read_text(encoding="utf-8"))
    mapped, bad = set(), []
    for qid, entry in raw.items():
        if qid.startswith("_"):
            continue  # служебные ключи пропускаем
        codes = entry.get("iso", []) if isinstance(entry, dict) else []
        if codes and all(c in valid_isos for c in codes):
            mapped.add(qid)
        else:
            bad.append(qid)
    return mapped, bad


def fetch_country_qids(isos: list[str]) -> dict[str, str]:
    """{QID страны: ISO-код}."""
    values = " ".join(f'"{i}"' for i in isos)
    rows = _query(COUNTRY_QIDS.format(isos=values))
    return {_qid(_value(b, "country")): _value(b, "iso") for b in rows}


def load_or_fetch_country(iso: str, force: bool) -> dict:
    """Возвращает данные страны, из контрольной точки или из Wikidata."""
    path = WORK / f"{iso}.json"
    if path.exists() and not force:
        return json.loads(path.read_text(encoding="utf-8"))

    rows = []
    for template in (WRITERS_BY_CITIZENSHIP, WRITERS_BY_BIRTH):
        rows += _query(template.format(iso=iso))
        time.sleep(PAUSE_SEC)
    writers: dict[str, dict[str, set]] = defaultdict(lambda: {k: set() for k in KINDS})
    for b in rows:
        w = writers[_qid(_value(b, "writer"))]
        for kind in KINDS:
            q = _qid(_value(b, kind))
            if q:
                w[kind].add(q)

    data = {"writers": {
        wqid: {kind: sorted(vals) for kind, vals in links.items()}
        for wqid, links in writers.items()
    }}
    WORK.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    return data


def fetch_all_countries(isos: list[str], force: bool) -> list[str]:
    """Качает страны по очереди, печатает прогресс. Возвращает список ошибок."""
    total = len(isos)
    times: list[float] = []
    failed: list[str] = []
    for n, iso in enumerate(isos, 1):
        cached = (WORK / f"{iso}.json").exists() and not force
        t0 = time.time()
        try:
            data = load_or_fetch_country(iso, force)
        except requests.RequestException as exc:
            failed.append(iso)
            print(f"[{n:>3}/{total}] {iso}: ОШИБКА {exc}")
            continue

        if cached:
            print(f"[{n:>3}/{total}] {iso}: из контрольной точки, писателей {len(data['writers'])}")
            continue

        elapsed = time.time() - t0
        times.append(elapsed)
        remaining = total - n
        avg = sum(times) / len(times)
        eta_min = avg * remaining / 60
        print(f"[{n:>3}/{total}] {iso}: писателей {len(data['writers'])}, "
              f"{elapsed:.1f} с, осталось ~{eta_min:.0f} мин")
        time.sleep(PAUSE_SEC)
    return failed


def collect_unmapped(isos, country_qids, mapped):
    """Значения связей, которых нет ни в справочнике стран, ни в state_map."""
    seen = defaultdict(lambda: {"kinds": set(), "writers": set(), "countries": set()})
    for iso in isos:
        path = WORK / f"{iso}.json"
        if not path.exists():
            continue
        data = json.loads(path.read_text(encoding="utf-8"))
        for wqid, links in data["writers"].items():
            for kind in KINDS:
                for q in links.get(kind, []):
                    if q in country_qids or q in mapped:
                        continue
                    s = seen[q]
                    s["kinds"].add(kind)
                    s["writers"].add(wqid)
                    s["countries"].add(iso)
    return seen


def fetch_labels(qids) -> dict[str, str]:
    """{QID: название}, русское предпочтительнее английского."""
    labels: dict[str, str] = {}
    qids = sorted(qids)
    for start in range(0, len(qids), LABEL_BATCH):
        batch = qids[start:start + LABEL_BATCH]
        values = " ".join(f"wd:{q}" for q in batch)
        for b in _query(LABELS.format(items=values)):
            q = _qid(_value(b, "item"))
            text = _value(b, "label")
            lang = (b.get("label") or {}).get("xml:lang", "")
            if q and text and (q not in labels or lang == "ru"):
                labels[q] = text
        time.sleep(PAUSE_SEC)
    return labels


def format_report(seen, labels) -> str:
    all_rows = sorted(seen.items(), key=lambda kv: len(kv[1]["writers"]), reverse=True)
    rows = [kv for kv in all_rows if len(kv[1]["writers"]) >= MIN_WRITERS_IN_REPORT]
    hidden = len(all_rows) - len(rows)
    lines = [
        f"{'QID':<12} {'писат.':>6}  {'откуда':<22} {'страны':<20} название",
        "-" * 100,
    ]
    for qid, s in rows:
        kinds = ", ".join(sorted(KIND_NAMES[k] for k in s["kinds"]))
        countries = sorted(s["countries"])
        shown = ", ".join(countries[:6]) + (" ..." if len(countries) > 6 else "")
        name = labels.get(qid, "(нет метки)")
        lines.append(f"{qid:<12} {len(s['writers']):>6}  {kinds:<22} {shown:<20} {name}")
    lines.append("")
    lines.append(f"Показано значений (от {MIN_WRITERS_IN_REPORT} писателей): {len(rows)}")
    lines.append(f"Скрыто мелких значений: {hidden} (их можно не отображать, в базе они не нужны)")
    return "\n".join(lines)


def _query_books(batch: list[str]) -> list[dict]:
    """Запрос книг пачки. Если пачка падает (таймаут), делим её пополам, до одного писателя."""
    values = " ".join(f"wd:{q}" for q in batch)
    try:
        return _query(BOOKS_POOL.format(writers=values, types=BOOK_TYPES), label="pool_books")
    except requests.RequestException:
        if len(batch) == 1:
            raise
        mid = len(batch) // 2
        return _query_books(batch[:mid]) + _query_books(batch[mid:])


def collect_books(rows: list[dict], writers: dict[str, dict]) -> dict[str, dict]:
    """Сворачивает строки (книга x язык) в одну запись на книгу."""
    books: dict[tuple[str, str], dict] = {}
    for b in rows:
        bq = _qid(_value(b, "book"))
        wq = _qid(_value(b, "writer"))
        e = books.setdefault((bq, wq), {
            "writer": wq, "sitelinks": int(_value(b, "sitelinks") or 0),
            "year": None, "titles": {}, "genres": set(),
        })
        lang, title = _value(b, "lang"), _value(b, "title")
        if lang and title:
            e["titles"].setdefault(lang, title)
        year = _value(b, "year")
        if year and e["year"] is None:
            e["year"] = int(year)
        for g in (_value(b, "genres") or "").split():
            if _qid(g):
                e["genres"].add(_qid(g))
    return books


def fetch_pool(iso: str) -> list[dict]:
    """Пул книг одной страны: топ-POOL_WRITERS писателей, по BOOKS_PER_WRITER книг каждому."""
    included, _disputed = fetch_writers(iso)  # спорные не берём
    top = included[:POOL_WRITERS]
    if not top:
        return []
    writers = {w["qid"]: w for w in top}
    qids = list(writers)

    rows: list[dict] = []
    for start in range(0, len(qids), POOL_BATCH):
        rows += _query_books(qids[start:start + POOL_BATCH])
        time.sleep(PAUSE_SEC)

    books = collect_books(rows, writers)
    by_writer: dict[str, list] = defaultdict(list)
    for (bq, wq), e in books.items():
        by_writer[wq].append((bq, e))

    records = []
    for wq, lst in by_writer.items():
        if wq not in writers:
            continue
        lst.sort(key=lambda x: x[1]["sitelinks"], reverse=True)
        for bq, e in lst[:BOOKS_PER_WRITER]:
            titles = e["titles"]
            records.append({
                "qid": bq,
                "title_ru": titles.get("ru"),
                "title_orig": titles.get("en") or titles.get("ru"),
                "author_qid": wq,
                "author": writers[wq]["name"],
                "year": e["year"],
                "sitelinks": e["sitelinks"],
                "reason": "author",
                "genres": sorted(e["genres"]),
            })
    records.sort(key=lambda r: r["sitelinks"], reverse=True)
    return records


def run_pool(only: list[str] | None, force: bool) -> int:
    """Пишет data/books/<ISO>.json. Страна, для которой файл уже есть, пропускается."""
    isos = load_countries()
    if only:
        wanted = {c.upper() for c in only}
        unknown = wanted - set(isos)
        if unknown:
            print(f"Неизвестные ISO: {', '.join(sorted(unknown))}")
        isos = [i for i in isos if i in wanted]
    BOOKS_DIR.mkdir(parents=True, exist_ok=True)

    total = len(isos)
    failed: list[str] = []
    for n, iso in enumerate(isos, 1):
        path = BOOKS_DIR / f"{iso}.json"
        if path.exists() and not force:
            continue
        try:
            records = fetch_pool(iso)
        except requests.RequestException as exc:
            failed.append(iso)
            print(f"[{n:>3}/{total}] {iso}: ОШИБКА {exc}")
            continue
        path.write_text(json.dumps(records, ensure_ascii=False, indent=1), encoding="utf-8")
        print(f"[{n:>3}/{total}] {iso}: книг {len(records)}")
        time.sleep(PAUSE_SEC)

    text = format_pool_report(isos, failed)
    WORK.mkdir(parents=True, exist_ok=True)
    POOL_REPORT.write_text(text, encoding="utf-8")
    print("\n" + text)
    print(f"\nСводка сохранена в {POOL_REPORT}")
    return 1 if failed else 0


def format_pool_report(isos: list[str], failed: list[str]) -> str:
    """Короткая сводка по всем файлам data/books для выбранных стран."""
    counts: dict[str, int] = {}
    unique: set[str] = set()
    links = 0
    for iso in isos:
        path = BOOKS_DIR / f"{iso}.json"
        if not path.exists():
            continue
        records = json.loads(path.read_text(encoding="utf-8"))
        counts[iso] = len(records)
        links += len(records)
        unique.update(r["qid"] for r in records)
    full = sum(1 for n in counts.values() if n >= POOL_WRITERS * BOOKS_PER_WRITER)
    empty = sorted(i for i, n in counts.items() if n == 0)
    nonempty = sorted((n, i) for i, n in counts.items() if n > 0)
    lines = [
        f"Стран обработано: {len(counts)} из {len(isos)}",
        f"Стран с полным пулом (300): {full}",
        f"Стран с книгами: {len(nonempty)}, без книг: {len(empty)}",
        f"Уникальных книг: {len(unique)}, связей книга-страна: {links}",
        f"Ошибки (повторить запуском pool): {', '.join(failed) or 'нет'}",
        "Самые маленькие непустые пулы:",
    ]
    lines += [f"  {i}: {n}" for n, i in nonempty[:10]]
    lines.append(f"Без книг: {', '.join(empty) or 'нет'}")
    return "\n".join(lines)


def run_report(force: bool) -> int:
    isos = load_countries()
    mapped, bad = load_state_map(set(isos))
    if bad:
        print(f"Ошибки в state_map.json (нет ISO или пустой список): {', '.join(bad)}")

    print(f"Загружаю QID стран для {len(isos)} ISO-кодов...")
    country_qids = fetch_country_qids(isos)
    print(f"  найдено {len(country_qids)} QID")

    failed = fetch_all_countries(isos, force)
    if failed:
        print(f"\nНе удалось: {', '.join(failed)}. Запустите report ещё раз: готовые страны пропустятся.")

    seen = collect_unmapped(isos, country_qids, mapped)
    print(f"\nЗначений без отображения: {len(seen)}. Получаю названия...")
    labels = fetch_labels(seen.keys())

    text = format_report(seen, labels)
    WORK.mkdir(parents=True, exist_ok=True)
    REPORT.write_text(text, encoding="utf-8")
    print("\n" + text)
    print(f"\nОтчёт сохранён в {REPORT}")
    return 1 if failed else 0


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Сборка данных для catalog.db")
    parser.add_argument("command", choices=["report", "pool"])
    parser.add_argument("--force", action="store_true", help="перекачать все страны")
    parser.add_argument("--only", nargs="+", help="только эти ISO-коды (для pool)")
    args = parser.parse_args()
    if args.command == "report":
        return run_report(args.force)
    if args.command == "pool":
        return run_pool(args.only, args.force)
    return 2


if __name__ == "__main__":
    sys.exit(main())
