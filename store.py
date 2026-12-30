"""Durable orders, payment receipts and historical reporting."""

import io
import math
import csv
import json
import secrets
import sqlite3
import time
from datetime import datetime, timezone, timedelta
from decimal import Decimal as D

PERIODS = {
    "hour": ("Час", 3600),
    "day": ("День", 86400),
    "week": ("Неделя", 604800),
    "month": ("Месяц", 2592000),
    "all": ("Всё время", 0),
}
ZONE = timezone(timedelta(hours=5))
DEFAULTS = dict(
    stock="0",
    price="25",
    gram="9704",
    bank="1",
    usd="12301.66",
    star="0.013",
    network="0",
    topics="0",
    exchange="0",
    extra="0",
)
NAMES = dict(
    stock="Остаток вручную, GRAM",
    price="Цена 0,1 GRAM, ⭐",
    gram="Сум за GRAM",
    bank="Банк, %",
    usd="Сум за USD",
    star="USD за ⭐",
    network="Сеть, GRAM/заказ",
    topics="Сбор за темы, %",
    exchange="Обмен/вывод, %",
    extra="Прочие расходы, сум/заказ",
)
AMOUNT = D("0.1")


def now():
    return int(time.time())


def local(ts):
    return datetime.fromtimestamp(ts, ZONE).strftime("%d.%m.%Y %H:%M")


def lower(period, end):
    seconds = PERIODS[period][1]
    return end - seconds if seconds else 0


def number(x, places=2):
    return f"{x:,.{places}f}".replace(",", " ").replace(".", ",")


def connect(path):
    db = sqlite3.connect(path, timeout=10)
    db.row_factory = sqlite3.Row
    db.executescript("""
    PRAGMA journal_mode=WAL;
    PRAGMA foreign_keys=ON;
    CREATE TABLE IF NOT EXISTS settings(k TEXT PRIMARY KEY,v TEXT NOT NULL);
    CREATE TABLE IF NOT EXISTS users(uid INTEGER PRIMARY KEY,name TEXT NOT NULL,state TEXT DEFAULT '');
    CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY,uid INTEGER NOT NULL REFERENCES users(uid),
      recipient TEXT NOT NULL, stars INTEGER NOT NULL, config TEXT NOT NULL, created INTEGER NOT NULL,
      checkout TEXT, locked INTEGER, charge TEXT UNIQUE, paid INTEGER, delivered INTEGER,
      tx TEXT UNIQUE, refunded INTEGER);
    CREATE INDEX IF NOT EXISTS payment_time ON orders(paid);
    CREATE INDEX IF NOT EXISTS order_owner ON orders(uid,paid);
    """)
    with db:
        db.executemany("INSERT OR IGNORE INTO settings VALUES(?,?)", DEFAULTS.items())
    return db


def cfg(db):
    return dict(db.execute("SELECT k,v FROM settings"))


def change(db, key, raw):
    if key not in DEFAULTS:
        raise ValueError("Неизвестный параметр.")
    try:
        x = D(raw.replace(",", "."))
        if not x.is_finite() or x < 0 or x > 10**10 or x.as_tuple().exponent < -8:
            raise ValueError
        if key in ("price", "usd", "star", "gram") and x <= 0:
            raise ValueError
        if key == "price" and (int(x) != x or x > 10000):
            raise ValueError
        if key in ("exchange", "bank", "topics") and x > 100:
            raise ValueError
    except (ArithmeticError, ValueError):
        raise ValueError(
            "Введи допустимое число. Цена: целое от 1 до 10 000, проценты: от 0 до 100."
        ) from None
    db.execute(
        "UPDATE settings SET v=? WHERE k=?",
        (format(x, "f") if key != "price" else str(int(x)), key),
    )


def amount(o):
    return D(json.loads(o["config"]).get("quantity", "0.1"))


def label(o):
    return format(amount(o).normalize(), "f").replace(".", ",") + " GRAM"


def price(value, rate):
    return math.ceil(value * 10 * D(rate))


def draft(db, uid, recipient, quantity=AMOUNT):
    settings = cfg(db)
    settings["quantity"] = str(quantity)
    order = secrets.token_hex(6)
    db.execute(
        "INSERT INTO orders(id,uid,recipient,stars,config,created) VALUES(?,?,?,?,?,?)",
        (
            order,
            uid,
            recipient,
            price(quantity, settings["price"]),
            json.dumps(settings),
            now(),
        ),
    )
    return order


def get(db, oid):
    return db.execute("SELECT * FROM orders WHERE id=?", (oid,)).fetchone()


def matches(o, uid, data):
    return (
        o
        and o["uid"] == uid
        and data["currency"] == "XTR"
        and o["stars"] == data["total_amount"]
    )


def checkout(db, q):
    o = get(db, q["invoice_payload"])
    if not matches(o, q["from"]["id"], q) or o["paid"] or now() - o["created"] > 1800:
        return False
    if o["checkout"] != q["id"] and o["locked"] and now() - o["locked"] < 120:
        return False
    db.execute(
        "UPDATE orders SET checkout=?,locked=? WHERE id=?", (q["id"], now(), o["id"])
    )
    return True


def payment(db, uid, data, ts):
    o = get(db, data["invoice_payload"])
    charge = data["telegram_payment_charge_id"]
    if not matches(o, uid, data) or (o["charge"] and o["charge"] != charge):
        return "unexpected"
    if o["paid"]:
        return "duplicate"
    db.execute("UPDATE orders SET charge=?,paid=? WHERE id=?", (charge, ts, o["id"]))
    return "new"


def status(o):
    if o["refunded"]:
        return "Звёзды возвращены"
    if o["delivered"]:
        return "GRAM отправлены"
    return "Ожидает перевода" if o["paid"] else "Ожидает оплаты"


def refund(db, charge, ts):
    return db.execute(
        "UPDATE orders SET refunded=? WHERE charge=? AND refunded IS NULL", (ts, charge)
    ).rowcount


def deliver(db, oid, tx):
    changed = db.execute(
        """UPDATE orders SET delivered=?,tx=? WHERE id=? AND paid IS NOT NULL
        AND refunded IS NULL AND delivered IS NULL""",
        (now(), tx, oid),
    ).rowcount

    if changed:
        o = get(db, oid)
        if o["recipient"].startswith("@"):
            new = max(
                D(0),
                D(cfg(db)["stock"]) - amount(o) - D(json.loads(o["config"])["network"]),
            )
            db.execute("UPDATE settings SET v=? WHERE k='stock'", (str(new),))
    return changed


def amounts(stars, c):
    usd = stars * c["star"]
    uzs = usd * c["usd"]
    return [stars, uzs / c["gram"], uzs, usd]


def report(db, period, end=None):
    end = now() if end is None else end
    start = lower(period, end)
    gross, profit = [D(0)] * 4, [D(0)] * 4
    paid = refunded = 0
    for o in db.execute(
        """SELECT * FROM orders WHERE paid BETWEEN ? AND ?
                 OR refunded BETWEEN ? AND ?""",
        (start, end, start, end),
    ):
        c = {k: D(v) for k, v in json.loads(o["config"]).items()}
        stars = D(o["stars"])
        star_value = c["usd"] * c["star"]
        cost = (amount(o) + c["network"]) * c["gram"] * (1 + c["bank"] / 100)
        delta = D(0)
        if start <= o["paid"] <= end:
            paid += 1
            gross = [a + b for a, b in zip(gross, amounts(stars, c))]
            net = stars * (1 - c["topics"] / 100) * (1 - c["exchange"] / 100)
            delta += net * star_value - cost - c["extra"]
        if o["refunded"] and start <= o["refunded"] <= end:
            refunded += 1
            # Retain original nonrefundable topic fee and overhead on a refund.
            original_net = stars * (1 - c["topics"] / 100) * (1 - c["exchange"] / 100)
            delta -= (original_net + stars * c["topics"] / 100) * star_value
            if not o["delivered"]:
                delta += cost
        equivalents = [delta / star_value, delta / c["gram"], delta, delta / c["usd"]]
        profit = [a + b for a, b in zip(profit, equivalents)]
    return gross, profit, paid, refunded


def counts(db):
    users = db.execute("SELECT count(*) FROM users").fetchone()[0]
    buyers = db.execute(
        "SELECT count(DISTINCT uid) FROM orders WHERE paid IS NOT NULL"
    ).fetchone()[0]
    return users, buyers, users - buyers


def buyers_txt(db, period, end=None):
    end = now() if end is None else end
    rows = db.execute(
        """SELECT u.uid,u.name,count(*),sum(o.stars),
        sum(CASE WHEN o.refunded IS NOT NULL THEN o.stars ELSE 0 END), max(o.paid)
        FROM orders o JOIN users u USING(uid) WHERE o.paid BETWEEN ? AND ?
        GROUP BY u.uid ORDER BY max(o.paid) DESC,u.uid""",
        (lower(period, end), end),
    )
    output = io.StringIO()
    writer = csv.writer(output, delimiter="\t", lineterminator="\n")
    writer.writerow(
        [
            "Telegram ID",
            "Username",
            "Покупок",
            "Оплачено ⭐",
            "Возвращено ⭐ по этим заказам",
            "Последняя оплата (UTC+5)",
        ]
    )
    for uid, name, n, stars, back, ts in rows:
        writer.writerow([uid, ("@" + name) if name else "", n, stars, back, local(ts)])
    return output.getvalue().encode("utf-8-sig")
