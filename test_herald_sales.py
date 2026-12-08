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

    async def test_old_off_topic_reactions_and_proxy_requests_do_not_get_drafts(self):
        for i, message in enumerate(("🤣🤣 چه طبیعی جواب میده", "تو براش بگیر ببین چی میگه", "پروکسی نداری؟"), 1):
            result = await self.group_review(message, i)
            self.assertEqual(result["state"], "obsolete")
        self.bot.send_message.assert_not_awaited()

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
