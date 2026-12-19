"""Внешние источники книг: Wikidata.

Правило отбора писателя для страны X:
  1. Есть гражданство (P27) и оно только одно, и это X -> включить (критерий: citizenship).
  2. Гражданства нет, но родился в X (P19 -> P17) -> включить (критерий: birth).
  3. Спорный случай -> НЕ включать автоматически, отметить как disputed:
     - несколько гражданств, в том числе X;
     - гражданство одно, но родился в другой стране;
     - родился в X, гражданство другое (пример: Айн Рэнд).
     Спорные будут передаваться в llm.py (шаг 5). Пока вызова модели нет.
  4. Остальное -> исключить.

Порядок: писатели по известности (sitelinks их статьи), затем книги пачками по BATCH_SIZE.

Запуск для проверки одной страны (ISO alpha-2, для Великобритании GB, не EN):

    python sources.py RU
    python sources.py GB
"""

from __future__ import annotations

import json
import sys
import time
from datetime import datetime
from pathlib import Path

import requests

WIKIDATA_ENDPOINT = "https://query.wikidata.org/sparql"
# HTTP-заголовки передаются в latin-1, поэтому здесь только ASCII.
USER_AGENT = "ReadRandomGlobe/0.1 (educational prototype; contact: local)"
TIMEOUT_SEC = 120
MAX_WRITERS = 300        # сколько писателей берём в список книг (уже отсортированных по известности)
BATCH_SIZE = 40          # писателей в одном запросе книг
PAUSE_SEC = 1.0          # пауза между пачками книг
RETRIES = 3              # всего попыток на один запрос
RETRY_BASE_SEC = 5.0     # первая пауза перед повтором, далее удваивается
RETRY_STATUSES = {429, 500, 502, 503, 504}

# Кандидаты: писатели с гражданством X или местом рождения в X.
# Одна строка на пару (писатель, гражданство, место рождения), поэтому
# результат группируем в Python. Все связи получаем в одном запросе.
CANDIDATE_WRITERS = """
SELECT ?country ?writer ?writerName ?sitelinks ?cit ?birth WHERE {{
  ?country wdt:P297 "{iso}".
  {{ ?writer wdt:P27 ?country. }}
  UNION
  {{ ?writer wdt:P19/wdt:P17 ?country. }}
  ?writer wdt:P106 wd:Q36180;
          wikibase:sitelinks ?sitelinks;
          rdfs:label ?writerName.
  FILTER(LANG(?writerName) IN ("ru", "en"))
  OPTIONAL {{ ?writer wdt:P27 ?cit. }}
  OPTIONAL {{ ?writer wdt:P19/wdt:P17 ?birth. }}
}}
"""

# Книги указанных писателей. Типы перечислены явно, без обхода подклассов (P279*).
BOOKS_BY_WRITERS = """
SELECT ?book ?bookTitle ?writer ?sitelinks ?year WHERE {{
  VALUES ?writer {{ {writers} }}
  ?book wdt:P50 ?writer;
        wdt:P31 ?type.
  VALUES ?type {{ wd:Q8261 wd:Q49084 wd:Q149537 wd:Q5185279 wd:Q1344 wd:Q7725634 }}
  ?book wikibase:sitelinks ?sitelinks.
  OPTIONAL {{ ?book wdt:P577 ?date. BIND(YEAR(?date) AS ?year) }}
  SERVICE wikibase:label {{
    bd:serviceParam wikibase:language "ru,en".
    ?book rdfs:label ?bookTitle.
  }}
}}
"""


# Формат JSON Lines, одна запись на попытку запроса.
LOG_PATH = Path(__file__).resolve().parent / "data" / "_work" / "wikidata_log.jsonl"


def _log(record: dict) -> None:
    """Одна строка JSON на каждую попытку запроса. Ошибка записи лога не должна ломать выгрузку."""
    try:
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        record["ts"] = datetime.now().isoformat(timespec="seconds")
        with LOG_PATH.open("a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        pass


def _query(sparql: str, label: str = "") -> list[dict]:
    """Запрос к Wikidata с повторами. Каждая попытка пишется в data/_work/wikidata_log.jsonl.

    label - короткое имя операции для лога (например, 'genre_count').
    """
    delay = RETRY_BASE_SEC
    head = " ".join(sparql.split())[:120]
    for attempt in range(1, RETRIES + 1):
        base = {"label": label, "attempt": attempt, "query_head": head}
        t0 = time.time()
        try:
            response = requests.get(
                WIKIDATA_ENDPOINT,
                params={"query": sparql, "format": "json"},
                headers={"User-Agent": USER_AGENT, "Accept": "application/sparql-results+json"},
                timeout=TIMEOUT_SEC,
            )
        except requests.RequestException as exc:
            # Обрыв, сброс соединения, таймаут чтения: временные, повторяем.
            _log({**base, "result": "network", "error": type(exc).__name__,
                  "detail": str(exc)[:300], "sec": round(time.time() - t0, 1)})
            if attempt == RETRIES:
                raise
            time.sleep(delay)
            delay *= 2
            continue

        sec = round(time.time() - t0, 1)
        if response.status_code == 200:
            _log({**base, "result": "ok", "status": 200, "sec": sec})
            return response.json()["results"]["bindings"]

        retry_after = response.headers.get("Retry-After", "")
        # Тело ответа Wikidata при 500/504 часто содержит текст про таймаут: сохраняем его.
        _log({**base, "result": "http", "status": response.status_code, "sec": sec,
              "retry_after": retry_after, "body": response.text[:300]})
        # 500 с текстом SPARQL-QUERY - ошибка выполнения запроса (чаще всего таймаут 60 с).
        # Она детерминирована: повтор того же запроса даёт то же самое, поэтому не повторяем.
        query_failed = response.status_code == 500 and "SPARQL-QUERY" in response.text
        if query_failed or response.status_code not in RETRY_STATUSES or attempt == RETRIES:
            response.raise_for_status()
        # Если сервер сказал Retry-After, ждём не меньше его, иначе - обычную паузу.
        wait = max(delay, float(retry_after)) if retry_after.isdigit() else delay
        time.sleep(wait)
        delay *= 2
    raise RuntimeError("недостижимо: цикл всегда возвращает или бросает")


def _value(binding: dict, key: str) -> str | None:
    cell = binding.get(key)
    return cell["value"] if cell else None


def _qid(uri: str | None) -> str | None:
    return uri.rsplit("/", 1)[-1] if uri else None


def classify(target: str, citizenships: set[str], births: set[str]) -> tuple[str, str]:
    """Возвращает (статус, пояснение). Статус: include | disputed | exclude.

    Для include пояснение - критерий: 'citizenship' или 'birth'.
    Для disputed - текст причины, по которой нужна проверка моделью.
    """
    if not citizenships:
        if target in births:
            return "include", "birth"
        return "exclude", ""

    if target in citizenships:
        if len(citizenships) == 1 and (not births or target in births):
            return "include", "citizenship"
        if len(citizenships) > 1:
            return "disputed", f"несколько гражданств ({len(citizenships)})"
        return "disputed", "гражданство здесь, родился в другой стране"

    if target in births:
        return "disputed", "родился здесь, гражданство другое"
    return "exclude", ""


def fetch_writers(iso_alpha2: str) -> tuple[list[dict], list[dict]]:
    """Возвращает (включённые писатели, спорные писатели), оба по убыванию известности.

    Каждый элемент: {"qid", "name", "sitelinks", "detail"}.
    Включённых ограничиваем MAX_WRITERS; спорные отдаём все (для будущей проверки моделью).
    """
    iso = iso_alpha2.upper()
    rows = _query(CANDIDATE_WRITERS.format(iso=iso))
    if not rows:
        return [], []

    target = _qid(_value(rows[0], "country"))
    people: dict[str, dict] = {}
    for b in rows:
        qid = _qid(_value(b, "writer"))
        p = people.setdefault(qid, {
            "name": None, "lang": "", "sitelinks": 0,
            "citizenships": set(), "births": set(),
        })
        name = _value(b, "writerName")
        lang = (b.get("writerName") or {}).get("xml:lang", "")
        # Предпочитаем русское имя; если есть только английское, берём его.
        if name and name != qid and (p["name"] is None or (lang == "ru" and p["lang"] != "ru")):
            p["name"], p["lang"] = name, lang
        p["sitelinks"] = max(p["sitelinks"], int(_value(b, "sitelinks") or 0))
        if cit := _qid(_value(b, "cit")):
            p["citizenships"].add(cit)
        if birth := _qid(_value(b, "birth")):
            p["births"].add(birth)

    included, disputed = [], []
    for qid, p in people.items():
        if not p["name"]:
            continue  # без метки ru/en пропускаем: иначе в списке будут QID
        status, detail = classify(target, p["citizenships"], p["births"])
        entry = {"qid": qid, "name": p["name"], "sitelinks": p["sitelinks"], "detail": detail}
        if status == "include":
            included.append(entry)
        elif status == "disputed":
            disputed.append(entry)

    included.sort(key=lambda e: e["sitelinks"], reverse=True)
    disputed.sort(key=lambda e: e["sitelinks"], reverse=True)
    return included[:MAX_WRITERS], disputed


def fetch_books(writers: list[dict]) -> list[dict]:
    """Книги включённых писателей, по убыванию известности книги."""
    by_qid = {w["qid"]: w for w in writers}
    qids = list(by_qid)
    books: dict[str, dict] = {}
    for start in range(0, len(qids), BATCH_SIZE):
        batch = qids[start:start + BATCH_SIZE]
        values = " ".join(f"wd:{q}" for q in batch)
        rows = _query(BOOKS_BY_WRITERS.format(writers=values))
        for b in rows:
            title = _value(b, "bookTitle")
            book_qid = _qid(_value(b, "book"))
            # Без метки label-сервис возвращает сам QID: такие записи не годятся.
            if not title or title == book_qid or book_qid in books:
                continue
            writer_qid = _qid(_value(b, "writer"))
            w = by_qid.get(writer_qid, {})
            year = _value(b, "year")
            books[book_qid] = {
                "book_qid": book_qid,
                "title": title,
                "writer": w.get("name"),
                "writer_qid": writer_qid,
                "criterion": w.get("detail"),
                "year": int(year) if year else None,
                "sitelinks": int(_value(b, "sitelinks") or 0),
                "source": "wikidata",
            }
        if start + BATCH_SIZE < len(qids):
            time.sleep(PAUSE_SEC)
    return sorted(books.values(), key=lambda x: x["sitelinks"], reverse=True)


def fetch_country(iso_alpha2: str) -> dict:
    """Полный результат по стране: включённые писатели, спорные, книги.

    Бросает requests.RequestException, если Wikidata не ответил после повторов.
    """
    included, disputed = fetch_writers(iso_alpha2)
    books = fetch_books(included) if included else []
    return {"writers": included, "disputed": disputed, "books": books}


if __name__ == "__main__":
    if len(sys.argv) != 2:
        print("Использование: python sources.py <ISO alpha-2>, например: python sources.py RU")
        sys.exit(2)
    code = sys.argv[1]
    try:
        result = fetch_country(code)
    except requests.RequestException as exc:
        print(f"Ошибка запроса к Wikidata: {exc}")
        sys.exit(1)

    print(f"{code}: писателей включено {len(result['writers'])}, "
          f"спорных {len(result['disputed'])}, книг {len(result['books'])}")

    print("\nСпорные (для проверки моделью позже):")
    for w in result["disputed"][:20]:
        print(f"  {w['name']} - {w['detail']} (sitelinks={w['sitelinks']})")

    print("\nКниги:")
    for item in result["books"][:20]:
        year = item["year"] or "----"
        print(f"  {year}  {item['title']} - {item['writer']} "
              f"[{item['criterion']}] (sitelinks={item['sitelinks']})")
