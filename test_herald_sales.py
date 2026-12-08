import json
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import herald
import herald_sales as sales
import herald_sales_sync as sync


class RavenSalesTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.catalog = Path(tmp.name) / "catalog.json"
        self.product = {
            "paid_bot": "Ravens_robot", "free_bot": "JarvisVPN_Robot", "channel": "RavensVPN",
            "checked_at": datetime.now(timezone.utc).isoformat(), "buy_enabled": True,
            "trial": {"gb": 1, "hours": 3},
            "plans": [{"gb": 30, "days": 30, "toman": 129000}, {"gb": 200, "days": 30, "toman": 169000}],
        }
        self.write_catalog()
        env = patch.dict(os.environ, {"HERALD_VPN_CATALOG": str(self.catalog)})
        env.start()
        self.addCleanup(env.stop)
        self.store = herald.Store(":memory:")
        self.addCleanup(self.store.close)
        cfg = herald.Config()
        cfg.admin_ids = [10]
        cfg.control_chat_id = 10
        settings = herald.Settings(self.store, cfg)
        await settings.load()
        await settings.set("lead_ai", 1)
        await settings.set("lead_ai_auto", 1)
        self.bot = AsyncMock()
        self.bot.send_message.return_value = SimpleNamespace(message_id=300)
        self.mgr = herald.Accounts(self.store, cfg, settings)
        self.mgr.send_reply = AsyncMock(return_value=None)
        self.control = herald.Control(self.bot, self.store, cfg, self.mgr)

    def write_catalog(self):
        self.catalog.write_text(json.dumps(self.product), encoding="utf-8")

    async def group_review(self, incoming, message_id=1):
        await self.store.queue_lead_v2(
            group_id=-1000, msg_id=message_id, account_id=1, sender_id=200 + message_id,
            sender_name="test", sender_username=None, group_title="test", msg_link="https://t.me/example/1",
            body=incoming, category="purchase", score=90,
        )
        await self.store.update_lead(-1000, message_id, report_msg_id=100 + message_id)
        await self.store.mark_lead_reported(-1000, message_id, queue_ai=True)
        row, = await self.store.q("SELECT * FROM ai_reply_reviews WHERE message_id=?", (message_id,))
        await self.control.make_queued_ai_review(row)
        row, = await self.store.q("SELECT * FROM ai_reply_reviews WHERE id=?", (row["id"],))
        return row

    def mock_chat_completion(self, result):
        ai = self.control.lead_ai
        ai._connection = AsyncMock(return_value=("local-test", "test-80b", ""))
        return patch.object(ai, "_completion", return_value=result)

    async def test_off_topic_reactions_and_unrelated_purchase_do_not_get_drafts(self):
        for i, message in enumerate(("🤣🤣 چه طبیعی جواب میده", "تو براش بگیر ببین چی میگه", "قیمت آیفون چنده؟"), 1):
            result = await self.group_review(message, i)
            self.assertEqual(result["state"], "obsolete")
        self.bot.send_message.assert_not_awaited()

    async def test_proxy_goes_to_jarvis_and_vpn_or_free_configuration_goes_to_raven(self):
        for index, (question, handle, topic) in enumerate((
            ("پروکسی تلگرام دارین؟", "JarvisVPN_Robot", "proxy"),
            ("فیلترشکن می‌خوام", "Ravens_robot", "interest"),
            ("کانفیگ رایگان دارین؟", "Ravens_robot", "trial"),
        ), 1):
            with self.mock_chat_completion('{"choice": 1}'):
                result = await self.group_review(question, index)
            self.assertEqual(result["sales_topic"], topic)
            self.assertEqual(result["state"], "ready")
            self.assertIn(handle, result["draft"])

    async def test_short_proxy_request_reaches_herald_radar(self):
        poster = herald.Poster(AsyncMock(), self.store, self.control.cfg, self.control.st, account_id=1)
        sender = AsyncMock(return_value=SimpleNamespace(bot=False, first_name="مشتری", last_name=""))
        await poster._radar(-1000, SimpleNamespace(id=1, sender_id=51, message="پروکسی لطفا"), sender)
        lead = await self.store.lead(-1000, 1)
        self.assertIsNotNone(lead)
        self.assertEqual(lead["category"], "proxy")

    async def approve(self, row):
        cb = SimpleNamespace(
            data=f"ar:send:{row['id']}", from_user=SimpleNamespace(id=10, first_name="owner", last_name=""),
            message=SimpleNamespace(chat=SimpleNamespace(id=10, type="private"), message_id=300), answer=AsyncMock(),
        )
        await self.control.feed_callback(cb)
        saved, = await self.store.q("SELECT * FROM ai_reply_reviews WHERE id=?", (row["id"],))
        return saved

    async def test_six_group_replies_only_follow_the_same_buyer_and_require_approval(self):
        self.store.vpn_ok.add(-1000)
        poster = herald.Poster(AsyncMock(), self.store, self.control.cfg, self.control.st, account_id=1)

        async def send(lead, body, mode, *, plain, delivery_ids):
            self.assertEqual((lead["group_id"], lead["sender_id"], mode, plain), (-1000, 201, "g", True))
            delivery_ids.append(1000 + lead["msg_id"])

        self.mgr.send_reply.side_effect = send
        with self.mock_chat_completion('{"choice": 1}'):
            row = await self.group_review("کانفیگ VPN می‌خوام", 1)
            self.mgr.send_reply.assert_not_awaited()
            root = row["id"]
            row = await self.approve(row)
            self.assertEqual(row["outgoing_msg_id"], 1001)

            for other, message in ((999, "قیمت؟"), (201, "قیمت هندونه چنده؟")):
                await poster._radar(-1000, SimpleNamespace(id=2, sender_id=other, message=message,
                                    reply_to=SimpleNamespace(reply_to_msg_id=1001)), None)
            self.assertEqual(len(await self.store.q("SELECT id FROM ai_reply_reviews")), 1)

            for seq, question in enumerate(("اندروید", "قیمت ۳۰ گیگ؟", "گرونه", "تست دارین؟", "از کجا بخرم؟"), 2):
                await poster._radar(-1000, SimpleNamespace(id=seq, sender_id=201, message=question,
                                    reply_to=SimpleNamespace(reply_to_msg_id=row["outgoing_msg_id"])), None)
                candidates = await self.store.q("SELECT * FROM ai_reply_reviews WHERE message_id=?", (seq,))
                self.assertEqual(len(candidates), 1, question)
                candidate = candidates[0]
                self.assertEqual(candidate["conversation_id"], root)
                await self.control.make_queued_ai_review(candidate)
                row, = await self.store.q("SELECT * FROM ai_reply_reviews WHERE id=?", (candidate["id"],))
                self.assertEqual(row["state"], "ready", question)
                self.assertEqual(self.mgr.send_reply.await_count, seq - 1)
                if seq == 3:
                    self.assertIn("۱۲۹٬۰۰۰ تومان", row["draft"])
                row = await self.approve(row)
                self.assertEqual(row["state"], "sent")

            await poster._radar(-1000, SimpleNamespace(id=7, sender_id=201, message="قیمتش رو بفرست",
                                reply_to=SimpleNamespace(reply_to_msg_id=row["outgoing_msg_id"])), None)
            self.assertEqual(self.mgr.send_reply.await_count, 6)
            self.assertEqual(len(await self.store.q("SELECT id FROM ai_reply_reviews")), 6)

    async def test_dm_continues_the_same_sale_but_ignores_greetings_and_new_unrelated_topics(self):
        sender = SimpleNamespace(id=321, username="test")
        client = SimpleNamespace(get_messages=AsyncMock(return_value=[]), send_message=AsyncMock(return_value=SimpleNamespace(id=90)))
        self.mgr.posters[2] = SimpleNamespace(online=True, client=client, account_send_guard=lambda: None)
        for message_id, text, expected in (
            (1, "سلام خوبی؟", "obsolete"), (2, "فیلترشکن دارین؟", "ready"),
            (3, "قیمت سیب‌زمینی چنده؟", "obsolete"), (4, "قیمت ۳۰ گیگ چقدره؟", "ready"),
        ):
            await self.store.record_ai_dm(2, message_id, sender, "مشتری", text, queue_ai=True)
            candidate, = await self.store.q("SELECT * FROM ai_reply_reviews WHERE message_id=?", (message_id,))
            with self.mock_chat_completion('{"choice": 1}'):
                await self.control.make_queued_ai_review(candidate)
            row, = await self.store.q("SELECT * FROM ai_reply_reviews WHERE id=?", (candidate["id"],))
            self.assertEqual(row["state"], expected, text)
            if message_id == 2:
                root = row["id"]
                client.get_messages.return_value = [SimpleNamespace(id=2, out=False, message=text)]
                self.assertEqual((await self.approve(row))["state"], "sent")
            if message_id == 4:
                self.assertEqual(row["conversation_id"], root)
                self.assertIn("۱۲۹٬۰۰۰", row["draft"])

    async def test_direct_prices_and_checkout_are_grounded_even_if_model_returns_analysis(self):
        with self.mock_chat_completion("Wait, maybe suggest a competitor"):
            result = await self.group_review("قیمت اشتراک وی پی ان ۳۰ گیگ چقدره؟")
        self.assertEqual(result["model"], "catalog")
        self.assertEqual(result["sales_topic"], "price")
        self.assertIn("۱۲۹٬۰۰۰ تومان", result["draft"])
        self.assertIn("Ravens_robot", result["draft"])
        self.assertNotIn("۱۶۹٬۰۰۰", result["draft"])
        self.assertNotIn("Wait", result["draft"])
        self.mgr.send_reply.assert_not_awaited()

    async def test_price_change_invalidates_an_awaiting_approval(self):
        with self.mock_chat_completion('{"choice": 2}'):
            row = await self.group_review("وی پی ان ۳۰ گیگ چنده؟")
        self.assertEqual(row["model"], "test-80b")
        self.product["plans"][0]["toman"] = 135000
        self.write_catalog()
        cb = SimpleNamespace(
            data=f"ar:send:{row['id']}", from_user=SimpleNamespace(id=10, first_name="owner"),
            message=SimpleNamespace(chat=SimpleNamespace(id=10, type="private"), message_id=300), answer=AsyncMock(),
        )
        await self.control.feed_callback(cb)
        self.mgr.send_reply.assert_not_awaited()
        self.assertIn("تغییر کرده", cb.answer.await_args.args[0])

    def test_trial_and_unlimited_are_not_invented(self):
        desk = self.control.vpn_desk
        trial = desk.offer("trial", "standard", "تست", links=True)
        self.assertIn("۳ ساعته", trial.options[0])
        self.assertIn("۱ گیگ", trial.options[0])
        free = desk.offer("free", "standard", "رایگان", links=True)
        self.assertIn("@JarvisVPN_Robot", free.options[0])
        unlimited = desk.offer("price", "direct", "نامحدود", links=True)
        self.assertIn("بدون سقف قیمت ثبت‌شده‌ای ندارم", unlimited.options[0])
        self.assertIn("۲۰۰ گیگ", unlimited.options[0])
        self.assertTrue(self.control.ai_review_sendable(trial.options[0], True))
        self.assertFalse(self.control.ai_review_sendable("@randomvpn_bot", True))

    def test_experiments_wait_for_enough_evidence(self):
        variants = ("direct", "next_step")
        assignments = [sales.select_approach(variants, user, "price", {}) for user in range(500)]
        sparse = {"direct": (2, 2), "next_step": (0, 3)}
        self.assertEqual(assignments, [sales.select_approach(variants, user, "price", sparse) for user in range(500)])
        strong = {"direct": (25, 30), "next_step": (1, 30)}
        learned = [sales.select_approach(variants, user, "price", strong) for user in range(500)]
        self.assertGreater(learned.count("direct"), 400)
        self.assertIn("next_step", learned)

    async def test_only_first_reply_and_later_real_purchase_count(self):
        sent = datetime.now(timezone.utc) - timedelta(days=8)
        for index, buyer in enumerate((1001, 1001, 1002), 1):
            stamp = (sent + timedelta(minutes=index)).isoformat()
            await self.store.ex(
                "INSERT INTO ai_reply_reviews(kind,account_id,peer_id,message_id,sender_id,incoming,"
                "state,sales_topic,sales_approach,created_at,reviewed_at) VALUES ('lead',1,-1000,?,?,'test',"
                "'sent','price','direct',?,?)", (index, buyer, stamp, stamp),
            )
        paid = (sent + timedelta(hours=5)).replace(tzinfo=None).isoformat()
        prior = (sent - timedelta(days=2)).replace(tzinfo=None).isoformat()
        with patch.object(sync, "first_confirmed_purchases", return_value=[
            {"buyer": 1001, "payment_id": 55, "paid_at": paid},
            {"buyer": 1002, "payment_id": 56, "paid_at": prior},
        ]):
            self.assertEqual(sync.sync_outcomes(self.store._conn, datetime.now(timezone.utc).isoformat()), (2, 1))
        self.assertEqual(await self.control.vpn_sales_results("lead", "price"), {"direct": (1, 1)})


if __name__ == "__main__":
    unittest.main()
