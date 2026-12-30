import unittest
from unittest.mock import patch
from decimal import Decimal
import tempfile
from pathlib import Path

import bot
import store


class FakeAPI:
    def __init__(self):
        self.calls = []

    def __call__(self, method, **data):
        self.calls.append((method, data))
        return "https://t.me/$test" if method == "createInvoiceLink" else True

    def last(self, method):
        return next(data for name, data in reversed(self.calls) if name == method)


class Flow(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "db.sqlite3"
        self.db = store.connect(self.path)
        self.addCleanup(self.db.close)
        self.api = FakeAPI()
        self.shop = bot.Bot(self.db, self.api, 99)
        store.change(self.db, "stock", "10")
        self.db.commit()
        self.clock = patch("store.now", return_value=10000000)
        self.clock.start()
        self.addCleanup(self.clock.stop)

    def msg(self, uid, text="", **fields):
        msg = {
            "chat": {"id": uid, "type": "private"},
            "from": {"id": uid, "username": "buyer_" + str(uid)},
            "text": text,
            "date": store.now(),
            **fields,
        }
        with self.db:
            self.shop.handle({"message": msg})

    def cb(self, uid, data):
        with self.db:
            self.shop.handle(
                {
                    "callback_query": {
                        "id": "cb",
                        "data": data,
                        "from": {"id": uid, "username": "buyer_" + str(uid)},
                        "message": {"chat": {"id": uid, "type": "private"}},
                    }
                }
            )

    def invoice(self):
        self.cb(1, "buy")
        self.cb(1, "qty:0.1")
        offer = self.api.last("sendMessage")["reply_markup"]["inline_keyboard"][0][0][
            "callback_data"
        ]
        self.cb(1, offer)
        invoice = self.api.last("createInvoiceLink")
        return {
            "invoice_payload": invoice["payload"],
            "currency": invoice["currency"],
            "total_amount": invoice["prices"][0]["amount"],
            "telegram_payment_charge_id": "charge-" + invoice["payload"],
        }

    def test_checkout_price_lock_and_replay(self):
        p = self.invoice()
        self.cb(99, "set:price")
        self.msg(99, "35")
        self.assertEqual(store.cfg(self.db)["price"], "35")
        q = dict(p, id="q1", **{"from": {"id": 1}})
        self.shop.handle({"pre_checkout_query": q})
        self.assertTrue(self.api.last("answerPreCheckoutQuery")["ok"])
        self.shop.handle({"pre_checkout_query": dict(q, id="q2")})
        self.assertFalse(self.api.last("answerPreCheckoutQuery")["ok"])
        for _ in range(2):
            self.msg(1, successful_payment=p)
        self.assertEqual(store.report(self.db, "all")[2], 1)
        self.assertEqual(self.invoice()["total_amount"], 35)
        self.assertEqual(store.counts(self.db), (2, 1, 1))
        self.cb(99, "stats:day")
        self.assertIn("3 017,94", self.api.last("sendMessage")["text"])

    def test_recipient_and_permissions(self):
        self.msg(1, "/start")
        self.assertIn(
            "Выбрать сумму", self.api.last("sendRichMessage")["rich_message"]["html"]
        )
        self.cb(1, "gift")
        self.msg(1, "bad")
        self.assertIn("@username", self.api.last("sendMessage")["text"])
        self.msg(1, "@friendname")
        self.assertIn("@friendname", self.api.last("sendMessage")["text"])
        self.cb(1, "export:all")
        self.assertFalse(any(name == "sendDocument" for name, _ in self.api.calls))
        self.cb(1, "set:price")
        self.msg(1, "9")
        self.assertEqual(store.cfg(self.db)["price"], "25")

    def test_delivery_then_refund_in_next_period(self):
        p = self.invoice()
        self.msg(1, successful_payment=p)
        oid = p["invoice_payload"]
        self.cb(99, "done:" + oid)
        self.msg(99, "a" * 64)
        self.cb(99, "done:" + oid)
        ts = store.now() + 90000
        with patch("store.now", return_value=ts):
            self.cb(99, "confirm:" + oid)
            self.msg(1, refunded_payment=p)
            gross, profit, paid, ref = store.report(self.db, "day")
            self.assertEqual((gross[0], profit[0], paid, ref), (0, -25, 0, 1))
            self.assertEqual(
                store.report(self.db, "all")[1][2].quantize(Decimal(".001")),
                Decimal("-980.104"),
            )
            self.assertEqual(store.get(self.db, oid)["tx"], "a" * 64)
            self.assertEqual(store.buyers_txt(self.db, "day").count(b"\n"), 1)
            self.cb(99, "export:all")
            self.assertIn(b"@buyer_1", self.api.last("sendDocument")["file"][1])

    def test_refund_before_delivery_fee(self):
        store.change(self.db, "topics", "15")
        p = self.invoice()
        self.msg(1, successful_payment=p)
        self.cb(99, "confirm:" + p["invoice_payload"])
        self.assertEqual(store.report(self.db, "hour")[1][0], Decimal("-3.75"))
        self.assertEqual(store.deliver(self.db, p["invoice_payload"], "a" * 64), 0)

    def test_wrong_payer_and_unexpected_payment(self):
        p = self.invoice()
        self.shop.handle({"pre_checkout_query": dict(p, id="q", **{"from": {"id": 2}})})
        self.assertFalse(self.api.last("answerPreCheckoutQuery")["ok"])
        self.msg(2, successful_payment=p)
        self.assertEqual(store.report(self.db, "all")[2], 0)
        self.msg(99, "/exceptions")
        self.assertIn("/return 1", self.api.last("sendMessage")["text"])
        self.msg(99, "/return 1")
        self.assertEqual(self.api.last("refundStarPayment")["user_id"], 2)

    def test_export_unique_and_restart(self):
        for _ in range(2):
            self.msg(1, successful_payment=self.invoice())
        another = store.connect(self.path)
        try:
            self.assertEqual(store.counts(another), (1, 1, 0))
            for period in store.PERIODS:
                self.assertIn("\t2\t50\t", store.buyers_txt(another, period).decode())
        finally:
            another.close()

    def test_cutoff_and_rate_snapshot(self):
        p = self.invoice()
        self.msg(1, successful_payment=p)
        store.change(self.db, "usd", "6000")
        for name, (_, seconds) in store.PERIODS.items():
            if seconds:
                self.assertEqual(
                    store.report(self.db, name, store.now() + seconds)[2], 1
                )
                self.assertEqual(
                    store.report(self.db, name, store.now() + seconds + 1)[2], 0
                )
        self.assertEqual(store.report(self.db, "all")[0][2], Decimal("3998.03950"))

    def test_fallback_and_support(self):
        def api(method, **params):
            if method == "sendRichMessage":
                raise bot.APIError(400, "unsupported")
            return self.api(method, **params)

        self.shop.api = api
        self.msg(1, "/start")
        self.assertEqual(
            len(self.api.last("sendMessage")["reply_markup"]["inline_keyboard"]), 5
        )
        self.msg(1, "/paysupport")
        self.msg(1, "Где мой заказ?")
        self.msg(99, "/reply 1 Проверим")
        self.shop.flush()
        self.assertEqual(self.api.last("sendMessage")["chat_id"], 1)

    def test_no_second_delivery_or_invalid_setting(self):
        p = self.invoice()
        self.msg(1, successful_payment=p)
        self.assertEqual(store.deliver(self.db, p["invoice_payload"], "b" * 64), 1)
        self.assertEqual(store.deliver(self.db, p["invoice_payload"], "c" * 64), 0)
        for raw in ("0", "1.3", "NaN", "-1", "10001"):
            with self.assertRaises(ValueError):
                store.change(self.db, "price", raw)


if __name__ == "__main__":
    unittest.main()
