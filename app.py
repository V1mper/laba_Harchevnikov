"""S/4HANA Lite — учебная ERP (FI, MM, SD, HR, PP).

Склад, отгрузка, зарплата и выпуск продукции создают проводки через post().
Роль режет меню и запрещает запись, каждое изменение пишется в журнал аудита.
"""
import csv
import hashlib
import hmac
import io
import json
import os
import random
import re
import sqlite3
from collections import defaultdict
from datetime import date, datetime, timedelta
from functools import wraps

from flask import Flask, Response, flash, g, redirect, render_template, request, session, url_for
from markupsafe import Markup, escape

import pdfdocs

app = Flask(__name__)
app.secret_key = "s4hana-lite-lab"
app.config["TEMPLATES_AUTO_RELOAD"] = True
DB_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "erp.db")
SCHEMA_VERSION = "4"
LOW_STOCK = 5

ROLES = {
    "admin": "Администратор",
    "accountant": "Бухгалтер",
    "sales": "Менеджер продаж",
    "warehouse": "Кладовщик",
    "hr": "Кадровик",
    "viewer": "Наблюдатель",
}
ROLE_TITLES = {**ROLES, "system": "Система"}
ROLE_ORDER = ("admin", "accountant", "sales", "warehouse", "hr", "viewer")
DEMO = [
    ("admin", "admin", "admin"),
    ("buh", "buh", "accountant"),
    ("sales", "sales", "sales"),
    ("sklad", "sklad", "warehouse"),
    ("kadry", "kadry", "hr"),
    ("guest", "guest", "viewer"),
]

READ = {
    "dashboard": ROLE_ORDER,
    "finance": ("admin", "accountant", "viewer"),
    "materials": ("admin", "warehouse", "sales", "accountant", "viewer"),
    "sales": ("admin", "sales", "warehouse", "accountant", "viewer"),
    "hr": ("admin", "hr", "accountant", "viewer"),
    "production": ("admin", "warehouse", "accountant", "viewer"),
    "logistics": ("admin", "warehouse", "sales", "accountant", "viewer"),
    "stats": ROLE_ORDER,
    "audit": ROLE_ORDER,
    "users": ROLE_ORDER,
}
WRITE = {
    "finance": {"admin", "accountant"},
    "materials": {"admin", "warehouse"},
    "sales": {"admin", "sales"},
    "hr": {"admin", "hr"},
    "production": {"admin", "warehouse"},
    "logistics": {"admin", "warehouse"},
    "users": {"admin"},
}
ENDPOINT_MODULE = {
    "dashboard": "dashboard", "finance": "finance", "materials": "materials", "receipt": "materials",
    "sales": "sales", "order_view": "sales", "order_to_trip": "logistics", "order_step": "sales", "hr": "hr", "payroll": "hr", "fire": "hr", "rehire": "hr",
    "production": "production", "prod_create": "production", "prod_run": "production",
    "order_waybill": "sales", "logistics": "logistics", "trip_create": "logistics", "driver_add": "logistics", "vehicle_add": "logistics",
    "trip_view": "logistics", "trip_action": "logistics", "order_deliver": "logistics", "trip_pdf": "logistics",
    "stats": "stats", "stats_export": "stats", "audit": "audit", "users": "users",
}
NAV = [
    ("dashboard", "Главная", "GL"),
    ("sales", "Продажи", "SD"),
    ("logistics", "Логистика", "LG"),
    ("materials", "Материалы", "MM"),
    ("production", "Производство", "PP"),
    ("finance", "Финансы", "FI"),
    ("hr", "Персонал", "HR"),
    ("stats", "Статистика", "BI"),
    ("audit", "Аудит", "AU"),
    ("users", "Роли", "RL"),
]
MODULE_TITLES = {ep: name for ep, name, _ in NAV}
CHILD_ACTIVE = {
    "receipt": "materials", "order_step": "sales", "payroll": "hr", "fire": "hr", "rehire": "hr",
    "prod_create": "production", "prod_run": "production", "stats_export": "stats",
    "order_waybill": "sales", "order_view": "sales", "order_to_trip": "sales", "trip_create": "logistics", "driver_add": "logistics", "vehicle_add": "logistics", "trip_view": "logistics",
    "trip_action": "logistics", "order_deliver": "logistics", "trip_pdf": "logistics",
}

ACCOUNTS = [
    ("10", "Материалы"), ("20", "Основное производство"), ("51", "Расчётный счёт"),
    ("60", "Расчёты с поставщиками"), ("62", "Расчёты с покупателями"), ("70", "Расчёты с персоналом"),
    ("80", "Уставный капитал"), ("90.1", "Выручка"), ("90.2", "Себестоимость продаж"),
]
ACC_NAMES = dict(ACCOUNTS)
ACC_OPTIONS = [(code, f"{code} · {title}") for code, title in ACCOUNTS]
DEPARTMENTS = ["Руководство", "Финансы", "Продажи", "Склад", "Кадры", "Производство", "ИТ"]
CATEGORY_WEIGHT = {"Электроника": 2.4, "Периферия": 0.6, "Оргтехника": 8.0, "Расходники": 0.4, "Мебель": 18.0, "Сети": 4.0, "Комплектующие": 0.8, "Готовая продукция": 9.0}
COMPANY = {"name": "ООО «Горизонт»", "inn": "7701234567", "kpp": "770101001", "city": "Москва", "address": "125009, г. Москва, ул. Складская, д. 14", "phone": "+7 (495) 000-00-00"}
TRIP_STATUS = {"planned": ("Формируется", "warn"), "transit": ("В пути", ""), "done": ("Доставлен", "ok")}
STREETS = ["Ленина", "Советская", "Мира", "Центральная", "Заводская", "Парковая", "Школьная", "Гагарина", "Кирова", "Садовая"]
CATEGORIES = ["Электроника", "Периферия", "Оргтехника", "Расходники", "Мебель", "Сети", "Комплектующие", "Готовая продукция"]
AUDIT_MODULES = ["FI", "MM", "SD", "LG", "HR", "PP", "RL"]
ORDER_STATUS = {"new": ("Создан", "warn"), "shipped": ("Отгружен", ""), "paid": ("Оплачен", "ok")}
EMP_STATUS = {"active": ("Работает", "ok"), "fired": ("Уволен", "bad")}
PROD_STATUS = {"planned": ("Запланирован", "warn"), "done": ("Выпущен", "ok")}
SENSITIVE_REPORTS = {"staff", "payroll"}

SCHEMA = """
CREATE TABLE meta(k TEXT PRIMARY KEY, v TEXT);
CREATE TABLE users(
  id INTEGER PRIMARY KEY, login TEXT UNIQUE NOT NULL, password TEXT NOT NULL, name TEXT NOT NULL, role TEXT NOT NULL);
CREATE TABLE employees(
  id INTEGER PRIMARY KEY, name TEXT NOT NULL, pos TEXT NOT NULL, dept TEXT NOT NULL, salary REAL NOT NULL,
  hired TEXT NOT NULL, email TEXT, status TEXT NOT NULL DEFAULT 'active', fired TEXT);
CREATE TABLE suppliers(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, city TEXT, inn TEXT);
CREATE TABLE materials(
  id INTEGER PRIMARY KEY, sku TEXT UNIQUE NOT NULL, name TEXT NOT NULL, category TEXT NOT NULL, unit TEXT NOT NULL,
  qty INTEGER NOT NULL, cost REAL NOT NULL, price REAL NOT NULL, supplier TEXT);
CREATE TABLE customers(id INTEGER PRIMARY KEY, name TEXT UNIQUE NOT NULL, city TEXT, inn TEXT, address TEXT DEFAULT '');
CREATE TABLE orders(
  id INTEGER PRIMARY KEY, customer TEXT NOT NULL, mat_id INTEGER NOT NULL, qty INTEGER NOT NULL,
  total REAL NOT NULL, status TEXT NOT NULL DEFAULT 'new', created TEXT NOT NULL, trip_id INTEGER, delivered TEXT);
CREATE TABLE drivers(id INTEGER PRIMARY KEY, name TEXT NOT NULL, phone TEXT, license TEXT);
CREATE TABLE vehicles(id INTEGER PRIMARY KEY, plate TEXT UNIQUE NOT NULL, model TEXT NOT NULL, capacity REAL NOT NULL);
CREATE TABLE trips(id INTEGER PRIMARY KEY, driver_id INTEGER NOT NULL, vehicle_id INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'planned',
  route TEXT, created TEXT NOT NULL, departed TEXT, finished TEXT);
CREATE TABLE prod_orders(
  id INTEGER PRIMARY KEY, product_id INTEGER NOT NULL, qty INTEGER NOT NULL,
  status TEXT NOT NULL DEFAULT 'planned', created TEXT NOT NULL);
CREATE TABLE bom(id INTEGER PRIMARY KEY, product_id INTEGER NOT NULL, component_id INTEGER NOT NULL, qty INTEGER NOT NULL);
CREATE TABLE payroll(id INTEGER PRIMARY KEY, date TEXT NOT NULL, emp_id INTEGER NOT NULL, amount REAL NOT NULL);
CREATE TABLE ledger(
  id INTEGER PRIMARY KEY, date TEXT NOT NULL, acc TEXT NOT NULL, text TEXT NOT NULL, debit REAL NOT NULL, credit REAL NOT NULL);
CREATE TABLE audit(
  id INTEGER PRIMARY KEY, ts TEXT NOT NULL, login TEXT NOT NULL, name TEXT NOT NULL, role TEXT NOT NULL,
  module TEXT NOT NULL, action TEXT NOT NULL, details TEXT NOT NULL);
"""

W_ADMIN = ("admin", "Соколова Мария Сергеевна", "admin")
W_BUH = ("buh", "Орлова Елена Викторовна", "accountant")
W_SALES = ("sales", "Иванова Анна Дмитриевна", "sales")
W_SKLAD = ("sklad", "Никитин Артём Сергеевич", "warehouse")
W_HR = ("kadry", "Белова Ирина Максимовна", "hr")


def db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH)
        g.db.row_factory = sqlite3.Row
    return g.db

@app.teardown_appcontext
def close_db(exc):
    con = g.pop("db", None)
    if con is None:
        return
    try:
        con.commit() if exc is None else con.rollback()
    finally:
        con.close()

def q(sql, a=()):
    return db().execute(sql, a).fetchall()

def one(sql, a=()):
    return db().execute(sql, a).fetchone()

def run(sql, a=()):
    return db().execute(sql, a).lastrowid

def schema_ok():
    if not os.path.exists(DB_PATH):
        return False
    con = sqlite3.connect(DB_PATH)
    try:
        row = con.execute("SELECT v FROM meta WHERE k='v'").fetchone()
        return bool(row and row[0] == SCHEMA_VERSION)
    except sqlite3.OperationalError:
        return False
    finally:
        con.close()

def init_db():
    if schema_ok():
        return
    if os.path.exists(DB_PATH):
        try:
            os.remove(DB_PATH)
        except OSError as err:
            raise RuntimeError("Закройте программу, которая держит erp.db, и запустите снова") from err
    con = sqlite3.connect(DB_PATH)
    con.executescript(SCHEMA)
    con.commit()
    con.close()
    with app.app_context():
        seed()

def hash_pw(password):
    return hashlib.sha256(("s4lite:" + password).encode()).hexdigest()

def check_pw(password, stored):
    return hmac.compare_digest(hash_pw(password), stored)

def money(v):
    return f"{float(v or 0):,.2f} ₽".replace(",", " ")

def num_csv(v):
    return f"{float(v or 0):.2f}".replace(".", ",")

def dmy(value):
    text = str(value or "")
    if len(text) < 10:
        return text
    y, m, d = text[:10].split("-")
    return f"{d}.{m}.{y}"

def dtm(value):
    text = str(value or "")
    if len(text) < 10:
        return text
    tail = text[11:16]
    return (dmy(text) + (f" {tail}" if tail else "")).strip()

def doc(prefix, i):
    return f"{prefix}-{int(i):04d}"

def now_ts():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")

def at(day, hm):
    return f"{day} {hm}:00"

def ago(days):
    return (date.today() - timedelta(days=days)).isoformat()

def initials(name):
    parts = [p for p in (name or "").replace("«", " ").replace("»", " ").split() if p[:1].isalpha()]
    if not parts:
        return "•"
    if len(parts) == 1:
        return parts[0][:2].upper()
    return (parts[0][0] + parts[1][0]).upper()

def chip(text, kind=""):
    return Markup(f'<span class="chip {kind}">{escape(text)}</span>')

def status_chip(code, mapping):
    label, kind = mapping.get(code, (code, ""))
    return chip(label, kind)

def btn(url, label, extra="", confirm="", kind="ghost"):
    ons = ""
    if confirm:
        ons = f" onsubmit='return confirm({json.dumps(confirm, ensure_ascii=False)})'"
    return Markup(
        f'<form method="post" action="{escape(url)}" class="inline"{ons}>{extra}'
        f'<button class="btn {kind}" type="submit">{escape(label)}</button></form>'
    )

def fld(name, label, type="text", **kw):
    item = {"name": name, "label": label, "type": type, "value": None, "placeholder": "",
            "options": None, "datalist": None, "required": False, "step": None, "min": None}
    item.update(kw)
    return item

def col(label, key=None, num=False):
    return {"label": label, "key": key, "num": num}

def num(name, default=0.0):
    raw = (request.form.get(name) or "").strip().replace(" ", "").replace(",", ".")
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        return default

def arg(name):
    return (request.args.get(name) or "").strip()

def like(text):
    cleaned = text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{cleaned}%"

def date_arg(name):
    value = arg(name)
    if len(value) == 10 and value[4] == "-" and value[7] == "-":
        return value
    return ""

def limit_arg(default=50):
    try:
        value = int(request.args.get("limit", default))
    except ValueError:
        value = default
    return max(5, min(value, 500))

def sort_args(sort_map, default, default_dir):
    sort = request.args.get("sort", "")
    if sort not in sort_map:
        sort = default
    direction = request.args.get("dir", "")
    if direction not in ("asc", "desc"):
        direction = default_dir
    return sort, direction

def sql_order(sort_map, sort, direction):
    return f"{sort_map[sort]} {'ASC' if direction == 'asc' else 'DESC'}"

def pick_sort(cols, default, default_dir):
    keys = {c["key"] for c in cols if c.get("key")}
    sort = request.args.get("sort", "")
    if sort not in keys:
        sort = default
    direction = request.args.get("dir", "")
    if direction not in ("asc", "desc"):
        direction = default_dir
    return sort, direction

def pack_search(placeholder, selects=None, dates=None, q_on=True, reset=None, hidden=None):
    return {
        "placeholder": placeholder, "q": arg("q"), "q_on": q_on, "selects": selects or [],
        "dates": dates or [], "reset": reset or url_for(request.endpoint), "hidden": hidden or [], "action": "",
    }

def select_filter(name, label, options, value):
    return {"name": name, "label": label, "options": options, "value": value}

def date_filter(name, label, value):
    return {"name": name, "label": label, "value": value}

def with_all(label, pairs):
    return [("", label), *list(pairs)]

def empty_text(active, blank="Данных пока нет."):
    if active:
        return "Ничего не найдено. Измените условия или сбросьте фильтр."
    return blank

def selection_text(parts, sort_label, direction, total, shown):
    cond = ", ".join(parts) if parts else "без дополнительных фильтров"
    how = "по возрастанию" if direction == "asc" else "по убыванию"
    return f"Условия выборки: {cond}. Сортировка: {sort_label}, {how}. Найдено {total}, показано {shown}."

def group_sum(rows, key, val):
    bucket = defaultdict(float)
    for row in rows:
        bucket[row[key]] += float(row[val] or 0)
    return list(bucket.items())

def make_chart(pairs, fmt=money):
    clean = [(str(k), float(v or 0)) for k, v in pairs if v]
    clean.sort(key=lambda item: item[1], reverse=True)
    clean = clean[:8]
    top = max((v for _, v in clean), default=1) or 1
    return [{"label": k, "pct": round(v / top * 100, 1), "text": fmt(v)} for k, v in clean]

PALETTE = ["#0a6ed1", "#7a5af8", "#14a38b", "#f59e0b", "#ef5b7b", "#2fb5e8", "#a3c940", "#8a9bb0"]

def short_money(v):
    return f"{v / 1e6:.2f} млн ₽".replace(".", ",") if v >= 1e6 else f"{v / 1000:.0f} тыс. ₽"

def donut(pairs, fmt=money, keep=6, center=None):
    """Данные для круговой диаграммы: доли, цвета и параметры SVG-дуг. Мелкие доли сливаются в «Прочее»."""
    clean = sorted(((str(k), float(v or 0)) for k, v in pairs if v), key=lambda x: x[1], reverse=True)
    if len(clean) > keep:
        clean = clean[:keep] + [("Прочее", sum(v for _, v in clean[keep:]))]
    total = sum(v for _, v in clean) or 1
    slices, cum = [], 0.0
    for i, (label, v) in enumerate(clean):
        pct = v / total * 100
        slices.append({"label": label, "text": fmt(v), "share": f"{pct:.0f}%" if pct >= 1 else "<1%", "color": PALETTE[i % len(PALETTE)],
                       "dash": f"{pct:.3f} {100 - pct:.3f}", "offset": f"{25 - cum:.3f}"})
        cum += pct
    return {"slices": slices, "total": (center or fmt)(total) if clean else "0"}

def week_columns(rows, width=440, height=200):
    """Столбчатая диаграмма выручки по неделям: готовая геометрия для SVG."""
    top = max((r["s"] for r in rows), default=0) or 1
    base, pad, n = height - 30, 24, max(len(rows), 1)
    step = (width - 10) / n
    cols = []
    for i, r in enumerate(rows):
        h = max(2, (r["s"] / top) * (base - pad))
        cols.append({"x": round(5 + i * step + step * .14, 1), "w": round(step * .72, 1), "y": round(base - h, 1), "h": round(h, 1),
                     "cx": round(5 + i * step + step / 2, 1), "label": dmy(r["d"])[:5], "val": f"{r['s'] / 1000:.0f}", "text": money(r["s"])})
    return {"cols": cols, "base": base, "w": width, "h": height}

def can_write(module):
    return session.get("role") in WRITE.get(module, ())

def access_mark(role, module):
    if role in WRITE.get(module, ()):
        return Markup('<span class="mark write">запись</span>')
    if role in READ.get(module, ()):
        return Markup('<span class="mark read">чтение</span>')
    return Markup('<span class="mark none">нет доступа</span>')

def actor():
    try:
        if session.get("login"):
            return session["login"], session.get("name") or session["login"], session.get("role") or ""
    except RuntimeError:
        pass
    return "system", "Система", "system"

def log(module, action, details, ts=None, who=None):
    login, name, role = who or actor()
    run(
        "INSERT INTO audit(ts, login, name, role, module, action, details) VALUES(?,?,?,?,?,?,?)",
        (ts or now_ts(), login, name, role, module, action, details),
    )

def post(acc, text, debit=0, credit=0, when=None):
    run(
        "INSERT INTO ledger(date, acc, text, debit, credit) VALUES(?,?,?,?,?)",
        (when or date.today().isoformat(), acc, text, float(debit or 0), float(credit or 0)),
    )

def back(ep, msg=None, cat="ok"):
    if msg:
        flash(msg, cat)
    ref = request.referrer or ""
    if ref.startswith(request.host_url):
        return redirect(ref)
    return redirect(url_for(ep))

def guard(view):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if not session.get("login"):
            nxt = request.full_path if request.query_string else request.path
            return redirect(url_for("login", next=nxt))
        module = ENDPOINT_MODULE.get(request.endpoint)
        role = session.get("role")
        if not module or role not in READ.get(module, ()):
            flash("Недостаточно прав для этого раздела", "err")
            return redirect(url_for("dashboard"))
        if request.method == "POST" and role not in WRITE.get(module, ()):
            flash(f"Роли «{ROLE_TITLES.get(role, role)}» нельзя изменять данные в этом разделе", "err")
            ref = request.referrer or ""
            return redirect(ref if ref.startswith(request.host_url) else url_for(module if module in ENDPOINT_MODULE else "dashboard"))
        return view(*args, **kwargs)
    return wrapper

def allowed_reports():
    items = [
        ("sales", "Продажи"), ("stock", "Склад"), ("staff", "Персонал"),
        ("payroll", "Начисления"), ("balance", "Оборотно-сальдовая"), ("ledger", "Проводки"),
    ]
    if session.get("role") not in ("admin", "accountant", "hr", "viewer"):
        items = [item for item in items if item[0] not in SENSITIVE_REPORTS]
    return items


# ---------- Операции, общие для экрана и демоданных ----------
def ship_order(oid, when=None, who=None):
    order = one(
        """SELECT o.*, m.qty AS stock, m.cost, m.name FROM orders o
           JOIN materials m ON m.id=o.mat_id WHERE o.id=?""",
        (oid,),
    )
    if not order or order["status"] != "new":
        return "Отгрузить можно только новый заказ"
    if order["stock"] < order["qty"]:
        return "Недостаточно товара на складе. Оформите поступление в модуле MM."
    cost = order["qty"] * order["cost"]
    run("UPDATE materials SET qty=qty-? WHERE id=?", (order["qty"], order["mat_id"]))
    run("UPDATE orders SET status='shipped' WHERE id=?", (oid,))
    day = when or date.today().isoformat()
    post("62", f"Отгрузка {doc('SO', oid)}", order["total"], 0, day)
    post("90.1", f"Выручка {doc('SO', oid)}", 0, order["total"], day)
    post("90.2", f"Себестоимость {doc('SO', oid)}", cost, 0, day)
    post("10", f"Списание {doc('SO', oid)}", 0, cost, day)
    log("SD", "Отгрузка", f"{doc('SO', oid)} · {order['name']} × {order['qty']}", at(day, "13:10") if when else now_ts(), who)
    return None

def pay_order(oid, when=None, who=None):
    order = one("SELECT * FROM orders WHERE id=?", (oid,))
    if not order or order["status"] != "shipped":
        return "Оплатить можно только отгруженный заказ"
    day = when or date.today().isoformat()
    run("UPDATE orders SET status='paid' WHERE id=?", (oid,))
    post("51", f"Оплата {doc('SO', oid)}", order["total"], 0, day)
    post("62", f"Закрытие долга {doc('SO', oid)}", 0, order["total"], day)
    log("FI", "Оплата покупателя", doc("SO", oid), at(day, "16:20") if when else now_ts(), who)
    return None

def receive(mat_id, qty, when=None, who=None):
    mat = one("SELECT * FROM materials WHERE id=?", (mat_id,))
    if not mat or qty < 1:
        return "Укажите количество от 1"
    amount = qty * mat["cost"]
    day = when or date.today().isoformat()
    run("UPDATE materials SET qty=qty+? WHERE id=?", (qty, mat_id))
    post("10", f"Поступление: {mat['name']} × {qty}", amount, 0, day)
    post("60", f"Долг поставщику: {mat['name']}", 0, amount, day)
    log("MM", "Поступление", f"{mat['sku']} · {mat['name']} × {qty}", at(day, "09:40") if when else now_ts(), who)
    return None

def run_payroll(when=None, who=None):
    emps = q("SELECT * FROM employees WHERE status='active' ORDER BY id")
    if not emps:
        return "В штате нет сотрудников для начисления", 0
    day = when or date.today().isoformat()
    total = 0
    for emp in emps:
        run("INSERT INTO payroll(date, emp_id, amount) VALUES(?,?,?)", (day, emp["id"], emp["salary"]))
        total += emp["salary"]
    post("20", f"Начисление зарплаты {dmy(day)}", total, 0, day)
    post("70", f"Расчёты с персоналом {dmy(day)}", 0, total, day)
    log("HR", "Начисление зарплаты", f"{len(emps)} сотр. · {money(total)}", at(day, "16:00") if when else now_ts(), who)
    return None, total

def create_prod(product_id, qty, when=None, who=None):
    if qty < 1:
        return "Количество должно быть больше нуля", None
    product = one("SELECT id, name FROM materials WHERE id=?", (product_id,))
    if not product or not one("SELECT 1 FROM bom WHERE product_id=?", (product_id,)):
        return "Для изделия нет спецификации", None
    day = when or date.today().isoformat()
    pid = run(
        "INSERT INTO prod_orders(product_id, qty, status, created) VALUES(?,?, 'planned', ?)",
        (product_id, qty, day),
    )
    log("PP", "Производственный заказ", f"{doc('PP', pid)} · {product['name']} × {qty}", at(day, "14:10") if when else now_ts(), who)
    return None, pid

def release_production(pid, when=None, who=None):
    order = one(
        """SELECT p.*, m.name FROM prod_orders p JOIN materials m ON m.id=p.product_id WHERE p.id=?""",
        (pid,),
    )
    if not order or order["status"] != "planned":
        return "Заказ не найден или уже выпущен"
    comps = q(
        """SELECT b.qty, m.id, m.name, m.cost, m.qty AS stock FROM bom b
           JOIN materials m ON m.id=b.component_id WHERE b.product_id=?""",
        (order["product_id"],),
    )
    for comp in comps:
        need = comp["qty"] * order["qty"]
        if comp["stock"] < need:
            return f"Не хватает «{comp['name']}»: нужно {need}, на складе {comp['stock']}"
    total = 0
    for comp in comps:
        need = comp["qty"] * order["qty"]
        total += need * comp["cost"]
        run("UPDATE materials SET qty=qty-? WHERE id=?", (need, comp["id"]))
    run("UPDATE materials SET qty=qty+? WHERE id=?", (order["qty"], order["product_id"]))
    run("UPDATE prod_orders SET status='done' WHERE id=?", (pid,))
    day = when or date.today().isoformat()
    post("20", f"Списание комплектующих {doc('PP', pid)}", total, 0, day)
    post("10", f"Списание комплектующих {doc('PP', pid)}", 0, total, day)
    post("10", f"Выпуск готовой продукции {doc('PP', pid)}", total, 0, day)
    post("20", f"Выпуск готовой продукции {doc('PP', pid)}", 0, total, day)
    log("PP", "Выпуск", f"{doc('PP', pid)} · {order['name']} × {order['qty']}", at(day, "15:00") if when else now_ts(), who)
    return None


# ---------- Генераторы демо-данных ----------
SURNAMES = [("Кузьмин", "Кузьмина"), ("Лазарев", "Лазарева"), ("Соловьёв", "Соловьёва"), ("Тихонов", "Тихонова"), ("Беляев", "Беляева"),
            ("Комаров", "Комарова"), ("Орлов", "Орлова"), ("Киселёв", "Киселёва"), ("Макаров", "Макарова"), ("Андреев", "Андреева"),
            ("Ковалёв", "Ковалёва"), ("Ильин", "Ильина"), ("Гусев", "Гусева"), ("Титов", "Титова"), ("Кудрявцев", "Кудрявцева"),
            ("Баранов", "Баранова"), ("Куликов", "Куликова"), ("Алексеев", "Алексеева"), ("Степанов", "Степанова"), ("Яковлев", "Яковлева"),
            ("Сорокин", "Сорокина"), ("Сергеев", "Сергеева"), ("Романов", "Романова"), ("Захаров", "Захарова"), ("Борисов", "Борисова")]
MALE = ["Александр", "Дмитрий", "Иван", "Михаил", "Николай", "Евгений", "Владимир", "Антон", "Артём", "Роман", "Виктор", "Денис"]
FEMALE = ["Анастасия", "Мария", "Наталья", "Екатерина", "Ирина", "Ольга", "Виктория", "Алина", "Елена", "Полина", "Светлана", "Ксения"]
PATRON = [("Александрович", "Александровна"), ("Сергеевич", "Сергеевна"), ("Игоревич", "Игоревна"), ("Андреевич", "Андреевна"),
          ("Владимирович", "Владимировна"), ("Олегович", "Олеговна"), ("Павлович", "Павловна"), ("Николаевич", "Николаевна")]
POSITIONS = {
    "Продажи": [("Менеджер по продажам", 65000, 90000), ("Старший менеджер по продажам", 90000, 110000)],
    "Финансы": [("Бухгалтер", 65000, 85000), ("Экономист", 75000, 95000)],
    "Склад": [("Кладовщик", 48000, 58000), ("Комплектовщик", 42000, 50000), ("Логист", 60000, 78000)],
    "Кадры": [("Специалист по кадрам", 58000, 72000)],
    "Производство": [("Сборщик", 55000, 66000), ("Наладчик", 65000, 80000), ("Контролёр ОТК", 58000, 70000)],
    "ИТ": [("Разработчик", 100000, 140000), ("Тестировщик", 75000, 95000), ("Системный администратор", 85000, 105000)],
    "Руководство": [("Помощник руководителя", 70000, 85000)],
}
TR = dict(zip("абвгдеёжзийклмнопрстуфхцчшщъыьэюя", "a b v g d e e zh z i y k l m n o p r s t u f h ts ch sh sch _ y _ e yu ya".split()))

def translit(text):
    return "".join(TR.get(ch, ch) for ch in text.lower()).replace("_", "")

def extra_employees(taken):
    """Ещё 26 работающих и 3 уволенных сотрудника: ФИО, отделы, оклады и даты приёма собираются случайно, но повторяемо."""
    rng = random.Random(7)
    depts = ["Продажи"] * 6 + ["Склад"] * 5 + ["Производство"] * 6 + ["ИТ"] * 5 + ["Финансы"] * 3 + ["Кадры", "Руководство", "Склад", "Продажи"]
    rows, used_names, used_mail = [], set(taken), set()
    for i, dept in enumerate(depts + ["Продажи", "Склад", "Производство"]):
        pos, lo, hi = rng.choice(POSITIONS[dept])
        woman = rng.random() < 0.45 or pos in ("Специалист по кадрам", "Бухгалтер")
        for _ in range(50):
            male_s, fem_s = rng.choice(SURNAMES)
            pm, pf = rng.choice(PATRON)
            name = f"{fem_s if woman else male_s} {rng.choice(FEMALE if woman else MALE)} {pf if woman else pm}"
            if name not in used_names:
                break
        used_names.add(name)
        mail = translit(name.split()[0])
        while mail in used_mail:
            mail += "1"
        used_mail.add(mail)
        hired = (date(2021, 1, 11) + timedelta(days=rng.randint(0, 1500))).isoformat()
        salary = round(rng.randint(lo, hi) / 500) * 500
        rows.append((name, pos, dept, salary, hired, f"{mail}@s4lite.local", "fired" if i >= len(depts) else "active"))
    return rows

EXTRA_SUPPLIERS = [("ООО «ПринтСервис»", "Москва", "7705000555"), ("АО «МебельГрупп»", "Тверь", "6901000666"),
                   ("ООО «ГаджетОпт»", "Ростов-на-Дону", "6165000777"), ("ООО «Кабель-М»", "Пермь", "5902000888"),
                   ("ИП Лебедев", "Воронеж", "366000000009")]
EXTRA_CUSTOMERS = [("ООО «Аврора»", "Москва"), ("ООО «Дельта-Софт»", "Санкт-Петербург"), ("АО «Уралмаш-Сервис»", "Екатеринбург"),
                   ("ООО «Зенит»", "Казань"), ("ИП Фролова Н.П.", "Самара"), ("ООО «Меридиан»", "Новосибирск"), ("МБОУ «Лицей № 12»", "Тверь"),
                   ("ООО «КлинИнвест»", "Краснодар"), ("АО «Прогресс»", "Воронеж"), ("ООО «Старт-Медиа»", "Москва"),
                   ("ГБУ «Городская поликлиника № 4»", "Пермь"), ("ООО «Нова-Строй»", "Ростов-на-Дону"), ("ЧУ «Академия Знаний»", "Санкт-Петербург"),
                   ("ООО «Логистик-Про»", "Новосибирск"), ("ИП Гаврилов С.С.", "Казань")]

def extra_materials(S):
    """32 дополнительных позиции. S — список названий поставщиков."""
    return [
        ("NB-ECO", "Ноутбук Eco 14", "Электроника", "шт", 20, 38000, 52900, S[0]), ("TAB-10", "Планшет 10 дюймов", "Электроника", "шт", 18, 16500, 23900, S[7]),
        ("PHN-X", "Смартфон Business", "Электроника", "шт", 22, 19800, 27900, S[7]), ("PRJ", "Проектор", "Электроника", "шт", 5, 32000, 46000, S[0]),
        ("UPS", "ИБП 1000 ВА", "Электроника", "шт", 12, 6900, 10200, S[0]), ("WEBCAM", "Веб-камера FullHD", "Периферия", "шт", 35, 1800, 3100, S[7]),
        ("SPK", "Колонки 2.0", "Периферия", "шт", 28, 1100, 2000, S[7]), ("MIC", "Микрофон USB", "Периферия", "шт", 9, 2400, 4200, S[7]),
        ("PAD", "Коврик для мыши", "Периферия", "шт", 90, 150, 420, S[1]), ("HUB", "USB-хаб 7 портов", "Периферия", "шт", 3, 700, 1400, S[7]),
        ("FLASH", "Флешка 64 ГБ", "Периферия", "шт", 110, 380, 790, S[7]), ("SCAN", "Сканер документов", "Оргтехника", "шт", 7, 15500, 22400, S[5]),
        ("PRN-C", "Принтер цветной", "Оргтехника", "шт", 8, 12500, 18900, S[5]), ("SHRED", "Шредер", "Оргтехника", "шт", 4, 6200, 9800, S[5]),
        ("LAM", "Ламинатор", "Оргтехника", "шт", 6, 3900, 6200, S[5]), ("INK", "Чернила, комплект", "Расходники", "шт", 60, 900, 1650, S[5]),
        ("PEN", "Ручки, набор 50 шт", "Расходники", "уп", 150, 210, 390, S[1]), ("FOLD", "Папки архивные", "Расходники", "уп", 70, 480, 820, S[1]),
        ("TAPE", "Скотч канцелярский", "Расходники", "уп", 2, 60, 140, S[1]), ("STICK", "Стикеры, набор", "Расходники", "уп", 140, 90, 210, S[1]),
        ("DESK-S", "Стол с регулировкой высоты", "Мебель", "шт", 7, 19800, 28900, S[6]), ("CABN", "Тумба офисная", "Мебель", "шт", 11, 5600, 8400, S[6]),
        ("SHELF", "Стеллаж", "Мебель", "шт", 9, 7200, 10900, S[6]), ("SOFA", "Диван для приёмной", "Мебель", "шт", 3, 24500, 36900, S[6]),
        ("LAMP", "Настольная лампа", "Мебель", "шт", 33, 900, 1700, S[6]), ("RT", "Маршрутизатор Wi-Fi 6", "Сети", "шт", 16, 5200, 8100, S[3]),
        ("AP", "Точка доступа", "Сети", "шт", 12, 6800, 10400, S[8]), ("CAB-50", "Кабель витая пара 50 м", "Сети", "шт", 25, 1100, 1900, S[8]),
        ("RACK", "Шкаф серверный 42U", "Сети", "шт", 2, 48000, 67000, S[8]), ("SW-48", "Коммутатор 48 портов", "Сети", "шт", 4, 52000, 74000, S[3]),
        ("CPU", "Процессор 8 ядер", "Комплектующие", "шт", 15, 12500, 17900, S[9]), ("GPU", "Видеокарта 8 ГБ", "Комплектующие", "шт", 6, 31000, 43900, S[9]),
        ("HDD", "HDD 4 ТБ", "Комплектующие", "шт", 20, 5100, 7600, S[4]), ("FAN", "Кулер процессора", "Комплектующие", "шт", 38, 950, 1700, S[4]),
    ]


def seed():
    """История предприятия. Кнопки интерфейса вызывают те же ship/receive/payroll."""
    users = [
        ("admin", "admin", "Соколова Мария Сергеевна", "admin"),
        ("buh", "buh", "Орлова Елена Викторовна", "accountant"),
        ("sales", "sales", "Иванова Анна Дмитриевна", "sales"),
        ("sklad", "sklad", "Никитин Артём Сергеевич", "warehouse"),
        ("kadry", "kadry", "Белова Ирина Максимовна", "hr"),
        ("guest", "guest", "Наблюдатель", "viewer"),
        ("kuznetsov", "kuznetsov", "Кузнецов Андрей Павлович", "accountant"),
        ("smirnov", "smirnov", "Смирнов Игорь Николаевич", "sales"),
        ("petrov", "petrov", "Петров Дмитрий Алексеевич", "warehouse"),
    ]
    for login, password, name, role in users:
        run("INSERT INTO users(login, password, name, role) VALUES(?,?,?,?)", (login, hash_pw(password), name, role))

    employees = [
        ("Соколова Мария Сергеевна", "Генеральный директор", "Руководство", 180000, "2022-02-01", "sokolova@s4lite.local", "active"),
        ("Кузнецов Андрей Павлович", "Финансовый директор", "Финансы", 150000, "2022-04-15", "kuznetsov@s4lite.local", "active"),
        ("Орлова Елена Викторовна", "Главный бухгалтер", "Финансы", 120000, "2022-06-01", "orlova@s4lite.local", "active"),
        ("Волков Павел Игоревич", "Бухгалтер", "Финансы", 75000, "2023-09-01", "volkov@s4lite.local", "active"),
        ("Лебедева Татьяна Олеговна", "Экономист", "Финансы", 88000, "2024-01-15", "lebedeva@s4lite.local", "active"),
        ("Иванова Анна Дмитриевна", "Менеджер по продажам", "Продажи", 85000, "2023-02-20", "ivanova@s4lite.local", "active"),
        ("Смирнов Игорь Николаевич", "Менеджер по продажам", "Продажи", 80000, "2023-05-11", "smirnov@s4lite.local", "active"),
        ("Морозова Ольга Петровна", "Менеджер по продажам", "Продажи", 78000, "2024-03-01", "morozova@s4lite.local", "active"),
        ("Зайцев Кирилл Андреевич", "Менеджер по закупкам", "Склад", 72000, "2023-07-19", "zaytsev@s4lite.local", "active"),
        ("Никитин Артём Сергеевич", "Начальник склада", "Склад", 70000, "2022-11-03", "nikitin@s4lite.local", "active"),
        ("Петров Дмитрий Алексеевич", "Кладовщик", "Склад", 55000, "2024-02-12", "petrov@s4lite.local", "active"),
        ("Егорова Светлана Игоревна", "Кладовщик", "Склад", 52000, "2024-08-01", "egorova@s4lite.local", "active"),
        ("Белова Ирина Максимовна", "Специалист по кадрам", "Кадры", 65000, "2023-01-09", "belova@s4lite.local", "active"),
        ("Козлов Сергей Владимирович", "Начальник производства", "Производство", 95000, "2022-09-14", "kozlov@s4lite.local", "active"),
        ("Федоров Максим Олегович", "Сборщик", "Производство", 60000, "2024-04-22", "fedorov@s4lite.local", "active"),
        ("Павлова Юлия Андреевна", "Сборщик", "Производство", 58000, "2024-10-01", "pavlova@s4lite.local", "active"),
        ("Алексеев Роман Игоревич", "Инженер", "ИТ", 110000, "2023-03-17", "alekseev@s4lite.local", "active"),
        ("Новикова Дарья Сергеевна", "Системный администратор", "ИТ", 90000, "2025-01-13", "novikova@s4lite.local", "active"),
        ("Григорьев Олег Петрович", "Менеджер по продажам", "Продажи", 70000, "2022-05-12", "grigoriev@s4lite.local", "fired"),
    ]
    employees += extra_employees([e[0] for e in employees])
    for name, pos, dept, salary, hired, email, status in employees:
        fired = ago(100) if status == "fired" else None
        run(
            "INSERT INTO employees(name, pos, dept, salary, hired, email, status, fired) VALUES(?,?,?,?,?,?,?,?)",
            (name, pos, dept, salary, hired, email, status, fired),
        )

    suppliers = [
        ("ООО «ТехСнаб»", "Казань", "1655000111"),
        ("ООО «ОфисМаркет»", "Москва", "7702000222"),
        ("АО «КомплектТорг»", "Санкт-Петербург", "7803000333"),
        ("ООО «СетьЛайн»", "Новосибирск", "5404000444"),
        ("ИП Баранов", "Екатеринбург", "667000000001"),
    ]
    suppliers += EXTRA_SUPPLIERS
    for row in suppliers:
        run("INSERT INTO suppliers(name, city, inn) VALUES(?,?,?)", row)

    S = [name for name, _, _ in suppliers]
    s1, s2, s3, s4, s5 = S[:5]
    materials = [
        ("NB-PRO", "Ноутбук Pro 15", "Электроника", "шт", 14, 51000, 68000, s1),
        ("NB-AIR", "Ноутбук Air 13", "Электроника", "шт", 8, 70000, 92000, s1),
        ("MON-27", "Монитор 27 дюймов", "Электроника", "шт", 26, 14500, 21000, s1),
        ("MON-24", "Монитор 24 дюйма", "Электроника", "шт", 40, 8200, 12500, s1),
        ("KEY", "Клавиатура", "Периферия", "шт", 80, 1400, 2500, s2),
        ("MOUSE", "Мышь беспроводная", "Периферия", "шт", 120, 650, 1200, s2),
        ("HEAD", "Гарнитура", "Периферия", "шт", 4, 1900, 3400, s2),
        ("DOCK", "Док-станция", "Периферия", "шт", 3, 5600, 8900, s2),
        ("MFP", "МФУ лазерное", "Оргтехника", "шт", 6, 24000, 34000, s2),
        ("TONER", "Картридж", "Расходники", "шт", 50, 1600, 2800, s2),
        ("PAPER", "Бумага А4", "Расходники", "пач", 200, 260, 420, s2),
        ("CHAIR", "Кресло офисное", "Мебель", "шт", 15, 9800, 14500, s3),
        ("DESK", "Стол письменный", "Мебель", "шт", 10, 12500, 18900, s3),
        ("SRV", "Сервер Rack 1U", "Электроника", "шт", 2, 185000, 240000, s1),
        ("SW", "Коммутатор 24 порта", "Сети", "шт", 7, 21000, 32000, s4),
        ("CABLE", "Кабель патч 3 м", "Сети", "шт", 150, 70, 180, s4),
        ("SSD", "SSD 1 ТБ", "Комплектующие", "шт", 40, 4900, 7500, s5),
        ("RAM", "Память 16 ГБ", "Комплектующие", "шт", 45, 2700, 4200, s5),
        ("MB", "Материнская плата", "Комплектующие", "шт", 12, 7800, 11500, s5),
        ("PSU", "Блок питания 650 Вт", "Комплектующие", "шт", 16, 4300, 6800, s5),
        ("CASE", "Корпус Mid-Tower", "Комплектующие", "шт", 14, 3200, 5400, s5),
        ("PC-OFF", "ПК «Офис»", "Готовая продукция", "шт", 4, 22900, 48900, s5),
        ("KIT", "Комплект «Рабочее место»", "Готовая продукция", "шт", 5, 10250, 24900, s2),
    ]
    materials += extra_materials(S)
    for row in materials:
        run("INSERT INTO materials(sku, name, category, unit, qty, cost, price, supplier) VALUES(?,?,?,?,?,?,?,?)", row)

    customers = [
        ("ООО «Ромашка»", "Москва", "7701111111"),
        ("ООО «Вектор»", "Казань", "1655010101"),
        ("АО «Северная гавань»", "Санкт-Петербург", "7802222222"),
        ("ИП Соколов А.В.", "Новосибирск", "540333333333"),
        ("ООО «ТехноЛайн»", "Екатеринбург", "6655444333"),
        ("ООО «Альфа-Офис»", "Москва", "7704444444"),
        ("ЗАО «Поле»", "Краснодар", "2305555555"),
        ("ООО «Бит и Байт»", "Казань", "1655666777"),
        ("ООО «Контур Плюс»", "Самара", "6315888999"),
        ("ГУП «Горсвет»", "Москва", "7707777777"),
    ]
    rng0 = random.Random(11)
    customers += [(n, c, str(rng0.randint(10**9, 10**10 - 1))) for n, c in EXTRA_CUSTOMERS]
    for row in customers:
        run("INSERT INTO customers(name, city, inn) VALUES(?,?,?)", row)
    for c in q("SELECT id FROM customers"):
        run("UPDATE customers SET address=? WHERE id=?", (f"ул. {rng0.choice(STREETS)}, д. {rng0.randint(1, 120)}", c["id"]))

    def mid(sku):
        return one("SELECT id FROM materials WHERE sku=?", (sku,))["id"]

    for product, parts in (("PC-OFF", ("MB", "RAM", "SSD", "PSU", "CASE")), ("KIT", ("MON-24", "KEY", "MOUSE"))):
        for part in parts:
            run("INSERT INTO bom(product_id, component_id, qty) VALUES(?,?,1)", (mid(product), mid(part)))
        cost = one(
            """SELECT SUM(c.cost * b.qty) s FROM bom b JOIN materials c ON c.id=b.component_id
               WHERE b.product_id=?""",
            (mid(product),),
        )["s"]
        run("UPDATE materials SET cost=? WHERE id=?", (cost, mid(product)))

    def add_order(customer, sku, qty, status, day):
        mat = one("SELECT * FROM materials WHERE sku=?", (sku,))
        oid = run(
            "INSERT INTO orders(customer, mat_id, qty, total, status, created) VALUES(?,?,?,?, 'new', ?)",
            (customer, mat["id"], qty, qty * mat["price"], day),
        )
        log("SD", "Заказ", f"{doc('SO', oid)} · {customer} · {mat['name']} × {qty}", at(day, "10:05"), W_SALES)
        if status in ("shipped", "paid"):
            err = ship_order(oid, day, W_SKLAD)
            if err:
                raise RuntimeError(f"{sku}: {err}")
        if status == "paid":
            err = pay_order(oid, day, W_BUH)
            if err:
                raise RuntimeError(err)

    def pay_people(day, amount):
        post("70", f"Выплата зарплаты {dmy(day)}", amount, 0, day)
        post("51", f"Выплата зарплаты {dmy(day)}", 0, amount, day)
        log("FI", "Выплата зарплаты", f"{dmy(day)} · {money(amount)}", at(day, "17:10"), W_BUH)

    def make_prod(sku, qty, day, do_release):
        err, pid = create_prod(mid(sku), qty, day, W_SKLAD)
        if err:
            raise RuntimeError(err)
        if do_release:
            err = release_production(pid, day, W_SKLAD)
            if err:
                raise RuntimeError(err)

    day = ago(80)
    stock = one("SELECT SUM(qty * cost) s FROM materials")["s"]
    cash = 16000000
    post("51", "Уставный капитал: расчётный счёт", cash, 0, day)
    post("10", "Уставный капитал: запасы по себестоимости", stock, 0, day)
    post("80", "Уставный капитал", 0, cash + stock, day)
    log("FI", "Начальные остатки", "Деньги и запасы", at(day, "09:00"), W_ADMIN)

    err, total = run_payroll(ago(65), W_HR)
    if err:
        raise RuntimeError(err)
    pay_people(ago(65), total)

    rng = random.Random(2026)
    cust = [c[0] for c in customers]
    parts = {"PC-OFF": ("MB", "RAM", "SSD", "PSU", "CASE"), "KIT": ("MON-24", "KEY", "MOUSE")}
    finished = set(parts)
    sellable = [m[0] for m in materials if m[0] not in finished]

    def ensure(sku, need, day):
        m = one("SELECT id, qty FROM materials WHERE sku=?", (sku,))
        if m["qty"] < need:
            err = receive(m["id"], need - m["qty"] + rng.randint(4, 20), day, W_SKLAD)
            if err:
                raise RuntimeError(err)

    def pick_qty(sku):
        price = one("SELECT price FROM materials WHERE sku=?", (sku,))["price"]
        if price > 100000:
            return 1
        if price > 20000:
            return rng.randint(1, 3)
        if price > 5000:
            return rng.randint(1, 6)
        return rng.randint(3, 30)

    def status_for(d):
        if d > 20:
            return "paid"
        if d > 8:
            return rng.choice(["paid"] * 5 + ["shipped"])
        if d > 1:
            return rng.choice(["paid", "shipped", "shipped", "new"])
        return rng.choice(["new", "new", "shipped"])

    def sale(customer, sku, qty, d):
        status = status_for(d)
        if status != "new":
            ensure(sku, qty, ago(d))
        add_order(customer, sku, qty, status, ago(d))

    production_days = {30: ("PC-OFF", 4, True), 18: ("KIT", 5, True), 9: ("PC-OFF", 3, True),
                       3: ("PC-OFF", 2, True), 2: ("KIT", 3, True), 1: ("PC-OFF", 1, False)}
    for d in range(60, -1, -1):
        day = ago(d)
        if d in (35, 5):
            err, total = run_payroll(day, W_HR)
            if err:
                raise RuntimeError(err)
            pay_people(day, total if d == 35 else total - 520000)
        if d % 9 == 4:
            owed = one("SELECT COALESCE(SUM(credit) - SUM(debit), 0) s FROM ledger WHERE acc='60'")["s"]
            pay = round(owed * 0.55, -2)
            if pay > 0:
                sup = rng.choice(S)
                post("60", f"Оплата поставщику {sup}", pay, 0, day)
                post("51", f"Оплата поставщику {sup}", 0, pay, day)
                log("FI", "Оплата поставщику", f"{sup} · {money(pay)}", at(day, "12:30"), W_BUH)
        if d in production_days:
            sku, qty, release = production_days[d]
            for part in parts[sku]:
                ensure(part, qty + 3, day)
            make_prod(sku, qty, day, release)
        if d in (14, 9):
            sale(rng.choice(cust), "KIT" if d == 14 else "PC-OFF", 1 + (d == 14), d)
        if date.fromisoformat(day).weekday() >= 5:
            continue
        for _ in range(rng.choice([1, 1, 2, 2, 3, 4])):
            sku = rng.choice(sellable)
            sale(rng.choice(cust), sku, pick_qty(sku), d)
        if rng.random() < 0.06:
            sku = rng.choice(sellable)
            err = receive(one("SELECT id FROM materials WHERE sku=?", (sku,))["id"], rng.randint(10, 40), day, W_SKLAD)
            if err:
                raise RuntimeError(err)

    seed_logistics(random.Random(99), date.today(), W_SKLAD)
    gap = one("SELECT ROUND(SUM(debit) - SUM(credit), 2) g FROM ledger")["g"]
    if abs(gap) > 0.001:
        raise RuntimeError(f"Проводки не сходятся на {gap}")
    if one("SELECT SUM(debit) - SUM(credit) s FROM ledger WHERE acc='51'")["s"] < 0:
        raise RuntimeError("Деньги на счёте ушли в минус: увеличьте начальный капитал")
    if one("SELECT COUNT(*) c FROM materials WHERE qty < 0")["c"]:
        raise RuntimeError("После демоданных появился отрицательный остаток")
    run("INSERT INTO meta(k, v) VALUES('v', ?)", (SCHEMA_VERSION,))
    log("RL", "Наполнение", "Загружены демонстрационные сотрудники, товары, заказы и проводки", who=("system", "Система", "system"))


# ---------- Отчёты ----------
def slice_rows(raw, sort, direction, limit):
    raw = sorted(raw, key=lambda row: (row[sort] is None, row[sort]), reverse=direction == "desc")
    return raw, raw[:limit]

def report_sales():
    qtext, status = arg("q"), arg("status")
    d1, d2 = date_arg("date_from"), date_arg("date_to")
    cols = [col("№", "id"), col("Дата", "created"), col("Клиент", "customer"), col("Позиция", "mname"),
            col("Сумма", "total", True), col("Статус", "status")]
    sort, direction = pick_sort(cols, "created", "desc")
    parts, params = [], []
    if qtext:
        parts.append("(o.customer LIKE ? ESCAPE '\\' OR m.name LIKE ? ESCAPE '\\')")
        params += [like(qtext), like(qtext)]
    if status in ORDER_STATUS:
        parts.append("o.status=?")
        params.append(status)
    if d1:
        parts.append("o.created>=?")
        params.append(d1)
    if d2:
        parts.append("o.created<=?")
        params.append(d2)
    sql = "SELECT o.*, m.name AS mname FROM orders o JOIN materials m ON m.id=o.mat_id"
    if parts:
        sql += " WHERE " + " AND ".join(parts)
    raw = [dict(r) for r in q(sql, params)]
    limit = limit_arg()
    raw, shown = slice_rows(raw, sort, direction, limit)
    total_sum = sum(r["total"] for r in shown)
    paid = sum(r["total"] for r in shown if r["status"] == "paid")
    cond = []
    if qtext:
        cond.append(f"поиск «{qtext}»")
    if status in ORDER_STATUS:
        cond.append("статус: " + ORDER_STATUS[status][0])
    if d1:
        cond.append("с " + dmy(d1))
    if d2:
        cond.append("по " + dmy(d2))
    cond.append(f"размер выборки {limit}")
    label = next(c["label"] for c in cols if c["key"] == sort)
    return {
        "hint": "Заказы за период: сумма, средний чек и разрез по покупателям. Уменьшите размер выборки, чтобы увидеть верх списка после сортировки.",
        "search": pack_search(
            "Клиент или товар",
            [select_filter("status", "Статус", with_all("Все статусы", [(k, v[0]) for k, v in ORDER_STATUS.items()]), status if status in ORDER_STATUS else ""),
             select_filter("limit", "Размер выборки", [(str(n), str(n)) for n in (10, 25, 50, 100, 200)], str(limit))],
            [date_filter("date_from", "Дата с", d1), date_filter("date_to", "Дата по", d2)],
        ),
        "summary": [("В таблице", len(shown)), ("Сумма", money(total_sum)),
                    ("Средний чек", money(total_sum / len(shown) if shown else 0)), ("Оплачено", money(paid))],
        "chart_title": "Сумма выборки по клиентам",
        "chart": make_chart(group_sum(shown, "customer", "total")),
        "cols": cols,
        "rows": [[doc("SO", r["id"]), dmy(r["created"]), r["customer"], f"{r['mname']} × {r['qty']}", money(r["total"]), status_chip(r["status"], ORDER_STATUS)] for r in shown],
        "totals": ["", "", "", "Итого", money(total_sum), ""],
        "caption": selection_text(cond, label, direction, len(raw), len(shown)),
        "sort": sort, "dir": direction,
        "csv_header": ["Номер", "Дата", "Клиент", "Товар", "Количество", "Сумма", "Статус"],
        "csv": [[doc("SO", r["id"]), dmy(r["created"]), r["customer"], r["mname"], r["qty"], num_csv(r["total"]), ORDER_STATUS[r["status"]][0]] for r in shown],
        "empty": "Заказов по этим условиям нет.",
    }

def report_stock():
    qtext, category = arg("q"), arg("category")
    cols = [col("Код", "sku"), col("Название", "name"), col("Категория", "category"), col("Остаток", "qty", True),
            col("Себестоимость", "cost", True), col("Цена", "price", True), col("Стоимость", "value", True)]
    sort, direction = pick_sort(cols, "value", "desc")
    parts, params = [], []
    if qtext:
        parts.append("(name LIKE ? ESCAPE '\\' OR sku LIKE ? ESCAPE '\\' OR supplier LIKE ? ESCAPE '\\')")
        params += [like(qtext)] * 3
    if category:
        parts.append("category=?")
        params.append(category)
    sql = "SELECT *, qty * cost AS value FROM materials"
    if parts:
        sql += " WHERE " + " AND ".join(parts)
    raw = [dict(r) for r in q(sql, params)]
    limit = limit_arg()
    raw, shown = slice_rows(raw, sort, direction, limit)
    cond = []
    if qtext:
        cond.append(f"поиск «{qtext}»")
    if category:
        cond.append("категория: " + category)
    cond.append(f"размер выборки {limit}")
    label = next(c["label"] for c in cols if c["key"] == sort)
    cats = [r["category"] for r in q("SELECT DISTINCT category FROM materials ORDER BY category")]
    return {
        "hint": "Оценка склада по себестоимости. Позиции с остатком 5 и меньше подсвечены как дефицит.",
        "search": pack_search(
            "Код, название или поставщик",
            [select_filter("category", "Категория", with_all("Все категории", [(c, c) for c in cats]), category),
             select_filter("limit", "Размер выборки", [(str(n), str(n)) for n in (10, 25, 50, 100, 200)], str(limit))],
        ),
        "summary": [("Позиций", len(shown)), ("Единиц", int(sum(r["qty"] for r in shown))),
                    ("Стоимость", money(sum(r["value"] for r in shown))),
                    ("Дефицит", sum(1 for r in shown if r["qty"] <= LOW_STOCK))],
        "chart_title": "Стоимость выборки по категориям",
        "chart": make_chart(group_sum(shown, "category", "value")),
        "cols": cols,
        "rows": [[r["sku"], r["name"], r["category"], Markup(f"{r['qty']} {escape(r['unit'])} ") + (chip("мало", "bad") if r["qty"] <= LOW_STOCK else ""),
                  money(r["cost"]), money(r["price"]), money(r["value"])] for r in shown],
        "totals": ["", "", "", "", "", "Итого", money(sum(r["value"] for r in shown))],
        "caption": selection_text(cond, label, direction, len(raw), len(shown)),
        "sort": sort, "dir": direction,
        "csv_header": ["Код", "Название", "Категория", "Остаток", "Себестоимость", "Цена", "Стоимость"],
        "csv": [[r["sku"], r["name"], r["category"], r["qty"], num_csv(r["cost"]), num_csv(r["price"]), num_csv(r["value"])] for r in shown],
        "empty": "Материалов по этим условиям нет.",
    }

def report_staff():
    qtext, dept, status = arg("q"), arg("dept"), arg("status")
    cols = [col("Таб. №", "id"), col("ФИО", "name"), col("Должность", "pos"), col("Отдел", "dept"),
            col("Оклад", "salary", True), col("Принят", "hired"), col("Статус", "status")]
    sort, direction = pick_sort(cols, "salary", "desc")
    parts, params = [], []
    if qtext:
        parts.append("(name LIKE ? ESCAPE '\\' OR pos LIKE ? ESCAPE '\\' OR email LIKE ? ESCAPE '\\')")
        params += [like(qtext)] * 3
    if dept:
        parts.append("dept=?")
        params.append(dept)
    if status in EMP_STATUS:
        parts.append("status=?")
        params.append(status)
    sql = "SELECT * FROM employees"
    if parts:
        sql += " WHERE " + " AND ".join(parts)
    raw = [dict(r) for r in q(sql, params)]
    limit = limit_arg()
    raw, shown = slice_rows(raw, sort, direction, limit)
    salaries = [r["salary"] for r in shown]
    cond = []
    if qtext:
        cond.append(f"поиск «{qtext}»")
    if dept:
        cond.append("отдел: " + dept)
    if status in EMP_STATUS:
        cond.append("статус: " + EMP_STATUS[status][0])
    cond.append(f"размер выборки {limit}")
    label = next(c["label"] for c in cols if c["key"] == sort)
    return {
        "hint": "Штатная выборка: численность, фонд оплаты, средний, минимальный и максимальный оклад.",
        "search": pack_search(
            "ФИО, должность или почта",
            [select_filter("dept", "Отдел", with_all("Все отделы", [(d, d) for d in DEPARTMENTS]), dept),
             select_filter("status", "Статус", with_all("Все статусы", [(k, v[0]) for k, v in EMP_STATUS.items()]), status if status in EMP_STATUS else ""),
             select_filter("limit", "Размер выборки", [(str(n), str(n)) for n in (10, 25, 50, 100, 200)], str(limit))],
        ),
        "summary": [("В таблице", len(shown)), ("Сумма окладов", money(sum(salaries))),
                    ("Средний", money(sum(salaries) / len(salaries) if salaries else 0)),
                    ("Мин / макс", f"{money(min(salaries) if salaries else 0)} / {money(max(salaries) if salaries else 0)}")],
        "chart_title": "Фонд окладов выборки по отделам",
        "chart": make_chart(group_sum(shown, "dept", "salary")),
        "cols": cols,
        "rows": [[f"{r['id']:04d}", r["name"], r["pos"], r["dept"], money(r["salary"]), dmy(r["hired"]), status_chip(r["status"], EMP_STATUS)] for r in shown],
        "totals": ["", "", "", "Итого", money(sum(salaries)), "", ""],
        "caption": selection_text(cond, label, direction, len(raw), len(shown)),
        "sort": sort, "dir": direction,
        "csv_header": ["Табельный", "ФИО", "Должность", "Отдел", "Оклад", "Принят", "Статус"],
        "csv": [[r["id"], r["name"], r["pos"], r["dept"], num_csv(r["salary"]), dmy(r["hired"]), EMP_STATUS[r["status"]][0]] for r in shown],
        "empty": "Сотрудников по этим условиям нет.",
    }

def report_payroll():
    qtext, dept = arg("q"), arg("dept")
    d1, d2 = date_arg("date_from"), date_arg("date_to")
    cols = [col("Дата", "date"), col("Сотрудник", "name"), col("Отдел", "dept"), col("Должность", "pos"), col("Сумма", "amount", True)]
    sort, direction = pick_sort(cols, "date", "desc")
    parts, params = [], []
    if qtext:
        parts.append("(e.name LIKE ? ESCAPE '\\' OR e.pos LIKE ? ESCAPE '\\')")
        params += [like(qtext), like(qtext)]
    if dept:
        parts.append("e.dept=?")
        params.append(dept)
    if d1:
        parts.append("p.date>=?")
        params.append(d1)
    if d2:
        parts.append("p.date<=?")
        params.append(d2)
    sql = """SELECT p.date, p.amount, e.name, e.dept, e.pos FROM payroll p
             JOIN employees e ON e.id=p.emp_id"""
    if parts:
        sql += " WHERE " + " AND ".join(parts)
    raw = [dict(r) for r in q(sql, params)]
    limit = limit_arg(100)
    raw, shown = slice_rows(raw, sort, direction, limit)
    cond = []
    if qtext:
        cond.append(f"поиск «{qtext}»")
    if dept:
        cond.append("отдел: " + dept)
    if d1:
        cond.append("с " + dmy(d1))
    if d2:
        cond.append("по " + dmy(d2))
    cond.append(f"размер выборки {limit}")
    label = next(c["label"] for c in cols if c["key"] == sort)
    return {
        "hint": "История начислений по людям. В главной книге начисление сидит на счетах 20 и 70 одной суммой за день.",
        "search": pack_search(
            "ФИО или должность",
            [select_filter("dept", "Отдел", with_all("Все отделы", [(d, d) for d in DEPARTMENTS]), dept),
             select_filter("limit", "Размер выборки", [(str(n), str(n)) for n in (10, 25, 50, 100, 200)], str(limit))],
            [date_filter("date_from", "Дата с", d1), date_filter("date_to", "Дата по", d2)],
        ),
        "summary": [("Строк", len(shown)), ("Начислено", money(sum(r["amount"] for r in shown))),
                    ("Среднее", money(sum(r["amount"] for r in shown) / len(shown) if shown else 0))],
        "chart_title": "Начисления выборки по отделам",
        "chart": make_chart(group_sum(shown, "dept", "amount")),
        "cols": cols,
        "rows": [[dmy(r["date"]), r["name"], r["dept"], r["pos"], money(r["amount"])] for r in shown],
        "totals": ["", "", "", "Итого", money(sum(r["amount"] for r in shown))],
        "caption": selection_text(cond, label, direction, len(raw), len(shown)),
        "sort": sort, "dir": direction,
        "csv_header": ["Дата", "Сотрудник", "Отдел", "Должность", "Сумма"],
        "csv": [[dmy(r["date"]), r["name"], r["dept"], r["pos"], num_csv(r["amount"])] for r in shown],
        "empty": "Начислений по этим условиям нет.",
    }

def report_balance():
    acc, d1, d2 = arg("acc"), date_arg("date_from"), date_arg("date_to")
    cols = [col("Счёт", "acc"), col("Наименование", "title"), col("Оборот Дт", "debit", True),
            col("Оборот Кт", "credit", True), col("Сальдо Дт", "sd", True), col("Сальдо Кт", "sc", True)]
    sort, direction = pick_sort(cols, "acc", "asc")
    parts, params = [], []
    if acc:
        parts.append("acc=?")
        params.append(acc)
    if d1:
        parts.append("date>=?")
        params.append(d1)
    if d2:
        parts.append("date<=?")
        params.append(d2)
    sql = "SELECT acc, SUM(debit) debit, SUM(credit) credit FROM ledger"
    if parts:
        sql += " WHERE " + " AND ".join(parts)
    sql += " GROUP BY acc"
    raw = []
    for row in q(sql, params):
        saldo = row["debit"] - row["credit"]
        raw.append({"acc": row["acc"], "title": ACC_NAMES.get(row["acc"], "Прочий счёт"),
                    "debit": row["debit"], "credit": row["credit"],
                    "sd": saldo if saldo > 0 else 0, "sc": -saldo if saldo < 0 else 0})
    raw, shown = slice_rows(raw, sort, direction, 100)
    cond = ["за всю историю" if not (d1 or d2 or acc) else "по отобранным проводкам"]
    if acc:
        cond.append("счёт " + acc)
    if d1:
        cond.append("с " + dmy(d1))
    if d2:
        cond.append("по " + dmy(d2))
    label = next(c["label"] for c in cols if c["key"] == sort)
    debit, credit = sum(r["debit"] for r in shown), sum(r["credit"] for r in shown)
    return {
        "hint": "Обороты и сальдо по счетам. Если период не задан, сальдо совпадает с остатком, потому что в базе есть вся история.",
        "search": pack_search(
            "",
            [select_filter("acc", "Счёт", with_all("Все счета", ACC_OPTIONS), acc if acc in ACC_NAMES else "")],
            [date_filter("date_from", "Дата с", d1), date_filter("date_to", "Дата по", d2)],
            q_on=False,
        ),
        "summary": [("Счетов", len(shown)), ("Оборот Дт", money(debit)), ("Оборот Кт", money(credit)),
                    ("Расхождение", money(debit - credit))],
        "chart_title": "Оборот (дебет + кредит) по счетам",
        "chart": make_chart([(ACC_NAMES.get(r["acc"], r["acc"]), r["debit"] + r["credit"]) for r in shown]),
        "cols": cols,
        "rows": [[r["acc"], r["title"], money(r["debit"]), money(r["credit"]), money(r["sd"]) if r["sd"] else "", money(r["sc"]) if r["sc"] else ""] for r in shown],
        "totals": ["", "Итого", money(debit), money(credit), money(sum(r["sd"] for r in shown)), money(sum(r["sc"] for r in shown))],
        "caption": selection_text(cond, label, direction, len(raw), len(shown)),
        "sort": sort, "dir": direction,
        "csv_header": ["Счёт", "Наименование", "Оборот Дт", "Оборот Кт", "Сальдо Дт", "Сальдо Кт"],
        "csv": [[r["acc"], r["title"], num_csv(r["debit"]), num_csv(r["credit"]), num_csv(r["sd"]), num_csv(r["sc"])] for r in shown],
        "empty": "Проводок по этим условиям нет.",
    }

def report_ledger():
    qtext, acc = arg("q"), arg("acc")
    d1, d2 = date_arg("date_from"), date_arg("date_to")
    cols = [col("№", "id"), col("Дата", "date"), col("Счёт", "acc"), col("Описание", "text"),
            col("Дебет", "debit", True), col("Кредит", "credit", True)]
    sort, direction = pick_sort(cols, "id", "desc")
    parts, params = [], []
    if qtext:
        parts.append("text LIKE ? ESCAPE '\\'")
        params.append(like(qtext))
    if acc:
        parts.append("acc=?")
        params.append(acc)
    if d1:
        parts.append("date>=?")
        params.append(d1)
    if d2:
        parts.append("date<=?")
        params.append(d2)
    sql = "SELECT * FROM ledger"
    if parts:
        sql += " WHERE " + " AND ".join(parts)
    raw = [dict(r) for r in q(sql, params)]
    limit = limit_arg()
    raw, shown = slice_rows(raw, sort, direction, limit)
    cond = []
    if qtext:
        cond.append(f"поиск «{qtext}»")
    if acc:
        cond.append("счёт " + acc)
    if d1:
        cond.append("с " + dmy(d1))
    if d2:
        cond.append("по " + dmy(d2))
    cond.append(f"размер выборки {limit}")
    label = next(c["label"] for c in cols if c["key"] == sort)
    return {
        "hint": "Журнал проводок. Это та же главная книга, но с отбором по тексту, счёту и периоду.",
        "search": pack_search(
            "Текст проводки",
            [select_filter("acc", "Счёт", with_all("Все счета", ACC_OPTIONS), acc if acc in ACC_NAMES else ""),
             select_filter("limit", "Размер выборки", [(str(n), str(n)) for n in (10, 25, 50, 100, 200)], str(limit))],
            [date_filter("date_from", "Дата с", d1), date_filter("date_to", "Дата по", d2)],
        ),
        "summary": [("Проводок", len(shown)), ("Дебет", money(sum(r["debit"] for r in shown))),
                    ("Кредит", money(sum(r["credit"] for r in shown)))],
        "chart_title": "Объём выборки по счетам",
        "chart": make_chart(group_sum([{**r, "vol": r["debit"] + r["credit"], "title": ACC_NAMES.get(r["acc"], r["acc"])} for r in shown], "title", "vol")),
        "cols": cols,
        "rows": [[r["id"], dmy(r["date"]), f"{r['acc']} · {ACC_NAMES.get(r['acc'], '')}".rstrip(" ·"), r["text"],
                  money(r["debit"]) if r["debit"] else "", money(r["credit"]) if r["credit"] else ""] for r in shown],
        "totals": ["", "", "", "Итого", money(sum(r["debit"] for r in shown)), money(sum(r["credit"] for r in shown))],
        "caption": selection_text(cond, label, direction, len(raw), len(shown)),
        "sort": sort, "dir": direction,
        "csv_header": ["Номер", "Дата", "Счёт", "Описание", "Дебет", "Кредит"],
        "csv": [[r["id"], dmy(r["date"]), r["acc"], r["text"], num_csv(r["debit"]), num_csv(r["credit"])] for r in shown],
        "empty": "Проводок по этим условиям нет.",
    }

BUILDERS = {
    "sales": report_sales, "stock": report_stock, "staff": report_staff,
    "payroll": report_payroll, "balance": report_balance, "ledger": report_ledger,
}


@app.template_filter("money")
def money_filter(value):
    return money(value)

@app.template_global()
def keep(**updates):
    params = request.args.to_dict(flat=True)
    for key, value in updates.items():
        if value is None or value == "":
            params.pop(key, None)
        else:
            params[key] = value
    return url_for(request.endpoint, **params)

@app.context_processor
def inject():
    role = session.get("role")
    ep = request.endpoint
    return {
        "NAV": [item for item in NAV if role in READ[item[0]]] if role else [],
        "active": ep if ep in MODULE_TITLES else CHILD_ACTIVE.get(ep),
        "code": {e: c for e, _, c in NAV}.get(ep, ""),
        "user_name": session.get("name", ""),
        "role_title": ROLE_TITLES.get(role, ""),
        "initials": initials(session.get("name", "")),
        "ROLES": ROLES,
    }


@app.before_request
def ensure_db():
    init_db()


@app.route("/login", methods=["GET", "POST"])
def login():
    if session.get("login"):
        return redirect(url_for("dashboard"))
    nxt = request.values.get("next", "")
    if not nxt.startswith("/") or nxt.startswith("//"):
        nxt = ""
    if request.method == "POST":
        login_name = (request.form.get("login") or "").strip().lower()
        user = one("SELECT * FROM users WHERE login=?", (login_name,))
        if not user or not check_pw(request.form.get("password") or "", user["password"]):
            log("RL", "Отказ во входе", login_name or "пустой логин", who=(login_name or "—", "—", "—"))
            flash("Неверный логин или пароль", "err")
        else:
            session["login"] = user["login"]
            session["name"] = user["name"]
            session["role"] = user["role"]
            log("RL", "Вход", user["login"])
            return redirect(nxt or url_for("dashboard"))
    return render_template("login.html", demo=DEMO, next=nxt)

@app.route("/logout")
def logout():
    if session.get("login"):
        log("RL", "Выход", session["login"])
    session.clear()
    return redirect(url_for("login"))

@app.route("/")
@guard
def dashboard():
    mats = q("SELECT *, qty * cost AS val FROM materials ORDER BY val DESC")
    rev = one("SELECT COALESCE(SUM(credit),0) s FROM ledger WHERE acc='90.1'")["s"]
    cogs = one("SELECT COALESCE(SUM(debit),0) s FROM ledger WHERE acc='90.2'")["s"]
    cash = one("SELECT COALESCE(SUM(debit),0) - COALESCE(SUM(credit),0) s FROM ledger WHERE acc='51'")["s"]
    stock = sum(m["val"] for m in mats)
    opened = one("SELECT COUNT(*) c FROM orders WHERE status!='paid'")["c"]
    fot = one("SELECT COALESCE(SUM(salary),0) s FROM employees WHERE status='active'")["s"]
    kpi = [("Выручка", money(rev)), ("Валовая прибыль", money(rev - cogs)), ("Деньги на счёте", money(cash)),
           ("Склад", money(stock)), ("Открытые заказы", opened), ("ФОТ в месяц", money(fot))]
    top = max([m["val"] for m in mats] or [1]) or 1
    depts = q("SELECT dept, SUM(salary) s FROM employees WHERE status='active' GROUP BY dept ORDER BY s DESC")
    dept_top = max([d["s"] for d in depts] or [1]) or 1
    last = q("SELECT o.*, m.name mname FROM orders o JOIN materials m ON m.id=o.mat_id ORDER BY o.id DESC LIMIT 6")
    lows = q("SELECT * FROM materials WHERE qty<=? ORDER BY qty, name", (LOW_STOCK,))
    events = q("SELECT * FROM audit ORDER BY id DESC LIMIT 6")
    cat_pairs = [(r["category"], r["s"]) for r in q(
        """SELECT m.category, SUM(o.total) s FROM orders o JOIN materials m ON m.id=o.mat_id
           WHERE o.status IN ('shipped','paid') GROUP BY m.category""")]
    status_pairs = [(ORDER_STATUS[r["status"]][0], r["c"]) for r in q("SELECT status, COUNT(*) c FROM orders GROUP BY status")]
    dept_people = [(r["dept"], r["c"]) for r in q("SELECT dept, COUNT(*) c FROM employees WHERE status='active' GROUP BY dept")]
    weeks = list(reversed(q(
        """SELECT strftime('%Y-%W', date) w, MIN(date) d, SUM(credit) s FROM ledger
           WHERE acc='90.1' GROUP BY w ORDER BY w DESC LIMIT 9""")))
    deliv_pairs = [(r["k"], r["c"]) for r in q(
        """SELECT CASE WHEN o.status='new' THEN 'Ждёт отгрузки' WHEN o.trip_id IS NULL THEN 'Ждёт рейса' WHEN o.delivered IS NOT NULL THEN 'Доставлен'
                       WHEN t.status='transit' THEN 'В пути' ELSE 'Грузится' END k, COUNT(*) c
           FROM orders o LEFT JOIN trips t ON t.id=o.trip_id GROUP BY k""")]
    trip_pairs = [(TRIP_STATUS[r["status"]][0], r["c"]) for r in q("SELECT status, COUNT(*) c FROM trips GROUP BY status")]
    charts = {"cat": donut(cat_pairs, center=short_money), "status": donut(status_pairs, fmt=lambda v: f"{int(v)} шт."),
              "dept": donut(dept_people, fmt=lambda v: f"{int(v)} чел."), "weeks": week_columns(weeks),
              "deliv": donut(deliv_pairs, fmt=lambda v: f"{int(v)} шт."), "trips": donut(trip_pairs, fmt=lambda v: f"{int(v)} шт.")}
    return render_template(
        "dashboard.html", title="Главная", charts=charts, kpi=kpi, mats=mats, top=top, depts=depts, dept_top=dept_top,
        last=last, lows=lows, events=events, STATUS=ORDER_STATUS, ROLE_TITLES=ROLE_TITLES, dtm=dtm,
        pipeline=pipeline_data("dash"), can_create=can_write("sales"),
    )

@app.route("/finance", methods=["GET", "POST"])
@guard
def finance():
    if request.method == "POST":
        debit, credit = num("debit"), num("credit")
        text = (request.form.get("text") or "").strip()
        acc = request.form.get("acc") or ""
        if acc not in ACC_NAMES:
            return back("finance", "Выберите счёт из плана", "err")
        if not text:
            return back("finance", "Нужно описание проводки", "err")
        if debit < 0 or credit < 0 or (debit == 0 and credit == 0):
            return back("finance", "Укажите положительную сумму по дебету или кредиту", "err")
        post(acc, text, debit, credit)
        log("FI", "Ручная проводка", f"{acc} · {text}")
        return back("finance", "Проводка создана")
    qtext, acc = arg("q"), arg("acc")
    sort_map = {"id": "id", "date": "date", "acc": "acc", "text": "text", "debit": "debit", "credit": "credit"}
    sort, direction = sort_args(sort_map, "id", "desc")
    parts, params = [], []
    if qtext:
        parts.append("text LIKE ? ESCAPE '\\'")
        params.append(like(qtext))
    if acc in ACC_NAMES:
        parts.append("acc=?")
        params.append(acc)
    sql = "SELECT * FROM ledger"
    if parts:
        sql += " WHERE " + " AND ".join(parts)
    sql += " ORDER BY " + sql_order(sort_map, sort, direction)
    rows = [[r["id"], dmy(r["date"]), f"{r['acc']} · {ACC_NAMES.get(r['acc'], '')}".rstrip(" ·"), r["text"],
             money(r["debit"]) if r["debit"] else "", money(r["credit"]) if r["credit"] else ""] for r in q(sql, params)]
    totals = one("SELECT COALESCE(SUM(debit),0) d, COALESCE(SUM(credit),0) c FROM ledger")
    plan = []
    balances = {r["acc"]: r for r in q("SELECT acc, SUM(debit) d, SUM(credit) c FROM ledger GROUP BY acc")}
    for code, title in ACCOUNTS:
        item = balances.get(code)
        d, c = (item["d"], item["c"]) if item else (0, 0)
        plan.append([code, title, money(d), money(c), money(d - c)])
    writable = can_write("finance")
    return render_template(
        "page.html", title="Финансы",
        sub="Главная книга. Сюда сами пишут склад, отгрузка, зарплата и выпуск продукции.",
        stats=[("Дебет", money(totals["d"])), ("Кредит", money(totals["c"])), ("Сальдо Дт − Кт", money(totals["d"] - totals["c"]))],
        form_title="Ручная проводка", submit="Провести",
        fields=[fld("acc", "Счёт", options=ACC_OPTIONS, required=True), fld("text", "Описание", required=True),
                fld("debit", "Дебет, ₽", "number", step="0.01", min="0", value=0),
                fld("credit", "Кредит, ₽", "number", step="0.01", min="0", value=0)] if writable else None,
        search=pack_search("Текст проводки", [select_filter("acc", "Счёт", with_all("Все счета", ACC_OPTIONS), acc if acc in ACC_NAMES else "")]),
        table_title="Журнал проводок",
        cols=[col("№", "id"), col("Дата", "date"), col("Счёт", "acc"), col("Описание", "text"), col("Дебет", "debit", True), col("Кредит", "credit", True)],
        rows=rows, sort=sort, dir=direction, caption=f"Найдено: {len(rows)}",
        empty=empty_text(bool(qtext or acc)),
        extra_tables=[{"title": "План счетов и сальдо", "cols": [col("Счёт"), col("Наименование"), col("Оборот Дт", num=True), col("Оборот Кт", num=True), col("Сальдо Дт − Кт", num=True)], "rows": plan}],
    )

@app.route("/materials", methods=["GET", "POST"])
@guard
def materials():
    if request.method == "POST":
        name = (request.form.get("name") or "").strip()
        sku = (request.form.get("sku") or "").strip().upper()
        unit = (request.form.get("unit") or "шт").strip() or "шт"
        category = request.form.get("category") or ""
        supplier = request.form.get("supplier") or ""
        cost, price, qty = num("cost"), num("price"), int(num("qty"))
        if not name:
            return back("materials", "Укажите название", "err")
        if not re.fullmatch(r"[A-Z0-9-]{2,16}", sku):
            return back("materials", "Код: 2–16 символов, латиница, цифры и дефис", "err")
        if category not in CATEGORIES:
            return back("materials", "Выберите категорию", "err")
        if not one("SELECT 1 FROM suppliers WHERE name=?", (supplier,)):
            return back("materials", "Выберите поставщика", "err")
        if cost < 0 or price < 0 or qty < 0:
            return back("materials", "Цена и остаток не могут быть отрицательными", "err")
        if one("SELECT 1 FROM materials WHERE sku=?", (sku,)):
            return back("materials", "Такой код уже есть", "err")
        run("INSERT INTO materials(sku, name, category, unit, qty, cost, price, supplier) VALUES(?,?,?,?,?,?,?,?)",
            (sku, name, category, unit, qty, cost, price, supplier))
        if qty:
            post("10", f"Начальный остаток: {name} × {qty}", qty * cost, 0)
            post("80", f"Начальный остаток: {name}", 0, qty * cost)
        log("MM", "Новый материал", f"{sku} · {name}")
        return back("materials", "Материал создан")
    qtext, category = arg("q"), arg("category")
    sort_map = {"sku": "sku", "name": "name", "category": "category", "qty": "qty", "cost": "cost", "price": "price", "value": "qty*cost", "supplier": "supplier"}
    sort, direction = sort_args(sort_map, "name", "asc")
    parts, params = [], []
    if qtext:
        parts.append("(name LIKE ? ESCAPE '\\' OR sku LIKE ? ESCAPE '\\' OR supplier LIKE ? ESCAPE '\\')")
        params += [like(qtext)] * 3
    if category:
        parts.append("category=?")
        params.append(category)
    sql = "SELECT *, qty*cost AS value FROM materials"
    if parts:
        sql += " WHERE " + " AND ".join(parts)
    sql += " ORDER BY " + sql_order(sort_map, sort, direction)
    writable = can_write("materials")
    rows = []
    for m in q(sql, params):
        qty = Markup(f"{m['qty']} {escape(m['unit'])} ")
        if m["qty"] <= LOW_STOCK:
            qty += chip("мало", "bad")
        action = btn(url_for("receipt", id=m["id"]), "Принять", '<input type="number" name="qty" min="1" value="1" aria-label="Количество">') if writable else ""
        rows.append([m["sku"], m["name"], m["category"], qty, money(m["cost"]), money(m["price"]), money(m["value"]), m["supplier"] or "", action])
    cats = [r["category"] for r in q("SELECT DISTINCT category FROM materials ORDER BY category")]
    suppliers = q("SELECT * FROM suppliers ORDER BY name")
    return render_template(
        "page.html", title="Материалы",
        sub="Складской учёт. Поступление увеличивает остаток и ставит Дт 10 Кт 60 по себестоимости.",
        form_title="Новый материал", submit="Создать",
        fields=[
            fld("sku", "Код", placeholder="MOUSE-2", required=True), fld("name", "Название", required=True),
            fld("category", "Категория", options=[(c, c) for c in CATEGORIES], required=True),
            fld("unit", "Ед. изм.", value="шт", required=True),
            fld("cost", "Себестоимость, ₽", "number", step="0.01", min="0", required=True),
            fld("price", "Цена продажи, ₽", "number", step="0.01", min="0", required=True),
            fld("qty", "Начальный остаток", "number", min="0", value=0),
            fld("supplier", "Поставщик", options=[(s["name"], s["name"]) for s in suppliers], required=True),
        ] if writable else None,
        search=pack_search("Код, название или поставщик", [select_filter("category", "Категория", with_all("Все категории", [(c, c) for c in cats]), category if category in cats else "")]),
        table_title="Складские остатки",
        cols=[col("Код", "sku"), col("Название", "name"), col("Категория", "category"), col("Остаток", "qty", True),
              col("Себестоимость", "cost", True), col("Цена", "price", True), col("Стоимость", "value", True), col("Поставщик", "supplier"), col("")],
        rows=rows, sort=sort, dir=direction, caption=f"Найдено: {len(rows)}", empty=empty_text(bool(qtext or category)),
        extra_tables=[{
            "title": "Поставщики",
            "cols": [col("Название"), col("Город"), col("ИНН")],
            "rows": [[s["name"], s["city"], s["inn"]] for s in suppliers],
        }],
    )

@app.post("/materials/<int:id>/receipt")
@guard
def receipt(id):
    err = receive(id, int(num("qty")))
    return back("materials", err or "Товар принят, проводки созданы в FI", "err" if err else "ok")

# ======================================================================
# Путь заказа: этапы, «следующий шаг», карточка заказа
# ======================================================================
STAGES = [
    (1, "Заявка", "Заказ принят, товар ещё на складе", "Отгрузить"),
    (2, "Отгружен", "Накладная готова, ждёт рейса", "Собрать рейс"),
    (3, "В рейсе", "Грузится к водителю", "Отправить"),
    (4, "В пути", "Едет к клиенту", "Вручить"),
    (5, "Ждёт оплаты", "Доставлен, ждём деньги", "Принять оплату"),
    (6, "Закрыт", "Доставлен и оплачен", "Смотреть"),
]
STAGE_MODULE = {1: "sales", 2: "logistics", 3: "logistics", 4: "logistics", 5: "sales", 6: None}
STAGE_CASE = ("(CASE WHEN o.status='new' THEN 1 WHEN o.trip_id IS NULL THEN 2 WHEN o.delivered IS NOT NULL "
              "THEN (CASE WHEN o.status='paid' THEN 6 ELSE 5 END) WHEN t.status='planned' THEN 3 ELSE 4 END)")

def order_stage(o):
    """Этап заказа 1..6. Оплата может прийти раньше доставки: тогда этап считается по доставке, а оплата отмечается значком."""
    if o["status"] == "new":
        return 1
    if not o["trip_id"]:
        return 2
    if o["delivered"]:
        return 6 if o["status"] == "paid" else 5
    return 3 if o["tstatus"] == "planned" else 4

def next_step(o):
    st, oid = order_stage(o), o["id"]
    if st == 1:
        return {"title": "Отгрузить со склада", "short": "Отгрузить", "button": "Отгрузить со склада", "module": "sales", "who": "менеджер продаж",
                "hint": "Товар спишется со склада, в финансах появятся проводки, а система выпустит товарную накладную.", "post": url_for("order_step", id=oid, step="ship")}
    if st == 2:
        return {"title": "Включить заказ в рейс", "short": "Собрать рейс", "module": "logistics", "who": "кладовщик или логист", "kind": "trip",
                "hint": "Выберите водителя и машину или добавьте заказ в уже готовящийся рейс. Заказ уедет к клиенту вместе с накладной."}
    if st == 3:
        return {"title": "Отправить рейс в путь", "short": "Отправить", "button": "Отправить рейс", "module": "logistics", "who": "кладовщик или логист",
                "hint": "Водитель получит пакет накладных и выедет. Рейс уходит целиком, вместе со всеми заказами в нём.",
                "post": url_for("trip_action", id=o["trip_id"], action="depart")}
    if st == 4:
        return {"title": "Отметить вручение груза", "short": "Вручить", "button": "Груз вручён клиенту", "module": "logistics", "who": "кладовщик или логист",
                "hint": "Клиент получил груз и расписался в накладной. Когда вручены все заказы рейса, рейс закроется сам.", "post": url_for("order_deliver", id=oid)}
    if st == 5:
        return {"title": "Принять оплату", "short": "Оплата", "button": "Оплата получена", "module": "sales", "who": "менеджер продаж",
                "hint": "Деньги поступили на счёт: система проведёт Дт 51 Кт 62 и закроет заказ.", "post": url_for("order_step", id=oid, step="pay")}
    return None

def pipeline_data(mode="dash", active=0):
    counts = {r["st"]: r["c"] for r in q(f"SELECT {STAGE_CASE} st, COUNT(*) c FROM orders o LEFT JOIN trips t ON t.id=o.trip_id GROUP BY st")}
    role, items = session.get("role"), []
    for n, title, hint, cta in STAGES:
        if mode == "filter":
            url, target = url_for("sales", stage=n), "sales"
        else:
            url, target = {1: (url_for("sales", stage=1), "sales"), 2: (url_for("logistics"), "logistics"), 3: (url_for("logistics", status="planned"), "logistics"),
                           4: (url_for("logistics", status="transit"), "logistics"), 5: (url_for("sales", stage=5), "sales"), 6: (url_for("sales", stage=6), "sales")}[n]
        mod = STAGE_MODULE[n]
        items.append({"n": n, "title": title, "hint": hint, "cta": "Показать" if mode == "filter" else cta, "count": counts.get(n, 0),
                      "url": url if role in READ.get(target, ()) else "", "mine": bool(mod and can_write(mod)), "active": n == active})
    return items

def stage_cell(o):
    st = order_stage(o)
    dots = "".join(f'<i class="{"on" if i <= st else ""}"></i>' for i in range(1, 7))
    extra = ' <span class="chip ok">оплачен</span>' if o["status"] == "paid" and st < 6 else ""
    return Markup(f'<span class="dots">{dots}</span>{escape(STAGES[st - 1][1])}{extra}')

def row_action(o):
    step = next_step(o)
    if not step:
        return Markup('<span class="muted">завершён</span>')
    if not can_write(step["module"]):
        return Markup(f'<span class="muted">ждём: {escape(step["who"])}</span>')
    if step.get("post"):
        return btn(step["post"], step["short"], kind="")
    return link_btn(url_for("order_view", id=o["id"]), step["short"], kind="")

def trip_add_order(tid, oid, who=None):
    t, o = trip_row(tid), order_info(oid)
    if not t or t["status"] != "planned":
        return "Добавить заказ можно только в рейс со статусом «Формируется»"
    if not o or o["status"] not in ("shipped", "paid") or o["trip_id"]:
        return "Этот заказ нельзя добавить в рейс: он не отгружен или уже в рейсе"
    weight = sum(order_weight(x) for x in trip_orders(tid)) + order_weight(o)
    if weight > t["capacity"]:
        return f"Перегруз: в рейсе стало бы {kgs(weight)}, а грузоподъёмность {t['plate']} — {kgs(t['capacity'])}"
    run("UPDATE orders SET trip_id=? WHERE id=?", (tid, oid))
    log("LG", "Заказ добавлен в рейс", f"{doc('SO', oid)} → {doc('TR', tid)}", who=who)
    return None


@app.route("/sales", methods=["GET", "POST"])
@guard
def sales():
    if request.method == "POST":
        customer = (request.form.get("customer") or "").strip()
        mat = one("SELECT * FROM materials WHERE id=?", (request.form.get("mat"),))
        qty = int(num("qty"))
        if not customer or not mat or qty < 1:
            return back("sales", "Проверьте клиента, материал и количество", "err")
        city, address = (request.form.get("city") or "").strip(), (request.form.get("address") or "").strip()
        if not one("SELECT 1 FROM customers WHERE name=?", (customer,)):
            run("INSERT INTO customers(name, city, inn, address) VALUES(?,?,?,?)", (customer, city, "", address))
            log("SD", "Новый клиент", customer)
        elif city or address:
            run("UPDATE customers SET city=COALESCE(NULLIF(?, ''), city), address=COALESCE(NULLIF(?, ''), address) WHERE name=?", (city, address, customer))
        oid = run("INSERT INTO orders(customer, mat_id, qty, total, status, created) VALUES(?,?,?,?, 'new', ?)",
                  (customer, mat["id"], qty, qty * mat["price"], date.today().isoformat()))
        log("SD", "Заказ", f"{doc('SO', oid)} · {customer} · {mat['name']} × {qty}")
        flash(f"Заказ {doc('SO', oid)} создан. Следующий шаг: отгрузка со склада.")
        return redirect(url_for("order_view", id=oid))
    qtext, stage = arg("q"), arg("stage")
    active = int(stage) if stage.isdigit() and 1 <= int(stage) <= 6 else 0
    sort_map = {"id": "o.id", "created": "o.created", "customer": "o.customer", "total": "o.total", "stage": STAGE_CASE, "mname": "m.name"}
    sort, direction = sort_args(sort_map, "id", "desc")
    parts, params = [], []
    if qtext:
        parts.append("(o.customer LIKE ? ESCAPE '\\' OR m.name LIKE ? ESCAPE '\\' OR printf('SO-%04d', o.id) LIKE ? ESCAPE '\\')")
        params += [like(qtext)] * 3
    if active:
        parts.append(f"{STAGE_CASE} = ?")
        params.append(active)
    sql = "SELECT o.*, m.name mname, t.status tstatus FROM orders o JOIN materials m ON m.id=o.mat_id LEFT JOIN trips t ON t.id=o.trip_id"
    if parts:
        sql += " WHERE " + " AND ".join(parts)
    sql += " ORDER BY " + sql_order(sort_map, sort, direction)
    writable = can_write("sales")
    rows = [[Markup(f'<a href="{url_for("order_view", id=o["id"])}">{doc("SO", o["id"])}</a>'), dmy(o["created"]), o["customer"],
             f"{o['mname']} × {o['qty']}", money(o["total"]), stage_cell(o), row_action(o)] for o in q(sql, params)]
    customers = q("SELECT * FROM customers ORDER BY name")
    return render_template(
        "page.html", title="Продажи", code="SD", pipeline=pipeline_data("filter", active), can_create=False,
        sub="Нажмите на номер заказа, чтобы открыть его карточку: там видно все шаги и что делать дальше.",
        form_title="Новый заказ", submit="Создать заказ", fold=True, fold_open=bool(arg("new")),
        form_hint="После создания откроется карточка заказа: там сразу видно следующий шаг.",
        fields=[
            fld("customer", "Клиент", required=True, placeholder="ООО «Новый клиент»", datalist=[c["name"] for c in customers]),
            fld("mat", "Товар", options=[(m["id"], f"{m['name']} · остаток {m['qty']} · {money(m['price'])}") for m in q("SELECT * FROM materials ORDER BY name")], required=True),
            fld("qty", "Количество", "number", min="1", value=1, required=True),
            fld("city", "Город доставки", placeholder="для нового клиента"),
            fld("address", "Адрес доставки", placeholder="ул. Ленина, д. 5"),
        ] if writable else None,
        search=pack_search("Клиент, товар или номер SO-0001", [select_filter("stage", "Этап", with_all("Все этапы", [(str(n), t) for n, t, _, _ in STAGES]), str(active) if active else "")]),
        table_title="Заказы",
        cols=[col("№", "id"), col("Дата", "created"), col("Клиент", "customer"), col("Позиция", "mname"), col("Сумма", "total", True), col("Этап", "stage"), col("Дальше")],
        rows=rows, sort=sort, dir=direction, caption=f"Найдено: {len(rows)}", empty=empty_text(bool(qtext or active), "Заказов пока нет."),
        extra_tables=[{"title": "Клиенты", "fold": True, "cols": [col("Название"), col("Город"), col("Адрес доставки"), col("ИНН")],
                       "rows": [[c["name"], c["city"], c["address"] or "—", c["inn"]] for c in customers]}],
    )

@app.route("/sales/<int:id>")
@guard
def order_view(id):
    o = order_info(id)
    if not o:
        return back("sales", "Заказ не найден", "err")
    st, paid = order_stage(o), o["status"] == "paid"
    d = min(st, 5)
    t = trip_row(o["trip_id"]) if o["trip_id"] else None
    caps = [dmy(o["created"]), "склад, накладная", doc("TR", t["id"]) if t else "рейс не назначен",
            dtm(t["departed"]) if t and t["departed"] else "ещё не выехал", dmy(o["delivered"]) if o["delivered"] else "ждём вручения",
            "деньги получены" if paid else "ждём оплаты"]
    steps = []
    for i, title in enumerate(["Заявка", "Отгружен", "В рейсе", "В пути", "Доставлен", "Оплачен"], 1):
        if i <= 5:
            state = "done" if i <= d else ("current" if i == d + 1 else "todo")
        else:
            state = "done" if paid else ("current" if st == 5 else "todo")
        steps.append({"n": i, "title": title, "cap": caps[i - 1], "state": state})
    step = next_step(o)
    allowed = bool(step and can_write(step["module"]))
    primary = btn(step["post"], step["button"], kind="big") if allowed and step and step.get("post") else ""
    secondary = ""
    if allowed and st in (2, 3, 4) and o["status"] == "shipped" and can_write("sales"):
        secondary = btn(url_for("order_step", id=id, step="pay"), "Деньги уже получены: принять оплату")
    planned, free_d, free_v = [], [], []
    if allowed and step and step.get("kind") == "trip":
        busy_d = {r["driver_id"] for r in q("SELECT driver_id FROM trips WHERE status IN ('planned','transit')")}
        busy_v = {r["vehicle_id"] for r in q("SELECT vehicle_id FROM trips WHERE status IN ('planned','transit')")}
        free_d = [r for r in q("SELECT * FROM drivers ORDER BY name") if r["id"] not in busy_d]
        free_v = [r for r in q("SELECT * FROM vehicles ORDER BY capacity") if r["id"] not in busy_v]
        for tr in q("SELECT t.*, d.name dname, v.plate, v.capacity FROM trips t JOIN drivers d ON d.id=t.driver_id JOIN vehicles v ON v.id=t.vehicle_id WHERE t.status='planned' ORDER BY t.id"):
            w = sum(order_weight(x) for x in trip_orders(tr["id"]))
            planned.append({"id": tr["id"], "num": doc("TR", tr["id"]), "label": f"{tr['dname']} · {tr['plate']}", "free": kgs(tr["capacity"] - w), "fits": w + order_weight(o) <= tr["capacity"]})
    pats = [f"%{doc('SO', id)}%"] + ([f"%{doc('TR', o['trip_id'])}%"] if o["trip_id"] else [])
    hist = q("SELECT ts, name, action, details FROM audit WHERE " + " OR ".join(["details LIKE ?"] * len(pats)) + " ORDER BY ts, id", pats)
    ledger = q("SELECT date, acc, text, debit, credit FROM ledger WHERE text LIKE ? ORDER BY id", (f"%{doc('SO', id)}%",))
    return render_template(
        "order.html", title=f"Заказ {doc('SO', id)}", o=o, num=doc("SO", id), st=st, paid=paid, steps=steps, step=step, allowed=allowed,
        primary=primary, secondary=secondary, stage_chip=chip(STAGES[st - 1][1], "ok" if st == 6 else ""), total=money(o["total"]), weight=kgs(order_weight(o)),
        address=full_address(o), t=t, planned=planned, free_drivers=free_d, free_vehicles=free_v, hist=hist, ledger=ledger, money=money,
        role_title=ROLE_TITLES.get(session.get("role"), ""), dtm=dtm, dmy=dmy)

@app.post("/sales/<int:id>/trip")
@guard
def order_to_trip(id):
    trip = request.form.get("trip") or ""
    if trip.isdigit():
        err, ok = trip_add_order(int(trip), id), "Заказ добавлен в рейс"
    else:
        err, new_id = create_trip(int(num("driver")), int(num("vehicle")), [id], request.form.get("route") or "")
        ok = "Рейс создан, заказ уже в нём"
    if err:
        return back("sales", err, "err")
    flash(ok + ". Следующий шаг: отправить рейс в путь.")
    return redirect(url_for("order_view", id=id))


@app.post("/sales/<int:id>/<step>")
@guard
def order_step(id, step):
    if step == "ship":
        err = ship_order(id)
        return back("sales", err or "Заказ отгружен, склад и финансы обновлены", "err" if err else "ok")
    if step == "pay":
        err = pay_order(id)
        return back("sales", err or "Оплата проведена", "err" if err else "ok")
    return back("sales", "Неизвестное действие", "err")

@app.route("/hr", methods=["GET", "POST"])
@guard
def hr():
    if request.method == "POST":
        name = (request.form.get("name") or "").strip()
        pos = (request.form.get("pos") or "").strip()
        dept = request.form.get("dept") or ""
        salary = num("salary")
        hired = request.form.get("hired") or date.today().isoformat()
        email = (request.form.get("email") or "").strip()
        if not name or not pos or dept not in DEPARTMENTS or salary <= 0:
            return back("hr", "Заполните ФИО, должность, отдел и оклад больше нуля", "err")
        run("INSERT INTO employees(name, pos, dept, salary, hired, email, status) VALUES(?,?,?,?,?,?, 'active')",
            (name, pos, dept, salary, hired, email))
        log("HR", "Приём", f"{name} · {pos} · {dept}")
        return back("hr", "Сотрудник принят в штат")
    qtext, dept, status = arg("q"), arg("dept"), arg("status")
    sort_map = {"id": "id", "name": "name", "pos": "pos", "dept": "dept", "salary": "salary", "hired": "hired", "status": "status"}
    sort, direction = sort_args(sort_map, "name", "asc")
    parts, params = [], []
    if qtext:
        parts.append("(name LIKE ? ESCAPE '\\' OR pos LIKE ? ESCAPE '\\' OR email LIKE ? ESCAPE '\\')")
        params += [like(qtext)] * 3
    if dept in DEPARTMENTS:
        parts.append("dept=?")
        params.append(dept)
    if status in EMP_STATUS:
        parts.append("status=?")
        params.append(status)
    sql = "SELECT * FROM employees"
    if parts:
        sql += " WHERE " + " AND ".join(parts)
    sql += " ORDER BY " + sql_order(sort_map, sort, direction)
    writable = can_write("hr")
    rows = []
    for emp in q(sql, params):
        action = ""
        if writable and emp["status"] == "active":
            action = btn(url_for("fire", id=emp["id"]), "Уволить", confirm=f"Уволить {emp['name']}?", kind="danger")
        elif writable:
            action = btn(url_for("rehire", id=emp["id"]), "Вернуть")
        rows.append([f"{emp['id']:04d}", emp["name"], emp["pos"], emp["dept"], money(emp["salary"]), dmy(emp["hired"]), status_chip(emp["status"], EMP_STATUS), action])
    active = q("SELECT salary FROM employees WHERE status='active'")
    fund = sum(e["salary"] for e in active)
    history = q("""SELECT p.date, e.name, e.dept, p.amount FROM payroll p JOIN employees e ON e.id=p.emp_id
                   ORDER BY p.id DESC LIMIT 8""")
    return render_template(
        "page.html", title="Персонал",
        sub="Штат, приём, увольнение и начисление зарплаты. Начисление: Дт 20 Кт 70, люди остаются в списке.",
        stats=[("В штате", len(active)), ("ФОТ в месяц", money(fund)),
               ("Средний оклад", money(fund / len(active) if active else 0))],
        actions=btn(url_for("payroll"), "Начислить зарплату за месяц", kind="") if writable and active else "",
        form_title="Приём в штат", submit="Принять",
        fields=[
            fld("name", "ФИО", required=True), fld("pos", "Должность", required=True),
            fld("dept", "Отдел", options=[(d, d) for d in DEPARTMENTS], required=True),
            fld("salary", "Оклад, ₽", "number", min="1", step="0.01", required=True),
            fld("hired", "Дата приёма", "date", value=date.today().isoformat()),
            fld("email", "Почта", "email", placeholder="name@s4lite.local"),
        ] if writable else None,
        search=pack_search(
            "ФИО, должность или почта",
            [select_filter("dept", "Отдел", with_all("Все отделы", [(d, d) for d in DEPARTMENTS]), dept if dept in DEPARTMENTS else ""),
             select_filter("status", "Статус", with_all("Все статусы", [(k, v[0]) for k, v in EMP_STATUS.items()]), status if status in EMP_STATUS else "")],
        ),
        table_title="Сотрудники",
        cols=[col("Таб. №", "id"), col("ФИО", "name"), col("Должность", "pos"), col("Отдел", "dept"),
              col("Оклад", "salary", True), col("Принят", "hired"), col("Статус", "status"), col("")],
        rows=rows, sort=sort, dir=direction, caption=f"Найдено: {len(rows)}", empty=empty_text(bool(qtext or dept or status)),
        extra_tables=[{
            "title": "Последние начисления",
            "cols": [col("Дата"), col("Сотрудник"), col("Отдел"), col("Сумма", num=True)],
            "rows": [[dmy(r["date"]), r["name"], r["dept"], money(r["amount"])] for r in history],
            "empty": "Зарплату ещё не начисляли.",
        }],
    )

@app.post("/hr/payroll")
@guard
def payroll():
    err, total = run_payroll()
    if err:
        return back("hr", err, "err")
    return back("hr", f"Начислено {money(total)}. Проводки лежат в FI.")

@app.post("/hr/<int:id>/fire")
@guard
def fire(id):
    emp = one("SELECT * FROM employees WHERE id=?", (id,))
    if not emp or emp["status"] != "active":
        return back("hr", "Сотрудник уже не в штате", "err")
    run("UPDATE employees SET status='fired', fired=? WHERE id=?", (date.today().isoformat(), id))
    log("HR", "Увольнение", emp["name"])
    return back("hr", "Сотрудник уволен и исключён из следующего начисления")

@app.post("/hr/<int:id>/rehire")
@guard
def rehire(id):
    emp = one("SELECT * FROM employees WHERE id=?", (id,))
    if not emp or emp["status"] != "fired":
        return back("hr", "Вернуть можно только уволенного", "err")
    run("UPDATE employees SET status='active', fired=NULL WHERE id=?", (id,))
    log("HR", "Возврат в штат", emp["name"])
    return back("hr", "Сотрудник снова в штате")

@app.route("/production", methods=["GET"])
@guard
def production():
    qtext, status = arg("q"), arg("status")
    sort_map = {"id": "p.id", "created": "p.created", "name": "m.name", "qty": "p.qty", "status": "p.status"}
    sort, direction = sort_args(sort_map, "id", "desc")
    parts, params = [], []
    if qtext:
        parts.append("m.name LIKE ? ESCAPE '\\'")
        params.append(like(qtext))
    if status in PROD_STATUS:
        parts.append("p.status=?")
        params.append(status)
    sql = "SELECT p.*, m.name FROM prod_orders p JOIN materials m ON m.id=p.product_id"
    if parts:
        sql += " WHERE " + " AND ".join(parts)
    sql += " ORDER BY " + sql_order(sort_map, sort, direction)
    writable = can_write("production")
    rows = []
    for order in q(sql, params):
        action = btn(url_for("prod_run", id=order["id"]), "Выпустить") if writable and order["status"] == "planned" else ""
        rows.append([doc("PP", order["id"]), dmy(order["created"]), order["name"], order["qty"], status_chip(order["status"], PROD_STATUS), action])
    products = q("SELECT DISTINCT m.* FROM bom b JOIN materials m ON m.id=b.product_id ORDER BY m.name")
    bom_rows = [[r["pname"], r["cname"], f"{r['qty']} {r['unit']}", money(r["cost"]), money(r["cost"] * r["qty"])] for r in q(
        """SELECT p.name pname, c.name cname, b.qty, c.unit, c.cost FROM bom b
           JOIN materials p ON p.id=b.product_id JOIN materials c ON c.id=b.component_id
           ORDER BY p.name, c.name""")]
    return render_template(
        "page.html", title="Производство",
        sub="Спецификация списывает комплектующие и принимает готовую продукцию. Счёт 20 транзитный: Дт 20 Кт 10, затем Дт 10 Кт 20.",
        form_title="Новый производственный заказ", submit="Создать",
        fields=[
            fld("product", "Изделие", options=[(p["id"], p["name"]) for p in products], required=True),
            fld("qty", "Количество", "number", min="1", value=1, required=True),
        ] if writable and products else None,
        search=pack_search("Изделие", [select_filter("status", "Статус", with_all("Все статусы", [(k, v[0]) for k, v in PROD_STATUS.items()]), status if status in PROD_STATUS else "")]),
        table_title="Производственные заказы",
        cols=[col("№", "id"), col("Дата", "created"), col("Изделие", "name"), col("Кол-во", "qty", True), col("Статус", "status"), col("")],
        rows=rows, sort=sort, dir=direction, caption=f"Найдено: {len(rows)}", empty=empty_text(bool(qtext or status), "Заказов пока нет."),
        extra_tables=[{
            "title": "Спецификации",
            "cols": [col("Изделие"), col("Комплектующее"), col("Норма"), col("Себестоимость", num=True), col("На единицу", num=True)],
            "rows": bom_rows,
        }],
    )

@app.post("/production")
@guard
def prod_create():
    err, _pid = create_prod(request.form.get("product"), int(num("qty")))
    return back("production", err or "Производственный заказ создан", "err" if err else "ok")

@app.post("/production/<int:id>/run")
@guard
def prod_run(id):
    err = release_production(id)
    return back("production", err or "Продукция выпущена, комплектующие списаны", "err" if err else "ok")

@app.route("/stats")
@guard
def stats():
    reports = allowed_reports()
    allowed = dict(reports)
    code = request.args.get("report", reports[0][0])
    if code not in allowed:
        code = reports[0][0]
    built = BUILDERS[code]()
    built["search"]["hidden"] = [{"name": "report", "value": code}]
    built["search"]["reset"] = url_for("stats", report=code)
    built["search"]["action"] = url_for("stats")
    return render_template("stats.html", title="Статистика и отчёты", reports=reports, report=code, **built)

@app.route("/stats/export")
@guard
def stats_export():
    reports = dict(allowed_reports())
    code = request.args.get("report", "sales")
    if code not in reports:
        return back("stats", "Этот отчёт вашей роли недоступен", "err")
    built = BUILDERS[code]()
    buf = io.StringIO()
    writer = csv.writer(buf, delimiter=";")
    writer.writerow(built["csv_header"])
    writer.writerows(built["csv"])
    writer.writerow([])
    for label, value in built["summary"]:
        writer.writerow([label, value])
    payload = "\ufeff" + buf.getvalue()
    return Response(payload, mimetype="text/csv; charset=utf-8",
                    headers={"Content-Disposition": f"attachment; filename=otchet-{code}.csv"})

@app.route("/audit")
@guard
def audit():
    qtext, module, role = arg("q"), arg("module"), arg("role")
    sort_map = {"ts": "ts", "name": "name", "role": "role", "module": "module", "action": "action", "details": "details"}
    sort, direction = sort_args(sort_map, "ts", "desc")
    parts, params = [], []
    if qtext:
        parts.append("(details LIKE ? ESCAPE '\\' OR action LIKE ? ESCAPE '\\' OR name LIKE ? ESCAPE '\\' OR login LIKE ? ESCAPE '\\')")
        params += [like(qtext)] * 4
    if module in AUDIT_MODULES:
        parts.append("module=?")
        params.append(module)
    if role in ROLES:
        parts.append("role=?")
        params.append(role)
    sql = "SELECT * FROM audit"
    if parts:
        sql += " WHERE " + " AND ".join(parts)
    sql += " ORDER BY " + sql_order(sort_map, sort, direction)
    found = q(sql, params)
    rows = [[dtm(r["ts"]), r["name"], ROLE_TITLES.get(r["role"], r["role"]), r["module"], r["action"], r["details"]] for r in found]
    return render_template(
        "page.html", title="Журнал аудита",
        sub="Кто вошёл, кто создал заказ, провёл зарплату или изменил склад. Записи не редактируются.",
        search=pack_search(
            "Сотрудник, действие или детали",
            [select_filter("module", "Модуль", with_all("Все модули", [(m, m) for m in AUDIT_MODULES]), module if module in AUDIT_MODULES else ""),
             select_filter("role", "Роль", with_all("Все роли", [(k, v) for k, v in ROLES.items()]), role if role in ROLES else "")],
        ),
        table_title="События",
        cols=[col("Когда", "ts"), col("Кто", "name"), col("Роль", "role"), col("Модуль", "module"), col("Действие", "action"), col("Детали", "details")],
        rows=rows, sort=sort, dir=direction, caption=f"Найдено: {len(rows)}", empty=empty_text(bool(qtext or module or role)),
    )

@app.route("/users", methods=["GET", "POST"])
@guard
def users():
    if request.method == "POST":
        login_name = (request.form.get("login") or "").strip().lower()
        password = request.form.get("password") or ""
        name = (request.form.get("name") or "").strip()
        role = request.form.get("role") or ""
        if not re.fullmatch(r"[a-z0-9]{3,16}", login_name):
            return back("users", "Логин: 3–16 символов, латиница и цифры", "err")
        if len(password) < 3:
            return back("users", "Пароль не короче 3 символов", "err")
        if role not in ROLES or not name:
            return back("users", "Укажите имя и роль", "err")
        if one("SELECT 1 FROM users WHERE login=?", (login_name,)):
            return back("users", "Такой логин уже есть", "err")
        run("INSERT INTO users(login, password, name, role) VALUES(?,?,?,?)", (login_name, hash_pw(password), name, role))
        log("RL", "Новый пользователь", f"{login_name} · {ROLES[role]}")
        return back("users", "Пользователь создан")
    people = q("SELECT * FROM users ORDER BY id")
    return render_template(
        "users.html", title="Роли и доступ",
        users=people, matrix_head=[ROLES[r] for r in ROLE_ORDER], role_order=ROLE_ORDER,
        matrix=[{"title": f"{code} · {name}", "cells": [access_mark(role, ep) for role in ROLE_ORDER]} for ep, name, code in NAV],
        writable=can_write("users"),
        fields=[fld("login", "Логин", placeholder="ivanov", required=True), fld("password", "Пароль", "password", required=True),
                fld("name", "Имя", required=True), fld("role", "Роль", options=list(ROLES.items()), required=True)],
    )

@app.errorhandler(404)
def not_found(_e):
    if not session.get("login"):
        return redirect(url_for("login"))
    return render_template("page.html", title="Страница не найдена", sub="Такого раздела нет.", cols=[], rows=[], sort="", dir=""), 404



# ======================================================================
# Логистика: накладные, рейсы, доставка
# ======================================================================
DRIVERS_SEED = [
    ("Сидоров Пётр Иванович", "+7 (916) 111-22-33", "77 12 345678"), ("Крылов Андрей Николаевич", "+7 (925) 222-33-44", "50 08 112233"),
    ("Хабибуллин Радик Ильдарович", "+7 (903) 333-44-55", "16 21 778899"), ("Гаврилов Сергей Павлович", "+7 (926) 444-55-66", "77 19 556644"),
    ("Мельников Олег Викторович", "+7 (915) 555-66-77", "69 04 223344"), ("Тарасов Игорь Леонидович", "+7 (999) 666-77-88", "36 15 998877"),
]
VEHICLES_SEED = [
    ("А123ВС 77", "ГАЗель NEXT", 1500), ("Е456КХ 77", "Ford Transit", 1200), ("М789ОР 50", "MAN TGL", 5000),
    ("Н321ТУ 197", "КАМАЗ-5320", 8000), ("С654АВ 77", "Mercedes Sprinter", 1400), ("Р987ЕК 777", "Hyundai HD78", 3500),
]

def kgs(value):
    return f"{value:,.1f} кг".replace(",", " ").replace(".", ",")

def unit_weight(category):
    return CATEGORY_WEIGHT.get(category, 1.0)

def order_info(oid):
    return one(
        """SELECT o.*, m.sku, m.name mname, m.unit, m.category, c.city, c.inn, c.address, t.status tstatus
           FROM orders o JOIN materials m ON m.id=o.mat_id
           LEFT JOIN customers c ON c.name=o.customer LEFT JOIN trips t ON t.id=o.trip_id WHERE o.id=?""", (oid,))

def order_weight(o):
    return round(o["qty"] * unit_weight(o["category"]), 1)

def full_address(o):
    parts = [f"г. {o['city']}" if o["city"] else "", o["address"] or ""]
    return ", ".join(p for p in parts if p) or "адрес не указан"

def sign(kind, i):
    return hmac.new(app.secret_key.encode(), f"{kind}:{i}".encode(), hashlib.sha256).hexdigest()[:10]

def verify_url(kind, i):
    return url_for("verify", kind=kind, id=i, sig=sign(kind, i), _external=True)

def delivery_state(o):
    """(текст, цвет) статуса доставки заказа. Нужны поля status, trip_id, delivered, tstatus."""
    if o["status"] == "new":
        return "Ждёт отгрузки", "warn"
    if not o["trip_id"]:
        return "Собран, ждёт рейса", "warn"
    if o["delivered"]:
        return "Доставлен", "ok"
    return {"planned": ("Грузится в рейс", ""), "transit": ("В пути", "")}.get(o["tstatus"], ("В рейсе", ""))

def trip_row(tid):
    return one(
        """SELECT t.*, d.name dname, d.phone, d.license, v.plate, v.model, v.capacity FROM trips t
           JOIN drivers d ON d.id=t.driver_id JOIN vehicles v ON v.id=t.vehicle_id WHERE t.id=?""", (tid,))

def trip_orders(tid):
    return [order_info(r["id"]) for r in q("SELECT id FROM orders WHERE trip_id=? ORDER BY id", (tid,))]

def waiting_orders():
    return [order_info(r["id"]) for r in q("SELECT id FROM orders WHERE status IN ('shipped','paid') AND trip_id IS NULL ORDER BY id")]

def create_trip(driver_id, vehicle_id, order_ids, route="", when=None, who=None):
    """Формирует рейс. Возвращает (ошибка, id рейса)."""
    if not order_ids:
        return "Отметьте хотя бы один заказ для рейса", None
    drv = one("SELECT * FROM drivers WHERE id=?", (driver_id,))
    veh = one("SELECT * FROM vehicles WHERE id=?", (vehicle_id,))
    if not drv or not veh:
        return "Выберите водителя и автомобиль", None
    if one("SELECT 1 FROM trips WHERE driver_id=? AND status IN ('planned','transit')", (driver_id,)):
        return f"Водитель {drv['name']} уже занят в другом рейсе", None
    if one("SELECT 1 FROM trips WHERE vehicle_id=? AND status IN ('planned','transit')", (vehicle_id,)):
        return f"Автомобиль {veh['plate']} уже занят в другом рейсе", None
    orders = []
    for oid in order_ids:
        o = order_info(oid)
        if not o or o["status"] not in ("shipped", "paid") or o["trip_id"]:
            return f"Заказ {doc('SO', oid)} нельзя включить в рейс: он не отгружен или уже в рейсе", None
        orders.append(o)
    weight = sum(order_weight(o) for o in orders)
    if weight > veh["capacity"]:
        return f"Перегруз: груз {kgs(weight)}, а грузоподъёмность {veh['plate']} — {kgs(veh['capacity'])}", None
    if not route.strip():
        cities = []
        for o in orders:
            if o["city"] and o["city"] not in cities:
                cities.append(o["city"])
        route = " → ".join([COMPANY["city"]] + cities)
    day = when or date.today().isoformat()
    tid = run("INSERT INTO trips(driver_id, vehicle_id, status, route, created) VALUES(?,?, 'planned', ?, ?)",
              (driver_id, vehicle_id, route.strip(), day))
    for o in orders:
        run("UPDATE orders SET trip_id=? WHERE id=?", (tid, o["id"]))
    log("LG", "Рейс сформирован", f"{doc('TR', tid)} · {drv['name']} · {veh['plate']} · {', '.join(doc('SO', o['id']) for o in orders)} · {kgs(weight)}",
        at(day, "15:00") if when else now_ts(), who)
    return None, tid

def trip_depart(tid, when=None, who=None):
    t = trip_row(tid)
    if not t or t["status"] != "planned":
        return "Отправить можно только рейс в статусе «Формируется»"
    stamp = at(when, "16:30") if when else now_ts()
    run("UPDATE trips SET status='transit', departed=? WHERE id=?", (stamp, tid))
    log("LG", "Рейс отправлен", f"{doc('TR', tid)} · {t['route']}", stamp, who)
    return None

def deliver_order(oid, when=None, who=None):
    o = order_info(oid)
    if not o or not o["trip_id"] or o["tstatus"] != "transit":
        return "Вручить можно только заказ из рейса со статусом «В пути»"
    if o["delivered"]:
        return "Заказ уже вручён"
    day = when or date.today().isoformat()
    run("UPDATE orders SET delivered=? WHERE id=?", (day, oid))
    log("LG", "Груз вручён", f"{doc('SO', oid)} · {o['customer']}", at(day, "12:00") if when else now_ts(), who)
    if not one("SELECT 1 FROM orders WHERE trip_id=? AND delivered IS NULL", (o["trip_id"],)):
        run("UPDATE trips SET status='done', finished=? WHERE id=?", (day, o["trip_id"]))
        log("LG", "Рейс завершён", doc("TR", o["trip_id"]), at(day, "18:00") if when else now_ts(), who)
    return None

def trip_cancel(tid, who=None):
    t = trip_row(tid)
    if not t or t["status"] != "planned":
        return "Расформировать можно только рейс в статусе «Формируется»"
    run("UPDATE orders SET trip_id=NULL WHERE trip_id=?", (tid,))
    run("DELETE FROM trips WHERE id=?", (tid,))
    log("LG", "Рейс расформирован", f"{doc('TR', tid)} · заказы вернулись в очередь", who=who)
    return None

def seed_logistics(rng, today, who):
    for row in DRIVERS_SEED:
        run("INSERT INTO drivers(name, phone, license) VALUES(?,?,?)", row)
    for row in VEHICLES_SEED:
        run("INSERT INTO vehicles(plate, model, capacity) VALUES(?,?,?)", row)
    orders = [order_info(r["id"]) for r in q("SELECT id FROM orders WHERE status IN ('shipped','paid') ORDER BY created, id")]
    core = orders[:-5]                      # последние 5 заказов остаются в очереди «ждут рейса»
    old, recent = core[:-7], core[-7:]      # 4 заказа едут, 3 грузятся, остальные уже доставлены
    drivers = [r["id"] for r in q("SELECT id FROM drivers")]
    vehicles = q("SELECT * FROM vehicles")

    def fleet(chunk, skip_d=(), skip_v=()):
        weight = sum(order_weight(o) for o in chunk)
        cars = [v["id"] for v in vehicles if v["capacity"] >= weight and v["id"] not in skip_v]
        return rng.choice([d for d in drivers if d not in skip_d]), rng.choice(cars)

    def make(chunk, day):
        d_id, v_id = fleet(chunk, *busy)
        err, tid = create_trip(d_id, v_id, [o["id"] for o in chunk], when=day, who=who)
        if err:
            raise RuntimeError(err)
        return tid, d_id, v_id

    busy = ((), ())
    i = 0
    while i < len(old):
        chunk = old[i:i + rng.randint(3, 5)]
        i += len(chunk)
        day = min(date.fromisoformat(chunk[-1]["created"]) + timedelta(days=1), today)
        tid, _, _ = make(chunk, day.isoformat())
        trip_depart(tid, when=day.isoformat(), who=who)
        for o in chunk:
            deliver_order(o["id"], when=min(day + timedelta(days=rng.randint(1, 3)), today).isoformat(), who=who)
    first, rest = recent[:4], recent[4:]
    if first:
        day = first[-1]["created"]
        tid, d_id, v_id = make(first, day)
        trip_depart(tid, when=day, who=who)
        deliver_order(first[0]["id"], when=today.isoformat(), who=who)
        busy = ((d_id,), (v_id,))
        if rest[:3]:
            make(rest[:3], rest[2]["created"] if len(rest) >= 3 else rest[-1]["created"])

def order_doc(o):
    trip = None
    if o["trip_id"]:
        t = trip_row(o["trip_id"])
        trip = {"num": doc("TR", t["id"]), "driver": t["dname"], "phone": t["phone"] or "—", "vehicle": f"{t['model']} {t['plate']}", "route": t["route"] or "—"}
    return {"num": doc("TN", o["id"]), "so": doc("SO", o["id"]), "date": dmy(o["created"]), "customer": o["customer"], "inn": o["inn"] or "—",
            "address": full_address(o), "sku": o["sku"], "name": o["mname"], "unit": o["unit"], "qty": o["qty"], "total": o["total"],
            "weight": order_weight(o), "state": delivery_state(o)[0], "trip": trip}

def trip_doc(t):
    return {"num": doc("TR", t["id"]), "driver": t["dname"], "phone": t["phone"] or "—", "license": t["license"] or "—", "vehicle": f"{t['model']} {t['plate']}",
            "capacity": t["capacity"], "route": t["route"] or "—", "created": dmy(t["created"]), "departed": dtm(t["departed"]) if t["departed"] else "",
            "state": TRIP_STATUS[t["status"]][0]}

def pdf_response(data, name):
    inline = request.args.get("inline") == "1"
    return Response(data, mimetype="application/pdf", headers={"Content-Disposition": f'{"inline" if inline else "attachment"}; filename="{name}"'})

def short_route(route):
    stops = [x.strip() for x in (route or "").split("→")]
    if len(stops) <= 3:
        return route or "—"
    return Markup(f'<span title="{escape(route)}">{escape(stops[0])} → … → {escape(stops[-1])} <small class="hint">({len(stops) - 1} ост.)</small></span>')

def pct(value):
    return f"{value:.1f}%".replace(".", ",") if value < 10 else f"{value:.0f}%"

def link_btn(url, label, kind="ghost"):
    return Markup(f'<a class="btn {kind}" href="{escape(url)}">{escape(label)}</a>')


@app.route("/sales/<int:id>/waybill.pdf")
@guard
def order_waybill(id):
    o = order_info(id)
    if not o:
        return back("sales", "Заказ не найден", "err")
    if o["status"] == "new":
        return back("sales", "Накладная формируется после отгрузки заказа", "err")
    data = pdfdocs.order_pdf(order_doc(o), COMPANY, verify_url("order", id))
    log("SD", "Накладная", f"{doc('TN', id)} · {o['customer']} · скачана")
    return pdf_response(data, f"waybill_{doc('TN', id)}.pdf")

@app.route("/logistics")
@guard
def logistics():
    qtext, status = arg("q"), arg("status")
    sort_map = {"id": "t.id", "created": "t.created", "dname": "d.name", "plate": "v.plate", "cnt": "cnt", "status": "t.status"}
    sort, direction = sort_args(sort_map, "id", "desc")
    parts, params = [], []
    if qtext:
        parts.append("(d.name LIKE ? ESCAPE '\\' OR v.plate LIKE ? ESCAPE '\\' OR t.route LIKE ? ESCAPE '\\' OR printf('TR-%04d', t.id) LIKE ? ESCAPE '\\')")
        params += [like(qtext)] * 4
    if status in TRIP_STATUS:
        parts.append("t.status=?")
        params.append(status)
    sql = ("SELECT t.*, d.name dname, v.plate, v.model, (SELECT COUNT(*) FROM orders o WHERE o.trip_id=t.id) cnt "
           "FROM trips t JOIN drivers d ON d.id=t.driver_id JOIN vehicles v ON v.id=t.vehicle_id")
    if parts:
        sql += " WHERE " + " AND ".join(parts)
    sql += " ORDER BY " + sql_order(sort_map, sort, direction)
    rows = []
    for t in q(sql, params):
        weight = sum(order_weight(o) for o in trip_orders(t["id"]))
        rows.append([Markup(f'<a href="{url_for("trip_view", id=t["id"])}">{doc("TR", t["id"])}</a>'), dmy(t["created"]), t["dname"], f"{t['model']} · {t['plate']}",
                     short_route(t["route"]), t["cnt"], kgs(weight), status_chip(t["status"], TRIP_STATUS), link_btn(url_for("trip_pdf", id=t["id"]), "Накладные PDF")])
    busy_d = {r["driver_id"] for r in q("SELECT driver_id FROM trips WHERE status IN ('planned','transit')")}
    busy_v = {r["vehicle_id"] for r in q("SELECT vehicle_id FROM trips WHERE status IN ('planned','transit')")}
    trips_by = {k: v for k, v in ((r["driver_id"], r["c"]) for r in q("SELECT driver_id, COUNT(*) c FROM trips GROUP BY driver_id"))}
    trips_vb = {k: v for k, v in ((r["vehicle_id"], r["c"]) for r in q("SELECT vehicle_id, COUNT(*) c FROM trips GROUP BY vehicle_id"))}
    drivers = [dict(r, busy=r["id"] in busy_d, trips=trips_by.get(r["id"], 0)) for r in q("SELECT * FROM drivers ORDER BY name")]
    vehicles = [dict(r, busy=r["id"] in busy_v, trips=trips_vb.get(r["id"], 0)) for r in q("SELECT * FROM vehicles ORDER BY model")]
    waiting = [{"id": o["id"], "num": doc("TN", o["id"]), "date": dmy(o["created"]), "customer": o["customer"], "address": full_address(o),
                "cargo": f"{o['mname']} × {o['qty']}", "weight": order_weight(o)} for o in waiting_orders()]
    cnt = {k: one("SELECT COUNT(*) c FROM trips WHERE status=?", (k,))["c"] for k in TRIP_STATUS}
    stats = [("Ждут рейса", f"{len(waiting)} · {kgs(sum(w['weight'] for w in waiting))}"), ("Формируются", cnt["planned"]), ("В пути", cnt["transit"]),
             ("Доставлено рейсов", cnt["done"]), ("Свободных водителей", sum(1 for d in drivers if not d["busy"]))]
    return render_template(
        "logistics.html", title="Логистика", stats=stats, writable=can_write("logistics"), waiting=waiting, drivers=drivers, vehicles=vehicles,
        search=pack_search("Рейс, водитель, номер авто или маршрут", [select_filter("status", "Статус рейса", with_all("Все статусы", [(k, v[0]) for k, v in TRIP_STATUS.items()]), status)]),
        cols=[col("Рейс", "id"), col("Создан", "created"), col("Водитель", "dname"), col("Автомобиль", "plate"), col("Маршрут"), col("Заказов", "cnt", True),
              col("Масса", None, True), col("Статус", "status"), col("Документы")],
        rows=rows, sort=sort, dir=direction, caption=f"Найдено рейсов: {len(rows)}", empty=empty_text(bool(qtext or status), "Рейсов пока нет."))

@app.post("/logistics/trip")
@guard
def trip_create():
    ids = [int(x) for x in request.form.getlist("orders") if x.isdigit()]
    err, tid = create_trip(int(num("driver")), int(num("vehicle")), ids, request.form.get("route") or "")
    if err:
        return back("logistics", err, "err")
    flash("Рейс сформирован. Скачайте пакет накладных и отправьте водителя в путь.")
    return redirect(url_for("trip_view", id=tid))

@app.post("/logistics/driver")
@guard
def driver_add():
    name, phone, lic = [(request.form.get(k) or "").strip() for k in ("name", "phone", "license")]
    if not name:
        return back("logistics", "Укажите ФИО водителя", "err")
    run("INSERT INTO drivers(name, phone, license) VALUES(?,?,?)", (name, phone, lic))
    log("LG", "Водитель добавлен", name)
    return back("logistics", "Водитель добавлен")

@app.post("/logistics/vehicle")
@guard
def vehicle_add():
    plate = (request.form.get("plate") or "").strip().upper()
    model = (request.form.get("model") or "").strip()
    capacity = num("capacity")
    if not plate or not model or capacity <= 0:
        return back("logistics", "Заполните госномер, модель и грузоподъёмность больше нуля", "err")
    if one("SELECT 1 FROM vehicles WHERE plate=?", (plate,)):
        return back("logistics", "Автомобиль с таким номером уже есть", "err")
    run("INSERT INTO vehicles(plate, model, capacity) VALUES(?,?,?)", (plate, model, capacity))
    log("LG", "Автомобиль добавлен", f"{model} · {plate} · {kgs(capacity)}")
    return back("logistics", "Автомобиль добавлен")

@app.route("/logistics/trip/<int:id>")
@guard
def trip_view(id):
    t = trip_row(id)
    if not t:
        return back("logistics", "Рейс не найден", "err")
    orders = trip_orders(id)
    weight = sum(order_weight(o) for o in orders)
    writable = can_write("logistics")
    rows = []
    for o in orders:
        label, kind = delivery_state(o)
        action = Markup("")
        if writable and t["status"] == "transit" and not o["delivered"]:
            action = btn(url_for("order_deliver", id=o["id"]), "Вручено")
        rows.append([link_btn(url_for("order_waybill", id=o["id"]), doc("TN", o["id"])), o["customer"], full_address(o), f"{o['mname']} × {o['qty']}",
                     kgs(order_weight(o)), chip(label, kind), dmy(o["delivered"]) if o["delivered"] else "—", action])
    actions = Markup("")
    if writable and t["status"] == "planned":
        actions = btn(url_for("trip_action", id=id, action="depart"), "Отправить в путь", kind="") + btn(url_for("trip_action", id=id, action="cancel"), "Расформировать", confirm="Расформировать рейс? Заказы вернутся в очередь.", kind="danger")
    elif writable and t["status"] == "transit":
        actions = btn(url_for("trip_action", id=id, action="deliver"), "Вручить весь груз", confirm="Отметить все заказы рейса как вручённые?")
    url = verify_url("trip", id)
    return render_template(
        "trip.html", title=f"Рейс {doc('TR', id)}", t=t, num=doc("TR", id), state=status_chip(t["status"], TRIP_STATUS), rows=rows, actions=actions,
        stats=[("Заказов в рейсе", len(orders)), ("Масса груза", kgs(weight)), ("Загрузка авто", pct(weight / t["capacity"] * 100)),
               ("Отправление", dtm(t["departed"]) if t["departed"] else "ещё нет")],
        pdf=url_for("trip_pdf", id=id), url=url, qr=Markup(pdfdocs.qr_svg(url, 168)), departed=dtm(t["departed"]) if t["departed"] else "—", finished=dmy(t["finished"]) if t["finished"] else "—")

@app.post("/logistics/trip/<int:id>/<action>")
@guard
def trip_action(id, action):
    if action == "depart":
        err, ok = trip_depart(id), "Рейс отправлен в путь"
    elif action == "cancel":
        err, ok = trip_cancel(id), "Рейс расформирован, заказы вернулись в очередь"
        if not err:
            flash(ok)
            return redirect(url_for("logistics"))
    elif action == "deliver":
        err, ok = None, "Весь груз рейса вручён, рейс завершён"
        for o in trip_orders(id):
            if not o["delivered"]:
                err = deliver_order(o["id"]) or err
    else:
        err, ok = "Неизвестное действие", ""
    return back("logistics", err or ok, "err" if err else "ok")

@app.post("/logistics/order/<int:id>/deliver")
@guard
def order_deliver(id):
    err = deliver_order(id)
    return back("logistics", err or "Груз вручён грузополучателю", "err" if err else "ok")

@app.route("/logistics/trip/<int:id>/pdf")
@guard
def trip_pdf(id):
    t = trip_row(id)
    orders = trip_orders(id)
    if not t or not orders:
        return back("logistics", "Рейс не найден", "err")
    docs = [order_doc(o) for o in orders]
    urls = {d["num"]: verify_url("order", o["id"]) for d, o in zip(docs, orders)}
    data = pdfdocs.trip_pdf(trip_doc(t), docs, COMPANY, verify_url("trip", id), urls)
    log("LG", "Пакет накладных", f"{doc('TR', id)} · накладных {len(docs)} · скачан")
    return pdf_response(data, f"trip_{doc('TR', id)}.pdf")

@app.route("/verify/<kind>/<int:id>/<sig>")
def verify(kind, id, sig):
    """Публичная проверка груза по QR-коду: без входа в систему, без цен и финансовых данных."""
    if kind not in ("order", "trip") or not hmac.compare_digest(sig, sign(kind, id)):
        return Response("Документ не найден или ссылка повреждена.", 404, mimetype="text/plain; charset=utf-8")
    if kind == "order":
        o = order_info(id)
        if not o:
            return Response("Документ не найден.", 404, mimetype="text/plain; charset=utf-8")
        t, orders = (trip_row(o["trip_id"]) if o["trip_id"] else None), [o]
        label, kind_css = delivery_state(o)
        title = f"Накладная {doc('TN', id)}"
    else:
        t = trip_row(id)
        if not t:
            return Response("Документ не найден.", 404, mimetype="text/plain; charset=utf-8")
        orders = trip_orders(id)
        label, kind_css = TRIP_STATUS[t["status"]]
        title = f"Рейс {doc('TR', id)}"
    items = [{"num": doc("TN", o["id"]), "customer": o["customer"], "address": full_address(o), "cargo": f"{o['mname']} × {o['qty']} {o['unit']}",
              "weight": kgs(order_weight(o)), "state": delivery_state(o)} for o in orders]
    return render_template("verify.html", title=title, label=label, kind=kind_css, t=t, trip_num=doc("TR", t["id"]) if t else "", items=items,
                           total=kgs(sum(order_weight(o) for o in orders)), company=COMPANY, departed=dtm(t["departed"]) if t and t["departed"] else "")


if __name__ == "__main__":
    init_db()
    app.run(host=os.environ.get("S4_HOST", "127.0.0.1"), port=5000, debug=True, use_reloader=False)
