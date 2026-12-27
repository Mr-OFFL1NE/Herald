"""Replies of a buyer to a tracked Herald message must always reach the admin."""
import asyncio
import html
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telethon.errors import RPCError
from telethon.extensions import html as telegram_html

import herald
import herald_sales as sales
import test_herald_sales

QUESTION = "رایگان می‌خوای یا دنبال خریدی؟"
FIRST = "کسی فیلترشکن خوب داره؟"


class GroupFollowupTests(unittest.IsolatedAsyncioTestCase):
    write_catalog = test_herald_sales.RavenSalesTests.write_catalog
    review_row = test_herald_sales.RavenSalesTests.group_review

    async def asyncSetUp(self):
        await test_herald_sales.RavenSalesTests.asyncSetUp(self)
        self.control.cfg.lead_chat_id = -10042
        self.store.vpn_ok.add(-1000)
        self.client = AsyncMock()
        self.poster = herald.Poster(self.client, self.store, self.control.cfg, self.control.st, account_id=1)

        async def send(lead, body, mode, *, plain, delivery_ids=None, used_mode=None):
            if delivery_ids is not None:
                delivery_ids.append(1000 + lead["msg_id"])

        self.mgr.send_reply.side_effect = send

    async def review(self, message_id):
        rows = await self.store.q("SELECT * FROM ai_reply_reviews WHERE message_id=?", (message_id,))
        return rows[0] if rows else None

    async def answer(self, row, body, *, limited=False):
        """The admin's own text, sent from the card."""
        cq = SimpleNamespace(
            from_user=SimpleNamespace(id=11 if limited else 10, first_name="admin", last_name="", username=None),
            answer=AsyncMock(),
            message=SimpleNamespace(chat=SimpleNamespace(id=11 if limited else 10, type="private"), message_id=300),
        )
        await self.control.approve_ai_review(cq, row, own_body=body, limited=limited)
        return await self.review(row["message_id"])

    async def manual_root(self, **changes):
        """A lead answered by hand, without a known sales topic (as in production row 1433)."""
        row = await self.review_row(FIRST, 1)
        await self.store.ex("UPDATE ai_reply_reviews SET sales_topic=NULL WHERE id=?", (row["id"],))
        row = await self.answer(await self.review(1), QUESTION)
        self.assertEqual((row["state"], row["outgoing_msg_id"]), ("sent", 1001))
        for column, value in changes.items():
            await self.store.ex(f"UPDATE ai_reply_reviews SET {column}=? WHERE id=?", (value, row["id"]))
        self.bot.send_message.reset_mock()
        return await self.review(1)

    async def record(self, text, message_id=2, reply_to=1001, sender=201):
        return await self.store.record_ai_group_followup(1, -1000, sender, message_id, reply_to, text)

    def card(self):
        call = self.bot.send_message.await_args
        labels = [button.text for line in call.kwargs["reply_markup"].inline_keyboard for button in line]
        return call.args[1], labels

    async def test_lead_report_keeps_full_reply_and_marks_the_first_message(self):
        row = await self.review_row(FIRST)
        body = "برای تست رایگان این مراحل رو انجام بده.\n" * 3 + "آخرش گزینهٔ <تست> رو بزن."
        await self.answer(row, body)
        report, = [call.kwargs["text"] for call in self.bot.edit_message_text.await_args_list
                   if call.kwargs.get("message_id") == 101]
        self.assertIn(html.escape(body), report)
        self.assertIn("💬 پیام جدید (بدون ریپلای)", report)
        self.assertIn("💬 پیام جدید (بدون ریپلای)", self.control.ai_review_header(row))

    async def test_lead_report_fits_telegram_with_escaped_text_and_emoji(self):
        await self.manual_root()
        lead = await self.store.lead(-1000, 1)
        reply = {"mode": "g", "actor_name": "admin", "body": "<😀&>" * 1000}
        report, _ = telegram_html.parse(herald.render_lead(lead, [reply]))
        self.assertIn("«<😀&><😀&>", report)
        self.assertIn("…» — admin", report)
        self.assertLessEqual(len(report.encode("utf-16-le")) // 2, 4096)

    async def test_answered_followup_posts_once_as_a_reply_to_the_original_report(self):
        root = await self.manual_root()
        incoming = "از گوگل بگیرم؟\n" + "راهنمایی می‌خوام. " * 100 + "این آخر پیامم است."
        self.assertTrue(await self.record(incoming))
        await self.store.ex("UPDATE ai_reply_reviews SET conversation_id=NULL WHERE id=?", (root["id"],))
        self.assertIsNone(await self.store.lead(-1000, 2))
        row = await self.review(2)
        await self.control.make_queued_ai_review(row)
        indicator = f"↩️ ریپلای روی پیام هرالد: «{QUESTION}»"
        self.assertIn(indicator, self.card()[0])
        self.bot.send_message.reset_mock()

        reply = "از گوگل پیدا کردنش سخته.\n" + "Ravens_robot رو امتحان کن، تستش قبل خریده. " * 4
        sent = await self.answer(await self.review(2), reply, limited=True)
        self.assertEqual(sent["state"], "sent")
        self.bot.send_message.assert_awaited_once()
        notice = self.bot.send_message.await_args
        self.assertEqual((notice.args[0], notice.kwargs["reply_to"]), (-10042, 101))
        for part in ("ادامهٔ گفت‌وگوی لید", indicator, incoming, reply, "پاسخ ارسال‌شده — admin"):
            self.assertIn(part, notice.args[1])
        self.assertEqual(sent["continuation_msg_id"], 300)
        await self.control._refresh_lead_report(-1000, 2)
        self.bot.send_message.assert_awaited_once()

    async def test_refresh_skips_unsent_turns_and_falls_back_if_report_is_deleted(self):
        await self.manual_root()
        self.assertTrue(await self.record("پولی بده"))
        row = await self.review(2)
        for state in ("queued", "no_reply", "obsolete", "failed"):
            await self.store.ex("UPDATE ai_reply_reviews SET state=? WHERE id=?", (state, row["id"]))
            await self.control._refresh_lead_report(-1000, 2)
        self.bot.send_message.assert_not_awaited()

        await self.store.ex("UPDATE ai_reply_reviews SET state='sent', sent_body=? WHERE id=?", ("جواب", row["id"]))
        async def send_notice(*args, reply_to=None):
            if reply_to:
                await asyncio.sleep(0)
                raise RPCError(None, "REPLY_MESSAGE_ID_INVALID", 400)
            return SimpleNamespace(message_id=301)

        self.bot.send_message.side_effect = send_notice
        await asyncio.gather(self.control._refresh_lead_report(-1000, 2), self.control._refresh_lead_report(-1000, 2))
        linked, fallback = self.bot.send_message.await_args_list
        self.assertEqual(linked.kwargs["reply_to"], 101)
        self.assertIsNone(fallback.kwargs.get("reply_to"))
        self.assertEqual(linked.args, fallback.args)
        self.assertEqual((await self.review(2))["continuation_msg_id"], 301)

    async def test_reply_without_a_known_topic_is_recorded_in_the_same_conversation(self):
        root = await self.manual_root()
        for message_id, text in enumerate(("رایگان بده", "اره", "می‌خوام", "رایگانه", "پولی"), 2):
            with self.subTest(text=text):
                self.assertTrue(await self.record(text, message_id))
                row = await self.review(message_id)
                self.assertIsNotNone(row)
                self.assertEqual((row["conversation_id"], row["in_reply_to"], row["incoming"], row["state"]),
                                 (root["id"], 1001, text, "queued"))
                self.assertEqual((row["sender_id"], row["sender_name"], row["sales_topic"]), (201, "test", None))
        # None of them was shown yet, so a later short message must not hide an earlier one.
        self.assertEqual((await self.review(2))["state"], "queued")

    async def test_only_the_same_buyer_is_followed(self):
        await self.manual_root()
        self.assertFalse(await self.record("رایگان بده", sender=999))
        self.assertFalse(await self.record("رایگان بده", reply_to=555))
        self.assertIsNone(await self.review(2))

    async def test_missing_conversation_id_falls_back_to_the_answered_row(self):
        root = await self.manual_root(conversation_id=None)
        self.assertTrue(await self.record("رایگان بده"))
        self.assertEqual((await self.review(2))["conversation_id"], root["id"])
        self.assertEqual((await self.review(1))["conversation_id"], root["id"])

    async def test_card_without_an_offer_shows_history_and_manual_answer_for_every_turn(self):
        root = await self.manual_root()
        reply_to, asked, said = 1001, FIRST, QUESTION
        for message_id, text in ((2, "رایگان بده"), (3, "اره")):
            await self.poster._radar(-1000, SimpleNamespace(
                id=message_id, sender_id=201, message=text, reply_to=SimpleNamespace(reply_to_msg_id=reply_to)), None)
            row = await self.review(message_id)
            self.assertIsNotNone(row, text)
            await self.control.make_queued_ai_review(row)
            row = await self.review(message_id)
            self.assertEqual((row["state"], row["draft"], row["scope"], row["model"], row["sales_topic"]),
                             ("ready", "", "vpn:followup", "manual", None))
            card, labels = self.card()
            for part in ("test", text, "پیام‌های قبلی", asked, said, "مدل برای این لید پیشنهادی نساخت"):
                self.assertIn(part, card)
            self.assertIn("✍️ جواب خودم", labels)
            self.assertNotIn("✅ پاسخ در گروه", labels)
            asked, said = text, f"جواب دستی {message_id}"
            row = await self.answer(row, said)
            self.assertEqual((row["state"], row["conversation_id"], row["sent_body"]), ("sent", root["id"], said))
            reply_to = row["outgoing_msg_id"]
            self.assertEqual(reply_to, 1000 + message_id)

    async def test_refusing_one_option_without_a_topic_keeps_the_card_answerable(self):
        await self.manual_root()
        self.assertTrue(await self.record("رایگان نمی‌خوام پولی بده"))
        await self.control.make_queued_ai_review(await self.review(2))
        self.assertEqual((await self.review(2))["state"], "ready")
        self.assertEqual((await self.answer(await self.review(2), "چند گیگ لازم داری؟"))["state"], "sent")

    async def test_model_failure_still_shows_the_reply_with_history(self):
        await self.manual_root()
        self.assertTrue(await self.record("رایگان"))
        row = await self.review(2)
        with patch.object(self.control, "personalized_vpn_copy", AsyncMock(side_effect=herald.LeadAIError("x"))):
            with self.assertRaises(herald.LeadAIError):
                await self.control.make_queued_ai_review(row)
        self.assertTrue(await self.control.show_undrafted_lead(row))
        self.assertEqual((await self.review(2))["state"], "ready")
        card, labels = self.card()
        self.assertIn(QUESTION, card)
        self.assertIn("✍️ جواب خودم", labels)

    async def test_closed_or_full_conversation_goes_back_to_the_radar(self):
        root = await self.manual_root(conversation_closed=1)
        self.assertFalse(await self.record("رایگان بده"))
        await self.store.ex("UPDATE ai_reply_reviews SET conversation_closed=0 WHERE id=?", (root["id"],))
        self.assertTrue(await self.record("اره", 2))
        for index in range(1, sales.MAX_TURNS):
            await self.store.ex(
                "INSERT INTO ai_reply_reviews(kind,account_id,peer_id,message_id,sender_id,incoming,created_at,state,conversation_id) "
                "VALUES('lead',1,-1000,?,201,'x',?,'sent',?)", (20 + index, herald.utcnow(), root["id"]))
        self.assertFalse(await self.record("رایگان بده", 40))
        self.assertIsNone(await self.review(40))
        # A message that already has its row is not a new lead when it is seen again.
        self.assertTrue(await self.record("اره", 2))

        sender = AsyncMock(return_value=SimpleNamespace(bot=False, first_name="مشتری", last_name="", username=None))
        await self.poster._radar(-1000, SimpleNamespace(
            id=41, sender_id=201, message="کانفیگ VPN می‌خوام", reply_to=SimpleNamespace(reply_to_msg_id=1001)), sender)
        lead = await self.store.lead(-1000, 41)
        self.assertIn("↩️ ریپلای روی یک پیام قبلی", herald.render_lead(lead))

    async def test_known_topic_still_gets_the_catalog_draft_and_replaces_the_older_one(self):
        await self.manual_root()
        self.assertTrue(await self.record("رایگان", 2))
        self.assertTrue(await self.record("رایگان", 3))
        self.assertEqual((await self.review(2))["state"], "obsolete")
        await self.control.make_queued_ai_review(await self.review(3))
        row = await self.review(3)
        self.assertEqual((row["state"], row["scope"], row["sales_topic"]), ("ready", "vpn:free", "free"))
        self.assertIn("JarvisVPN_Robot", row["draft"])
        self.assertIn(QUESTION, self.card()[0])

    async def test_known_decline_still_closes_the_conversation(self):
        await self.manual_root(sales_topic="interest")
        self.assertTrue(await self.record("نه ممنون"))
        self.assertEqual((await self.review(1))["conversation_closed"], 1)
        await self.control.make_queued_ai_review(await self.review(2))
        self.assertEqual((await self.review(2))["sales_topic"], "decline")


if __name__ == "__main__":
    unittest.main()
