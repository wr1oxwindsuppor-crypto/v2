"""Telegram Stars storefront. Start one polling worker per database."""

import logging
import os
import re
import sqlite3
import time
from pathlib import Path

import httpx
import store as st
import automation as auto
from decimal import Decimal as D
import json
import threading

LOG = logging.getLogger("gram")
BACK = [("‹ Главное меню", "home")]
TERMS = (
    "Ты покупаешь перевод GRAM на указанный Telegram @username. "
    "Заказ выполняет оператор вручную. Видимость кошелька в профиле зависит от Telegram. "
    "Перед оплатой проверь получателя. Если перевод выполнить не удастся, оператор вернёт звёзды. "
    "По оплате и возвратам пиши /paysupport."
)
USERNAME = re.compile(r"@[A-Za-z][A-Za-z0-9_]{3,31}\Z")


def keyboard(buttons):
    return {"inline_keyboard": [[dict(text=t, callback_data=d)] for t, d in buttons]}


class APIError(Exception):
    def __init__(self, code, description, delay=0):
        super().__init__(description)
        self.code, self.delay = code, delay


class Telegram:
    def __init__(self, token):
        self.client = httpx.Client(
            base_url=f"https://api.telegram.org/bot{token}/", timeout=40
        )

    def __call__(self, method, *, file=None, **data):
        if file:
            response = self.client.post(method, data=data, files={"document": file})
        else:
            response = self.client.post(method, json=data)
        try:
            result = response.json()
        except ValueError:
            raise APIError(
                response.status_code, "Некорректный ответ Telegram"
            ) from None
        if not result.get("ok"):
            raise APIError(
                result.get("error_code", 500),
                result.get("description", "Telegram API error"),
                result.get("parameters", {}).get("retry_after", 0),
            )
        return result["result"]


class Bot:
    def __init__(self, db, api, admin):
        self.db, self.api, self.admin = db, api, admin
        db.executescript("""
        CREATE TABLE IF NOT EXISTS notices(id INTEGER PRIMARY KEY, uid INTEGER, body TEXT, retry INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS exceptional(charge TEXT PRIMARY KEY,uid INTEGER,stars INTEGER, resolved INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS cursor_state(id INTEGER PRIMARY KEY, value INTEGER);
        """)
        auto.setup(db)
        self.wallet = None

    def screen(self, uid, **content):
        row = self.db.execute("SELECT mid FROM menus WHERE uid=?", (uid,)).fetchone()
        if row:
            try:
                return self.api(
                    "editMessageText", chat_id=uid, message_id=row[0], **content
                )
            except APIError as e:
                reason = str(e).lower()
                if "message is not modified" in reason:
                    return
                if e.code != 400 or not any(
                    x in reason
                    for x in (
                        "message to edit not found",
                        "message can't be edited",
                        "message_id_invalid",
                    )
                ):
                    raise
        result = self.api(
            "sendRichMessage" if "rich_message" in content else "sendMessage",
            chat_id=uid,
            **content,
        )
        if isinstance(result, dict) and result.get("message_id"):
            self.db.execute(
                "INSERT OR REPLACE INTO menus VALUES(?,?)", (uid, result["message_id"])
            )

    def say(self, uid, text, buttons=()):
        opts = {"reply_markup": keyboard(buttons or BACK)}
        return self.screen(uid, text=text, **opts)

    def notice(self, uid, body):
        self.db.execute("INSERT INTO notices(uid,body) VALUES(?,?)", (uid, body))

    def flush(self):
        for n in self.db.execute(
            "SELECT * FROM notices WHERE retry<=? ORDER BY id LIMIT 5", (st.now(),)
        ).fetchall():
            try:
                if n["uid"] == self.admin:
                    self.api("sendMessage", chat_id=n["uid"], text=n["body"])
                else:
                    self.say(
                        n["uid"], n["body"], [("Мои операции", "history:0"), *BACK]
                    )
            except APIError as e:
                if e.code not in (400, 403):
                    self.db.execute(
                        "UPDATE notices SET retry=? WHERE id=?",
                        (st.now() + max(15, e.delay), n["id"]),
                    )
                    continue
            self.db.execute("DELETE FROM notices WHERE id=?", (n["id"],))

    def state(self, uid, value):
        self.db.execute("UPDATE users SET state=? WHERE uid=?", (value, uid))

    def home(self, uid):
        self.state(uid, "")
        price = st.cfg(self.db)["price"]
        title = "✨ Окно в ваш кошелёк"
        quote = "💎 Пример · Публичная карточка кошелька"
        body = f"Выберите сумму пополнения. 0,1 GRAM за {price} Telegram Stars. 🌟"
        actions = [
            ("💎 Выбрать сумму", "buy", "success"),
            ("❓ Как это работает", "help", ""),
            ("🎁 Активировать другу", "gift", ""),
            ("⏳ Мои операции", "history:0", ""),
            ("💎 Открыть Money", "https://t.me/sendgrams", "primary"),
        ]
        rich = f"<h2>{title}</h2><blockquote>{quote}<br><b>0,10 GRAM</b></blockquote><p>{body}</p>"
        fallback = []
        for label, target, style in actions:
            link = target.startswith("https:")
            attr = (
                f'type="url" url="{target}"'
                if link
                else f'type="callback_data" data="{target}"'
            )
            color = f' style="{style}"' if style else ""
            rich += f'<tg-button-row align="left"><tg-button {attr}{color}>{label}</tg-button></tg-button-row>'
            button = {"text": label, "url" if link else "callback_data": target}
            if style:
                button["style"] = style
            fallback.append([button])
        try:
            self.screen(uid, rich_message={"html": rich}, reply_markup=keyboard([]))
        except APIError as e:
            if e.code not in (400, 404):
                raise
            self.screen(
                uid,
                parse_mode="HTML",
                text=f"<b>{title}</b>\n\n<blockquote>{quote}\n<b>0,10 GRAM</b></blockquote>\n\n{body}",
                reply_markup={"inline_keyboard": fallback},
            )

    def choose(self, uid, target):
        self.db.execute("INSERT OR REPLACE INTO selections VALUES(?,?)", (uid, target))
        self.state(uid, "")
        rate = st.cfg(self.db)["price"]
        buttons = [
            (f"{q.replace('.',',')} GRAM · {st.price(D(q),rate)} ⭐", "qty:" + q)
            for q in ("0.1", "0.5", "1")
        ]
        self.say(
            uid,
            f"💎 Для {target}\nВыбери сумму пополнения.",
            buttons + [("Другая сумма", "other"), *BACK],
        )

    def available(self, target, value, exclude=""):
        settings = st.cfg(self.db)
        manual = target.startswith("@")
        if manual:
            balance = D(settings["stock"])
        else:
            if not self.wallet:
                return None
            try:
                wallet = self.wallet.address.to_string(True, True, False, False)
                info = auto.rpc("getWalletInformation", address=wallet)
                if int(info.get("seqno") or 0) < 1:
                    return None
                balance = D(info["balance"]) / 10**9
            except (ValueError, KeyError, TypeError, ArithmeticError, httpx.HTTPError):
                return None
        fee = (
            D(settings["network"]) if manual else max(D("0.02"), D(settings["network"]))
        )
        rows = self.db.execute(
            """SELECT * FROM orders WHERE id!=? AND delivered IS NULL
            AND refunded IS NULL AND (paid IS NOT NULL OR locked>?)""",
            (exclude, st.now() - 120),
        )
        for o in rows:
            if o["recipient"].startswith("@") == manual:
                balance -= st.amount(o) + fee
        return balance >= value + fee

    def check_balance(self, uid, target, value, exclude=""):
        result = self.available(target, value, exclude)
        if result:
            return True
        text = (
            "Недостаточно GRAM на балансе сервиса."
            if result is False
            else "Сейчас не удалось проверить баланс."
        )
        self.state(uid, "")
        self.say(
            uid,
            text + " Напиши в поддержку, чтобы запросить пополнение.",
            [("Написать в поддержку", "support"), ("Другая сумма", "other"), *BACK],
        )
        return False

    def offer(self, uid, raw):
        row = self.db.execute(
            "SELECT target FROM selections WHERE uid=?", (uid,)
        ).fetchone()
        if not row:
            return self.home(uid)
        target = row[0]
        raw = raw.replace(",", ".")
        if not re.fullmatch(r"[0-9]{1,5}(?:[.][0-9]{1,9})?", raw) or D(raw) < D("0.1"):
            self.state(uid, "amount")
            return self.say(uid, "Минимум 0,1 GRAM. Введи число, например 0,35.", BACK)
        value = D(raw)
        if st.price(value, st.cfg(self.db)["price"]) > 10000:
            self.state(uid, "amount")
            return self.say(
                uid,
                "Сумма больше лимита счёта в 10 000 ⭐. Введи меньше.",
                [("Поддержка", "support"), *BACK],
            )
        if not self.check_balance(uid, target, value):
            return
        self.state(uid, "")
        oid = st.draft(self.db, uid, target, value)
        o = st.get(self.db, oid)
        terms = (
            TERMS
            if target.startswith("@")
            else "Автоперевод на личный адрес TON. Проверь адрес. Перевод необратим. Активация Money зависит от Telegram. Если перевод невозможен, оператор вернёт звёзды. Помощь /paysupport."
        )
        self.say(
            uid,
            f"💎 {st.label(o)} для {target}\nЦена {o['stars']} ⭐\n\n{terms}",
            [(f"Согласен · оплатить {o['stars']} ⭐", "invoice:" + oid), *BACK],
        )

    def panel(self, uid):
        price = st.cfg(self.db)["price"]
        total, bought, rest = st.counts(self.db)
        self.say(
            uid,
            f"Управление · {price} ⭐ за заказ\n\nПользователей: {total}\nПокупали: {bought}\nБез покупок: {rest}",
            [
                ("📊 Статистика", "stats:all"),
                ("📄 Экспорт покупателей", "exports"),
                ("📦 Оплаченные заказы", "queue:0"),
                ("⚙️ Цена и расходы", "settings"),
                ("Подключения", "connections"),
                *BACK,
            ],
        )

    def settings(self, uid):
        config = st.cfg(self.db)
        self.say(
            uid,
            "Выбери параметр. Новые значения применяются к новым заказам.",
            [(f"{label} · {config[k]}", "set:" + k) for k, label in st.NAMES.items()]
            + [("‹ Управление", "admin")],
        )

    def stats(self, uid, period):
        gross, profit, paid, refund = st.report(self.db, period)

        def fmt(v):
            return (
                f"{st.number(v[0])} ⭐   ·   {st.number(v[1],4)} GRAM\n"
                f"{st.number(v[2])} сум   ·   ${st.number(v[3],4)}"
            )

        self.say(
            uid,
            f"📊 {st.PERIODS[period][0]}\nОплат: {paid}   ·   Возвратов: {refund}\n\n"
            f"Оборот\n{fmt(gross)}\n\nРасчётный заработок\n{fmt(profit)}\n\n"
            "Курсы и затраты зафиксированы по каждому заказу.",
            [(v[0], "stats:" + k) for k, v in st.PERIODS.items()]
            + [("‹ Управление", "admin")],
        )

    def list_orders(self, uid, page, admin=False):
        where = (
            "paid IS NOT NULL AND delivered IS NULL AND refunded IS NULL"
            if admin
            else "paid IS NOT NULL AND uid=?"
        )
        args = [] if admin else [uid]
        rows = self.db.execute(
            f"SELECT * FROM orders WHERE {where} ORDER BY paid DESC,id DESC LIMIT 9 OFFSET ?",
            (*args, 8 * page),
        ).fetchall()
        prefix = "queue:" if admin else "history:"
        buttons = [
            (
                f"{st.local(o['paid'])} · {o['stars']} ⭐ · {o['recipient']}",
                "order:" + o["id"],
            )
            for o in rows[:8]
        ]
        if page:
            buttons.append(("‹ Предыдущие", prefix + str(page - 1)))
        if len(rows) > 8:
            buttons.append(("Следующие ›", prefix + str(page + 1)))
        buttons.extend([("‹ Управление", "admin")] if admin else BACK)
        title = "📦 Заказы к отправке" if admin else "⏳ Мои операции"
        self.say(uid, title if rows else title + "\nПока пусто.", buttons)

    def detail(self, uid, oid):
        o = st.get(self.db, oid)
        if not o or (uid != self.admin and o["uid"] != uid) or not o["paid"]:
            return
        msg = f"№{oid} · {st.status(o)}\nПолучатель: {o['recipient']}\nПеревод: {st.label(o)}\nОплата: {o['stars']} ⭐\n{st.local(o['paid'])} (UTC+5)"
        if o["tx"]:
            msg += "\nТранзакция: " + o["tx"]
        buttons = []
        job = self.db.execute(
            "SELECT phase FROM payouts WHERE oid=?", (oid,)
        ).fetchone()
        busy = job and job[0] in ("ready", "sending")
        if busy:
            msg += "\nАвтоперевод в обработке"
        if uid == self.admin and job and job[0] == "review":
            msg += "\nСначала сверь историю переводов по комментарию gram-" + oid
        if uid == self.admin and not o["refunded"] and not busy:
            if not o["delivered"]:
                buttons.append(("Подтвердить перевод", "done:" + oid))
            buttons.append(("Вернуть звёзды", "refund:" + oid))
        self.say(
            uid,
            msg,
            buttons + ([("‹ Управление", "admin")] if uid == self.admin else BACK),
        )

    def handle(self, update):
        if "business_connection" in update or "business_message" in update:
            return auto.business(self, update)
        q = update.get("pre_checkout_query")
        if q:
            ok = st.checkout(self.db, q)
            if ok:
                order = st.get(self.db, q["invoice_payload"])
                ok = bool(
                    self.available(order["recipient"], st.amount(order), order["id"])
                )
                if not ok:
                    self.db.execute(
                        "UPDATE orders SET locked=NULL,checkout=NULL WHERE id=?",
                        (order["id"],),
                    )
            self.api(
                "answerPreCheckoutQuery",
                pre_checkout_query_id=q["id"],
                ok=bool(ok),
                **(
                    {}
                    if ok
                    else {
                        "error_message": "Счёт недоступен или недостаточно GRAM. Обратись в /paysupport."
                    }
                ),
            )
            return
        cb = update.get("callback_query")
        m = cb.get("message", {}) if cb else update.get("message", {})
        if m.get("chat", {}).get("type") != "private":
            return
        uid = m["chat"]["id"]
        if not cb and "refunded_payment" in m:
            charge = m["refunded_payment"]["telegram_payment_charge_id"]
            if st.refund(self.db, charge, m["date"]):
                self.notice(uid, "↩️ Telegram подтвердил возврат звёзд.")
            self.db.execute(
                "UPDATE exceptional SET resolved=1 WHERE charge=?", (charge,)
            )
            return
        user = cb["from"] if cb else m.get("from", {})
        if uid != user.get("id") or user.get("is_bot"):
            return
        self.db.execute(
            """INSERT INTO users(uid,name) VALUES(?,?)
            ON CONFLICT(uid) DO UPDATE SET name=excluded.name""",
            (uid, user.get("username", "")),
        )
        if "successful_payment" in m and not cb:
            p = m["successful_payment"]
            result = st.payment(self.db, uid, p, m["date"])
            if result == "new":
                oid = p["invoice_payload"]
                o = st.get(self.db, oid)
                if self.wallet and auto.address(o["recipient"]):
                    source = self.wallet.address.to_string(True, True, False, False)
                    self.db.execute(
                        "INSERT INTO payouts VALUES(?, 'ready', NULL, ?)", (oid, source)
                    )
                self.notice(
                    uid,
                    f"⭐ Принято {o['stars']} звёзд. Заказ №{oid} для {o['recipient']} в очереди. Статус в «Мои операции».",
                )
                self.notice(
                    self.admin,
                    f"📦 Оплачен заказ №{oid}\n{st.label(o)} → {o['recipient']}\nОткрыть: /order {oid}",
                )
            if result == "unexpected":
                charge = p["telegram_payment_charge_id"]
                self.db.execute(
                    "INSERT OR IGNORE INTO exceptional(charge,uid,stars) VALUES(?,?,?)",
                    (charge, uid, p["total_amount"]),
                )
                self.notice(self.admin, "Требуется сверка платежа. Открой /exceptions.")
                self.notice(
                    uid, "Платёж получен и передан на сверку. Связь: /paysupport."
                )
            return
        if cb:
            try:
                self.api("answerCallbackQuery", callback_query_id=cb["id"])
            except APIError as e:
                if e.code != 400:
                    raise
            if m.get("message_id"):
                self.db.execute(
                    "INSERT OR REPLACE INTO menus VALUES(?,?)", (uid, m["message_id"])
                )
            self.state(uid, "")
            self.action(uid, cb.get("data", ""), user)
        else:
            old_state = self.db.execute(
                "SELECT state FROM users WHERE uid=?", (uid,)
            ).fetchone()[0]
            self.message(uid, m.get("text", ""), user)
            if (
                old_state
                and m.get("message_id")
                and "text" in m
                and not m["text"].startswith("/")
            ):
                try:
                    self.api("deleteMessage", chat_id=uid, message_id=m["message_id"])
                except (APIError, httpx.HTTPError):
                    pass

    def action(self, uid, data, user):
        key, _, arg = data.partition(":")
        if key == "home":
            self.home(uid)
        elif key == "qty" and arg in ("0.1", "0.5", "1"):
            self.offer(uid, arg)
        elif key == "other":
            self.state(uid, "amount")
            self.say(
                uid, "Сколько GRAM отправить? Введи число от 0,1. Например 0,35.", BACK
            )
        elif key == "support":
            self.state(uid, "support")
            self.say(
                uid,
                "Напиши, на какую сумму нужно пополнение. Оператор получит сообщение.",
                BACK,
            )
        elif key == "help":
            self.say(
                uid,
                "1. Выбери получателя и оплати счёт в Stars.\n2. По нику отправляет оператор, по адресу TON доступен автоперевод при подключённом кошельке.\n3. Статус и номер транзакции появятся в «Мои операции».",
                BACK,
            )
        elif key == "address" and self.wallet:
            self.state(uid, "address")
            self.say(
                uid,
                "Введи личный адрес TON (UQ или EQ) без memo. Перевод на адрес не гарантирует активацию Money. Для биржи с тегом этот способ не подходит.",
                BACK,
            )
        elif key in ("gift", "buy") and self.wallet:
            self.say(
                uid,
                "Выбери способ получения GRAM.",
                [
                    ("Автоматически на адрес TON", "address"),
                    ("Вручную по @нику", "manual_" + key),
                    *BACK,
                ],
            )
        elif key in ("gift", "buy", "manual_gift", "manual_buy"):
            key = key.removeprefix("manual_")
            if key == "buy" and user.get("username"):
                self.choose(uid, "@" + user["username"])
            else:
                self.state(uid, "target")
                self.say(
                    uid,
                    (
                        "🎁 Введи @username друга."
                        if key == "gift"
                        else "Введи @username, на который нужно отправить GRAM."
                    ),
                    BACK,
                )
        elif key == "invoice":
            o = st.get(self.db, arg)
            if not o or o["uid"] != uid or o["paid"] or st.now() - o["created"] > 1800:
                self.say(uid, "Счёт устарел. Открой новый заказ.", BACK)
                return
            if not self.check_balance(uid, o["recipient"], st.amount(o), arg):
                return
            link = self.db.execute(
                "SELECT url FROM invoice_links WHERE oid=?", (arg,)
            ).fetchone()
            if not link:
                url = self.api(
                    "createInvoiceLink",
                    title=f"Пополнение {st.label(o)}",
                    description="Перевод для " + o["recipient"],
                    payload=arg,
                    currency="XTR",
                    provider_token="",
                    prices=[{"label": st.label(o), "amount": o["stars"]}],
                )
                self.db.execute("INSERT INTO invoice_links VALUES(?,?)", (arg, url))
            else:
                url = link[0]
            self.screen(
                uid,
                text=f"💎 {st.label(o)} для {o['recipient']}\nСчёт №{arg}",
                reply_markup={
                    "inline_keyboard": [
                        [
                            {
                                "text": f"Оплатить {o['stars']} ⭐",
                                "url": url,
                                "style": "success",
                            }
                        ],
                        [{"text": "Мои операции", "callback_data": "history:0"}],
                        [{"text": "‹ Главное меню", "callback_data": "home"}],
                    ]
                },
            )
        elif key == "history" and arg.isascii() and arg.isdigit():
            self.list_orders(uid, int(arg[:8]))
        elif key == "order":
            self.detail(uid, arg)
        elif uid == self.admin:
            self.admin_action(uid, key, arg)

    def admin_action(self, uid, key, arg):
        if key == "admin":
            self.state(uid, "")
            self.panel(uid)
        elif key == "connections":
            active = self.db.execute(
                "SELECT enabled FROM business WHERE owner=?", (uid,)
            ).fetchone()
            state = (
                "подключён"
                if active and active[0]
                else "нужно подключение с правом ответа"
            )
            wallet = (
                self.wallet.address.to_string(True, True, False, False)
                if self.wallet
                else "отключён"
            )
            self.say(
                uid,
                f"Telegram Business · {state}\nДобавь этого бота в настройках чат-ботов своего аккаунта. Автоответы на «цена» и «статус».\n\nАвтовыплаты V4R2 · {wallet}\nНастройка через переменные сервера. Секреты в чат не отправляй.",
                [("Обновить", "connections"), ("‹ Управление", "admin")],
            )
        elif key == "stats" and arg in st.PERIODS:
            self.stats(uid, arg)
        elif key == "exports":
            self.say(
                uid,
                "Покупатели за период · TXT",
                [(v[0], "export:" + k) for k, v in st.PERIODS.items()]
                + [("‹ Управление", "admin")],
            )
        elif key == "export" and arg in st.PERIODS:
            blob = st.buyers_txt(self.db, arg)
            self.api(
                "sendDocument",
                chat_id=uid,
                caption="Покупатели · " + st.PERIODS[arg][0],
                protect_content="true",
                file=(f"buyers-{arg}.txt", blob, "text/plain; charset=utf-8"),
            )
        elif key == "settings":
            self.settings(uid)
        elif key == "set" and arg in st.NAMES:
            self.state(uid, "set:" + arg)
            self.say(
                uid, "Введи новое значение: " + st.NAMES[arg], [("Отмена", "admin")]
            )
        elif key == "queue" and arg.isascii() and arg.isdigit():
            self.list_orders(uid, int(arg[:8]), True)
        elif key in ("done", "refund", "confirm"):
            o = st.get(self.db, arg)
            if self.db.execute(
                "SELECT 1 FROM payouts WHERE oid=? AND phase IN ('ready','sending')",
                (arg,),
            ).fetchone():
                return self.detail(uid, arg)
            if not o or not o["paid"] or o["refunded"]:
                self.say(uid, "Нет активного платежа.", [("‹ Управление", "admin")])
            elif key == "done" and not o["delivered"]:
                self.state(uid, "tx:" + arg)
                self.say(
                    uid,
                    f"После отправки {st.label(o)} для {o['recipient']} введи хеш транзакции (64 hex-символа).",
                    [("Отмена", "admin")],
                )
            elif key == "refund":
                self.say(
                    uid,
                    f"Вернуть {o['stars']} ⭐ по заказу №{arg}?\n{st.status(o)}",
                    [("Да, вернуть", "confirm:" + arg), ("Отмена", "admin")],
                )
            elif key == "confirm":
                self.reverse(uid, o["uid"], o["charge"])

    def reverse(self, admin, buyer, charge):
        try:
            self.api(
                "refundStarPayment", user_id=buyer, telegram_payment_charge_id=charge
            )
        except APIError as e:
            if "CHARGE_ALREADY_REFUNDED" not in str(e):
                self.say(
                    admin,
                    "Telegram не подтвердил возврат. Проверь историю и повтори при необходимости.",
                )
                return
        st.refund(self.db, charge, st.now())
        self.db.execute("UPDATE exceptional SET resolved=1 WHERE charge=?", (charge,))
        self.notice(buyer, "↩️ Звёзды за заказ возвращены.")
        self.say(admin, "Возврат подтверждён.", [("‹ Управление", "admin")])

    def message(self, uid, text, user):
        text = text.strip()
        command, _, arg = text.partition(" ")
        command = command.split("@")[0].lower()
        if command in ("/start", "/cancel"):
            self.home(uid)
            return
        if command in ("/help", "/terms"):
            self.say(uid, TERMS, BACK)
            return
        if command in ("/support", "/paysupport"):
            self.state(uid, "support")
            self.say(
                uid,
                "Напиши вопрос одним сообщением. Добавь номер заказа, если он есть.",
                BACK,
            )
            return
        if command == "/admin" and uid == self.admin:
            self.admin_action(uid, "admin", "")
            return
        if command == "/order" and uid == self.admin:
            self.detail(uid, arg.strip())
            return
        if command == "/exceptions" and uid == self.admin:
            rows = self.db.execute(
                "SELECT rowid,* FROM exceptional WHERE resolved=0 LIMIT 20"
            ).fetchall()
            self.say(
                uid,
                (
                    "Платежи на сверке:\n"
                    + "\n".join(
                        f"№{r['rowid']} · ID {r['uid']} · {r['stars']} ⭐\n/return {r['rowid']}"
                        for r in rows
                    )
                    if rows
                    else "Платежей на сверке нет."
                ),
            )
            return
        if command == "/return" and uid == self.admin and arg.isdecimal():
            r = self.db.execute(
                "SELECT * FROM exceptional WHERE rowid=? AND resolved=0", (arg,)
            ).fetchone()
            if r:
                self.reverse(uid, r["uid"], r["charge"])
            return
        if command == "/reply" and uid == self.admin:
            target, _, body = arg.partition(" ")
            if (
                target.isdecimal()
                and body
                and self.db.execute(
                    "SELECT 1 FROM users WHERE uid=?", (target,)
                ).fetchone()
            ):
                self.notice(int(target), "Ответ поддержки:\n" + body[:3800])
                self.say(uid, "Ответ в очереди на отправку.")
            return
        state = self.db.execute(
            "SELECT state FROM users WHERE uid=?", (uid,)
        ).fetchone()[0]
        mode, _, key = state.partition(":")
        if mode == "amount":
            return self.offer(uid, text)
        if mode == "address" and self.wallet:
            target = auto.address(text)
            if not target or target == self.wallet.address.to_string(
                True, True, False, False
            ):
                return self.say(
                    uid, "Проверь адрес получателя в основной сети TON.", BACK
                )
            self.choose(uid, target)
        elif mode == "target":
            if USERNAME.fullmatch(text):
                self.choose(uid, text)
            else:
                self.say(uid, "Введи Telegram-ник в формате @username.", BACK)
        elif mode == "support" and text:
            self.notice(
                self.admin, f"Поддержка · ID {uid}\n{text[:3600]}\n\n/reply {uid} текст"
            )
            self.state(uid, "")
            self.say(uid, "Вопрос передан оператору.", BACK)
        elif mode == "set" and uid == self.admin:
            try:
                st.change(self.db, key, text)
            except ValueError as e:
                self.say(uid, str(e), [("Отмена", "admin")])
                return
            self.state(uid, "")
            self.settings(uid)
        elif mode == "tx" and uid == self.admin:
            if not re.fullmatch(r"[a-fA-F0-9]{64}", text):
                self.say(uid, "Нужен хеш из 64 hex-символов. Попробуй ещё раз.")
                return
            try:
                done = st.deliver(self.db, key, text.lower())
            except sqlite3.IntegrityError:
                self.say(uid, "Этот хеш уже указан у другого заказа.")
                return
            self.state(uid, "")
            if done:
                o = st.get(self.db, key)
                self.notice(
                    o["uid"],
                    f"💎 Перевод {st.label(o)} для {o['recipient']} отмечен оператором как отправленный.\nТранзакция: {text.lower()}",
                )
            self.detail(uid, key)
        else:
            self.home(uid)


def run():
    token = os.getenv("BOT_TOKEN", "").strip()
    raw = os.getenv("ADMIN_ID", "").strip()
    if not token or not raw.isdecimal() or int(raw) <= 0:
        raise SystemExit("Задай BOT_TOKEN и числовой ADMIN_ID.")
    path = Path(os.getenv("DB_PATH", "data/gram.sqlite3"))
    path.parent.mkdir(parents=True, exist_ok=True)
    db = st.connect(path)
    api = Telegram(token)
    bot = Bot(db, api, int(raw))
    bot.wallet = auto.load_wallet()
    if bot.wallet:
        threading.Thread(
            target=auto.worker, args=(path, bot.wallet, bot.admin), daemon=True
        ).start()
    while True:
        try:
            row = db.execute("SELECT value FROM cursor_state WHERE id=1").fetchone()
            with db:
                bot.flush()
            updates = api(
                "getUpdates",
                offset=row[0] if row else 0,
                timeout=10,
                allowed_updates=[
                    "message",
                    "callback_query",
                    "pre_checkout_query",
                    "business_connection",
                    "business_message",
                ],
            )
            for u in updates:
                with db:
                    try:
                        bot.handle(u)
                    except APIError as e:
                        if e.code not in (400, 403):
                            raise
                        LOG.warning(
                            "Telegram rejected response to update %d (%d): %s",
                            u["update_id"],
                            e.code,
                            e,
                        )
                    db.execute(
                        "INSERT OR REPLACE INTO cursor_state VALUES(1,?)",
                        (u["update_id"] + 1,),
                    )
        except (httpx.RequestError, APIError) as e:
            LOG.warning("Telegram connection: %s", type(e).__name__)
            time.sleep(max(2, getattr(e, "delay", 0)))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    run()
