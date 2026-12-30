"""Business replies and a serial payout worker for a dedicated V4R2 TON account."""

import base64
import os
import re

import time
import logging
import httpx
from tonsdk.utils import Address
from tonsdk.contract.wallet import Wallets, WalletVersionEnum
import store as st


def setup(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS selections(uid INTEGER PRIMARY KEY, target TEXT);
    CREATE TABLE IF NOT EXISTS menus(uid INTEGER PRIMARY KEY,mid INTEGER NOT NULL);
    CREATE TABLE IF NOT EXISTS business(owner INTEGER PRIMARY KEY,connection TEXT,enabled INTEGER);
    CREATE TABLE IF NOT EXISTS payouts(oid TEXT PRIMARY KEY,phase TEXT,started INTEGER,source TEXT);
    CREATE TABLE IF NOT EXISTS invoice_links(oid TEXT PRIMARY KEY,url TEXT);
    """)


def address(text):
    if not re.fullmatch(r"(EQ|UQ)[A-Za-z0-9_-]{46}", text):
        return None
    try:
        a = Address(text)
        if a.is_test_only or a.wc != 0 or not any(a.hash_part):
            return None
        return a.to_string(True, True, False, False)
    except Exception:
        return None


def business(bot, update):
    db = bot.db
    conn = update.get("business_connection")
    if conn:
        if conn["user"]["id"] == bot.admin:
            enabled = conn["is_enabled"] and (conn.get("rights") or {}).get(
                "can_reply", False
            )
            db.execute(
                "INSERT OR REPLACE INTO business VALUES(?,?,?)",
                (bot.admin, conn["id"], enabled),
            )
        return
    m = update["business_message"]
    uid = m["chat"]["id"]
    if (
        m["chat"]["type"] != "private"
        or m.get("from", {}).get("id") != uid
        or uid == bot.admin
        or m.get("sender_business_bot")
    ):
        return
    cid = m["business_connection_id"]
    if not db.execute(
        "SELECT 1 FROM business WHERE owner=? AND enabled AND connection=?",
        (bot.admin, cid),
    ).fetchone():
        return
    query = m.get("text", "").strip().lower()
    if query in ("цена", "/price", "сколько стоит?"):
        answer = f"Первое пополнение 0,10 GRAM стоит {st.cfg(db)['price']} ⭐. Заказ в @GramWalletAct_bot."
    elif query in ("статус", "/status", "мой заказ"):
        o = db.execute(
            "SELECT * FROM orders WHERE uid=? AND paid IS NOT NULL ORDER BY paid DESC LIMIT 1",
            (uid,),
        ).fetchone()
        answer = (
            f"Заказ №{o['id']} · {st.status(o)}"
            if o
            else "У тебя пока нет оплаченных заказов."
        )
    else:
        return
    bot.api("sendMessage", business_connection_id=cid, chat_id=uid, text=answer)


def load_wallet():
    words = os.getenv("PAYOUT_WORDS", "").split()
    if not words:
        return None
    try:
        wallet = Wallets.from_mnemonics(words, WalletVersionEnum.v4r2, 0)[3]
        if wallet.address.to_string(True, True, False, False) != address(
            os.getenv("PAYOUT_ADDRESS", "")
        ):
            raise ValueError
        return wallet
    except Exception:
        raise SystemExit(
            "Проверь настройки отдельного кошелька V4R2 и его адрес."
        ) from None


def rpc(method, **data):
    headers = (
        {"X-API-Key": os.environ["TONCENTER_KEY"]} if os.getenv("TONCENTER_KEY") else {}
    )
    response = httpx.post(
        "https://toncenter.com/api/v2/" + method, json=data, headers=headers, timeout=3
    )
    response.raise_for_status()
    result = response.json()
    if not result.get("ok"):
        raise ValueError("TON Center")
    return result["result"]


def find_tx(source, target, oid, nano):
    for row in rpc("getTransactions", address=source, limit=64):
        for msg in row.get("out_msgs", []):
            if msg.get("message") != "gram-" + oid or int(msg["value"]) != nano:
                continue
            if Address(msg["destination"]).to_string(False) != Address(
                target
            ).to_string(False):
                continue
            tx = base64.b64decode(row["transaction_id"]["hash"])
            if len(tx) == 32:
                return tx.hex()


def tick(db, wallet, admin):
    job = db.execute(
        """SELECT p.*,o.uid,o.recipient,o.refunded,o.delivered FROM payouts p
        JOIN orders o ON p.oid=o.id WHERE p.phase IN ('sending','ready')
        ORDER BY p.phase DESC,o.paid LIMIT 1"""
    ).fetchone()
    if not job:
        return
    oid = job["oid"]
    order = st.get(db, oid)
    nano = int(st.amount(order) * 10**9)

    def notify(uid, text):
        db.execute("INSERT INTO notices(uid,body) VALUES(?,?)", (uid, text))

    if job["phase"] == "sending":
        tx = find_tx(job["source"], job["recipient"], oid, nano)
        if tx:
            with db:
                db.execute(
                    "UPDATE orders SET delivered=?,tx=? WHERE id=?", (st.now(), tx, oid)
                )
                db.execute("UPDATE payouts SET phase='done' WHERE oid=?", (oid,))
                notify(
                    job["uid"],
                    f"Заказ №{oid}. Отправлено {st.label(order)}. Хеш отправки: {tx}",
                )
                notify(admin, f"Автоперевод №{oid} отправлен. {tx}")
        elif st.now() - job["started"] > 240:
            with db:
                db.execute("UPDATE payouts SET phase='review' WHERE oid=?", (oid,))
                notify(
                    admin,
                    f"Сверь №{oid} с историей кошелька. Автоповтора не будет. /order {oid}",
                )
        return
    source = wallet.address.to_string(True, True, False, False)
    if job["refunded"] or job["delivered"] or job["source"] != source:
        with db:
            db.execute("UPDATE payouts SET phase='review' WHERE oid=?", (oid,))
        return
    info = rpc("getWalletInformation", address=source)
    seq = int(info.get("seqno") or 0)
    if seq < 1 or int(info["balance"]) < nano + 20000000:
        with db:
            db.execute("UPDATE payouts SET phase='review' WHERE oid=?", (oid,))
            notify(
                admin, f"Проверь баланс и активацию V4R2. Ручная обработка /order {oid}"
            )
        return
    transfer = wallet.create_transfer_message(
        job["recipient"], nano, seq, payload="gram-" + oid
    )
    boc = base64.b64encode(transfer["message"].to_boc(False)).decode()
    # Commit the claim before broadcasting. An ambiguous response only permits lookup.
    with db:
        claim = db.execute(
            """UPDATE payouts SET phase='sending',started=? WHERE oid=? AND phase='ready'
          AND EXISTS(SELECT 1 FROM orders WHERE id=? AND refunded IS NULL AND delivered IS NULL)""",
            (st.now(), oid, oid),
        )
    if claim.rowcount:
        rpc("sendBoc", boc=boc)


def worker(path, wallet, admin):
    db = st.connect(path)
    failures = 0
    while True:
        try:
            tick(db, wallet, admin)
            failures = 0
        except Exception as exc:
            logging.warning("Payout check: %s", type(exc).__name__)
            failures += 1
            if failures == 3:
                with db:
                    db.execute(
                        "INSERT INTO notices(uid,body) VALUES(?,?)",
                        (admin, "Проверь связь с TON Center. Очередь сохранена."),
                    )
        time.sleep(4)
