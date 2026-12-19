 """Flask-приложение: вход, случайная страна или надкатегория, сохранение чтения.

Этап 1-2: книги пока не подключены (find_books возвращает пустой список).
HTML-шаблоны лежат строками здесь же, потому что папку templates/ автоматически создать нельзя.
"""

from __future__ import annotations

import functools
import os

import db
from flask import (
    Flask,
    flash,
    get_flashed_messages,
    redirect,
    render_template_string,
    request,
    session,
    url_for,
)
from markupsafe import Markup
from werkzeug.security import check_password_hash, generate_password_hash

MIN_PASSWORD_LEN = 6

app = Flask(__name__)
_secret = os.environ.get("FLASK_SECRET_KEY")
if not _secret:
    raise RuntimeError("Не задана системная переменная окружения FLASK_SECRET_KEY")
app.secret_key = _secret

db.init_reading_db()


# --- Шаблоны -----------------------------------------------------------------

PAGE = """<!doctype html>
<html lang="ru">
<head>
<meta charset="utf-8">
<title>{{ title }}</title>
<style>
  body { font-family: sans-serif; max-width: 760px; margin: 2em auto; padding: 0 1em; }
  nav { margin-bottom: 1.5em; }
  .ok { color: #070; }
  .err { color: #b00; }
  label { display: block; margin: .4em 0; }
</style>
</head>
<body>
<nav>
{% if session.get('reader_id') %}
  Вы: {{ session.get('login') }} |
  <a href="{{ url_for('index') }}">Главная</a> |
  <a href="{{ url_for('my_readings') }}">Мои книги</a> |
  <a href="{{ url_for('logout') }}">Выйти</a>
{% else %}
  <a href="{{ url_for('login') }}">Вход</a> |
  <a href="{{ url_for('register') }}">Регистрация</a>
{% endif %}
</nav>
{% for msg in messages %}<p class="ok">{{ msg }}</p>{% endfor %}
{{ body }}
</body>
</html>
"""

AUTH_FORM = """
<h1>{{ heading }}</h1>
<form method="post">
  <label>Логин <input name="login" required maxlength="64"></label>
  <label>Пароль <input name="password" type="password" required></label>
  <button type="submit">{{ button }}</button>
</form>
"""

INDEX_BODY = """
<h1>{{ entry.name }}</h1>
<p>{{ 'Страна' if entry.type == 'country' else 'Надкатегория (древние культуры)' }}</p>

{% if books %}
  <form method="post" action="{{ url_for('save') }}">
    {% for b in books %}
      <label>
        <input type="radio" name="book_index" value="{{ loop.index0 }}" required>
        {{ b.title_display }}{% if b.author %} - {{ b.author }}{% endif %}{% if b.year %}, {{ b.year }}{% endif %}
      </label>
    {% endfor %}
    <button type="submit">Сохранить</button>
  </form>
{% else %}
  <p class="err">Книги пока не подключены (этап 3). Список не выдумываем.</p>
{% endif %}

<form method="post" action="{{ url_for('spin') }}">
  <button type="submit">Другая страна / категория</button>
</form>
"""

MY_BODY = """
<h1>Прочитано</h1>
{% if readings %}
<ul>
{% for r in readings %}
  <li>{{ r.country_name or r.country_id }}: {{ r.book_title_ru ~ ' (' ~ r.book_title_orig ~ ')' if r.book_title_ru else r.book_title_orig }}
      {% if r.author %} - {{ r.author }}{% endif %}{% if r.year %}, {{ r.year }}{% endif %}</li>
{% endfor %}
</ul>
{% else %}
<p>Пока ничего не сохранено.</p>
{% endif %}
"""


def render_page(title: str, body: str, **context) -> str:
    body_html = render_template_string(body, **context)
    return render_template_string(
        PAGE,
        title=title,
        body=Markup(body_html),
        messages=get_flashed_messages(),
    )


# --- Вспомогательные функции -------------------------------------------------

def login_required(view):
    @functools.wraps(view)
    def wrapper(*args, **kwargs):
        if "reader_id" not in session:
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    return wrapper


def find_books(entry: dict) -> list[dict]:
    """Заглушка до этапа 3 (sources.py: Wikidata + Open Library).

    Ожидаемый формат элемента:
        {
          "title_display": "Русское1, Русское2 (Оригинал)",
          "title_ru": "Русское1, Русское2" или None,
          "title_orig": "Оригинал",
          "author": "...", "year": 1866, "genre": "...", "source": "wikidata"
        }
    """
    return []


def pick_new_entry() -> None:
    entry = db.random_entry()
    session["current"] = entry
    session["books"] = find_books(entry)


# --- Маршруты ----------------------------------------------------------------

@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        login_name = request.form.get("login", "").strip()
        password = request.form.get("password", "")
        if not login_name or len(password) < MIN_PASSWORD_LEN:
            flash(f"Логин не пустой, пароль не короче {MIN_PASSWORD_LEN} символов.")
        elif db.create_reader(login_name, generate_password_hash(password)) is None:
            flash("Такой логин уже занят.")
        else:
            flash("Регистрация выполнена, теперь войдите.")
            return redirect(url_for("login"))
    return render_page("Регистрация", AUTH_FORM, heading="Регистрация", button="Создать")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        login_name = request.form.get("login", "").strip()
        password = request.form.get("password", "")
        reader = db.get_reader_by_login(login_name)
        if reader and check_password_hash(reader["password_hash"], password):
            session.clear()
            session["reader_id"] = reader["id"]
            session["login"] = reader["login"]
            return redirect(url_for("index"))
        flash("Неверный логин или пароль.")
    return render_page("Вход", AUTH_FORM, heading="Вход", button="Войти")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
@login_required
def index():
    if "current" not in session:
        pick_new_entry()
    return render_page(
        session["current"]["name"],
        INDEX_BODY,
        entry=session["current"],
        books=session.get("books", []),
    )


@app.route("/spin", methods=["POST"])
@login_required
def spin():
    pick_new_entry()
    return redirect(url_for("index"))


@app.route("/save", methods=["POST"])
@login_required
def save():
    entry = session.get("current")
    books = session.get("books", [])
    try:
        book = books[int(request.form["book_index"])]
    except (KeyError, ValueError, IndexError):
        flash("Выберите книгу из списка.")
        return redirect(url_for("index"))

    if entry is None:
        flash("Сначала выберите страну.")
        return redirect(url_for("index"))

    added = db.add_reading(
        reader_id=session["reader_id"],
        country_id=entry["id"],
        book_title_orig=book["title_orig"],
        title_ru=book.get("title_ru"),
        author=book.get("author"),
        year=book.get("year"),
        genre=book.get("genre"),
        source=book.get("source"),
    )
    flash("Сохранено." if added else "Эта книга уже есть в вашем списке.")
    return redirect(url_for("index"))


@app.route("/my")
@login_required
def my_readings():
    readings = db.list_readings(session["reader_id"])
    for r in readings:
        r["country_name"] = db.get_item_name(r["country_id"])
    return render_page("Мои книги", MY_BODY, readings=readings)


if __name__ == "__main__":
    app.run(debug=True)
