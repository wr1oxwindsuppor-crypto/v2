import base64
from unittest.mock import patch
import automation as auto
import store
import test_bot
import unittest
import bot


class Updates(unittest.TestCase):
    setUp = test_bot.Flow.setUp
    cb = test_bot.Flow.cb
    msg = test_bot.Flow.msg
    invoice = test_bot.Flow.invoice

    def test_edit_and_restart(self):
        def api(method, **args):
            self.api(method, **args)
            return {"message_id": 42}

        self.shop.api = api
        self.msg(1, "/start")
        self.shop = bot.Bot(self.db, api, 99)
        for action in ("help", "home", "buy", "other"):
            self.cb(1, action)
        self.msg(1, "0,351")
        self.assertIn("88 ⭐", self.api.last("editMessageText")["text"])
        self.assertEqual(
            [x for x, y in self.api.calls if x.startswith("send")], ["sendRichMessage"]
        )
        self.assertEqual(self.api.last("editMessageText")["message_id"], 42)

    def test_balance(self):
        store.change(self.db, "stock", "0.5")
        self.cb(1, "buy")
        self.cb(1, "qty:1")
        self.assertIn("Недостаточно", self.api.last("sendMessage")["text"])
        self.cb(1, "support")
        self.msg(1, "Нужно 1 GRAM")
        self.shop.flush()
        self.assertTrue(
            any("Нужно 1 GRAM" in data.get("text", "") for _, data in self.api.calls)
        )
        self.cb(1, "qty:0.5")
        self.assertIn("125 ⭐", self.api.last("sendMessage")["text"])
        self.cb(1, "other")
        self.msg(1, "-9")
        self.assertIn("Минимум", self.api.last("sendMessage")["text"])

    def test_reservation(self):
        store.change(self.db, "stock", "0.1")
        a = self.invoice()
        b = self.invoice()
        for q, expected in [(a, True), (b, False)]:
            self.shop.handle(
                {
                    "pre_checkout_query": dict(
                        q, id=q["invoice_payload"], **{"from": {"id": 1}}
                    )
                }
            )
            self.assertEqual(self.api.last("answerPreCheckoutQuery")["ok"], expected)

    def test_business(self):
        self.shop.handle(
            {
                "business_connection": {
                    "id": "owner",
                    "user": {"id": 99},
                    "rights": {"can_reply": True},
                    "is_enabled": True,
                }
            }
        )
        msg = {
            "business_connection_id": "owner",
            "chat": {"type": "private", "id": 1},
            "from": {"id": 1},
            "text": "цена",
        }
        self.shop.handle({"business_message": msg})
        self.assertIn("25", self.api.last("sendMessage")["text"])
        msg["business_connection_id"] = "stranger"
        self.shop.handle({"business_message": msg})
        self.assertEqual(len(self.api.calls), 1)

    def test_signed_but_uncertain(self):
        wallet = auto.Wallets.create(auto.WalletVersionEnum.v4r2, 0)[3]
        self.shop.wallet = wallet
        target = auto.Address("0:" + "23" * 32).to_string(True, True, False, False)
        self.cb(1, "address")
        self.msg(1, target)
        info = dict(seqno=2, balance="5000000000")
        with patch("automation.rpc", return_value=info):
            self.cb(1, "qty:1")
        oid = self.db.execute("SELECT id FROM orders").fetchone()[0]
        payment = dict(
            total_amount=250,
            currency="XTR",
            invoice_payload=oid,
            telegram_payment_charge_id="test",
        )
        self.msg(1, successful_payment=payment)
        self.msg(1, successful_payment=payment)
        with patch("automation.rpc", side_effect=[info, TimeoutError()]) as call:
            with self.assertRaises(TimeoutError):
                auto.tick(self.db, wallet, 99)
            self.assertEqual(call.call_args.args[0], "sendBoc")
        tx = {
            "transaction_id": {"hash": base64.b64encode(bytes(32)).decode()},
            "out_msgs": [
                {"value": "1000000000", "destination": target, "message": "gram-" + oid}
            ],
        }
        with patch("automation.rpc", return_value=[tx]) as lookup:
            auto.tick(self.db, wallet, 99)
            auto.tick(self.db, wallet, 99)
            self.assertEqual(lookup.call_count, 1)
            self.assertEqual(lookup.call_args.args[0], "getTransactions")
        self.assertEqual(store.get(self.db, oid)["tx"], "00" * 32)
