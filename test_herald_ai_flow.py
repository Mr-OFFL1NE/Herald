import asyncio
import time
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telethon.errors import PeerFloodError, UserPrivacyRestrictedError
from telethon.tl import types

import herald
import herald_ai
from herald_ai_service import GenerateResult


class HeraldAIFlowTests(unittest.IsolatedAsyncioTestCase):
    group = -1000000001234
    buyer = 123
    incoming = "قیمت کانفیگ چنده؟"
    draft = "برای چند روز می‌خوای؟"

    async def asyncSetUp(self):
        env = patch.dict("os.environ", {"HERALD_VPN_CATALOG": ""})
        env.start()
        self.addCleanup(env.stop)
        self.store = herald.Store(":memory:")
        self.addCleanup(self.store.close)
        await herald_ai.ensure_schema(self.store)
        self.cfg = herald.Config()
        self.cfg.control_chat_id = 10
        self.cfg.admin_ids = [10]
        self.settings = herald.Settings(self.store, self.cfg)
        await self.settings.load()
        await self.settings.set("lead_ai", 0)
        await self.settings.set("lead_ai_auto", 0)
        self.bot = AsyncMock()
        self.bot.send_message.return_value = SimpleNamespace(message_id=300)
        self.ai = SimpleNamespace(
            settings=AsyncMock(return_value={"mode": "suggest"}),
            generate=AsyncMock(return_value=self.result(self.draft)),
            renew_due=AsyncMock(),
            validate_draft=lambda body: None,
        )
        self.mgr = herald.Accounts(self.store, self.cfg, self.settings)
        self.local_ai = SimpleNamespace(
            settings=AsyncMock(return_value={"mode": "suggest"}),
            generate=AsyncMock(return_value=self.result("پاسخ لوکال")),
            renew_due=AsyncMock(),
            validate_draft=lambda body: None,
        )
        self.control = herald.Control(self.bot, self.store, self.cfg, self.mgr,
                                      ai_service=self.ai, ai_local_service=self.local_ai)
        self.control.lead_ai.suggest = AsyncMock(return_value=("old", self.draft))
        account = await self.store.add_account("test", enabled=1)
        await self.store.upsert_group(self.group, "Test group", None, 10, account)
        self.store.vpn_ok.add(self.group)
        self.client = AsyncMock()
        self.private_peer = types.InputPeerUser(self.buyer, 321)
        self.group_peer = types.InputPeerChannel(1234, 321)
        self.client.get_input_entity.side_effect = lambda peer: self.group_peer if peer == self.group else self.private_peer
        self.client.get_messages.return_value = SimpleNamespace(sender_id=self.buyer, message=self.incoming, out=False)
        self.client.send_message.return_value = SimpleNamespace(id=500)
        self.poster = herald.Poster(self.client, self.store, self.cfg, self.settings, account)
        self.poster.online = True
        self.poster.typing_sleep = AsyncMock()
        self.mgr.posters[account] = self.poster

    @staticmethod
    def result(body, *, version="v1", model="test-model"):
        return GenerateResult(body, body == herald_ai.NO_REPLY, model, version, {}, 0, False, 0, None)

    async def enable(self, mode="suggest"):
        await self.store.set("ai_new_enabled", "1")
        self.ai.settings.return_value = {"mode": mode}
        await self.control.refresh_ai_flags()

    async def queue(self, *, report=True, message_id=1, business_id=None, sender_id=None, account_id=None):
        await self.store.queue_lead_v2(
            group_id=self.group, msg_id=message_id, account_id=self.poster.account_id if account_id is None else account_id,
            sender_id=self.buyer if sender_id is None else sender_id,
            sender_name="مشتری", sender_username=None, group_title="Test group",
            msg_link=f"https://t.me/example/{message_id}", body=self.incoming, category="buy", score=10,
            business_id=business_id,
        )
        if report:
            await self.store.update_lead(self.group, message_id, report_msg_id=200)
            await self.store.mark_lead_reported(self.group, message_id, queue_ai=True)
            row, = await self.store.q("SELECT * FROM ai_reply_reviews WHERE message_id=?", (message_id,))
            return row

    async def business(self, *, enabled=1, lead_type="sale", mode="g", continued=1, template=None):
        cursor = await self.store.ex(
            "INSERT INTO lead_ai_businesses(name,matching_rules,facts,ai_enabled,lead_type,reply_mode,"
            "continue_enabled,prompt_template) VALUES('Campaign','','',?,?,?,?,?)",
            (enabled, lead_type, mode, continued, template),
        )
        return cursor.lastrowid

    async def cooperation(self):
        link = "https://t.me/cooperation_test"
        await self.store.add_channel_sources([link], kind="cooperation")
        source, = await self.store.channel_sources(kind="cooperation")
        await self.store.activate_channel_source(source, self.group, "Cooperation", self.poster.account_id)
        source = await self.store.active_channel_source(self.group, self.poster.account_id, kind="cooperation")
        await self.store.record_cooperation_lead(source, 1, self.buyer, "مشتری", None, self.incoming, f"{link}/1", None)
        row, = await self.store.q("SELECT * FROM ai_reply_reviews")
        return row

    async def review(self, review_id):
        row, = await self.store.q("SELECT * FROM ai_reply_reviews WHERE id=?", (review_id,))
        return row

    async def job(self):
        row, = await self.store.q("SELECT * FROM ai_lead_jobs")
        return row

    async def set_reply_backoff(self, *, count=0, until=0, rounds=0):
        await self.store.ex(
            "UPDATE accounts SET reply_fail_count=?,reply_pause_until=?,reply_pause_rounds=? WHERE id=?",
            (count, until, rounds, self.poster.account_id),
        )
        self.poster.reply_paused_until = until

    async def assert_reply_backoff(self, *, count, rounds, until=None, since=None):
        account = await self.store.account(self.poster.account_id)
        deadline = account["reply_pause_until"]
        self.assertEqual((account["reply_fail_count"], account["reply_pause_rounds"]), (count, rounds))
        self.assertEqual(deadline, self.poster.reply_paused_until)
        if since is None:
            self.assertEqual(deadline, until)
        else:
            self.assertLessEqual(since + 6 * 3600, deadline)
            self.assertLessEqual(deadline, time.time() + 6 * 3600)

    async def run_review_iteration(self):
        waited_to_read = False

        async def sleep(delay):
            nonlocal waited_to_read
            if delay == 2:
                raise asyncio.CancelledError
            if waited_to_read:
                await asyncio.Event().wait()
            waited_to_read = True

        with patch("herald.random.uniform", return_value=3), patch("herald.asyncio.sleep", side_effect=sleep) as waits:
            with self.assertRaises(asyncio.CancelledError):
                await self.control.ai_review_loop()
        return waits

    def callback(self, row, action):
        return SimpleNamespace(
            data=f"ar:{action}:{row['id']}", from_user=herald.TgUser(10, "Owner"), answer=AsyncMock(),
            message=SimpleNamespace(chat=herald.TgChat(10, "private"), message_id=row["admin_msg_id"]),
        )

    async def assert_ai_attribution(self, draft):
        row, = await self.store.q("SELECT * FROM admin_answers")
        self.assertEqual((row["admin_id"], row["admin_name"], row["own"], row["learning"], row["ok"]),
                         (0, "🤖 هوش مصنوعی", 0, "none", 1))
        self.assertEqual((row["draft"], row["body"], row["sender_id"]), (draft, draft, self.buyer))
        self.assertEqual((await self.job())["state"], "sent")

    async def test_admin_sender_is_eligible_but_own_account_is_not(self):
        await self.enable()
        row = await self.queue(sender_id=self.cfg.admin_ids[0])
        review = await self.review(row["id"])
        await self.control.check_new_ai_lead(review)
        self.mgr.own_ids.add(self.buyer)
        own = await self.queue(message_id=2)
        with self.assertRaisesRegex(herald_ai.AIError, "واجد شرایط"):
            await self.control.check_new_ai_lead(await self.review(own["id"]))

    async def test_legacy_manual_ai_button_never_calls_local_model_when_new_engine_on(self):
        await self.enable()
        self.control.lead_ai.suggest.reset_mock()
        cq = SimpleNamespace(answer=AsyncMock(), message=SimpleNamespace(reply=AsyncMock()))
        await self.control._make_ai_draft(cq, {})
        self.control.lead_ai.suggest.assert_not_awaited()
        self.assertTrue(cq.answer.await_args.kwargs["show_alert"])

    async def test_local_model_uses_same_new_prompt_flow_when_new_engine_is_off(self):
        await self.store.set("ai_local_new", "1")
        await self.store.set("ai_new_enabled", "0")
        await self.settings.set("lead_ai", 1)
        await self.settings.set("lead_ai_auto", 1)
        await self.control.refresh_ai_flags()
        self.assertTrue(self.control._ai_local_on)
        row = await self.queue()
        waited = await self.run_review_iteration()
        self.assertTrue(waited)
        self.local_ai.generate.assert_awaited_once()
        self.ai.generate.assert_not_awaited()
        review = await self.review(row["id"])
        self.assertEqual((review["state"], review["draft"], review["model"]), ("ready", "پاسخ لوکال", "test-model"))
        await self.store.set("ai_local_new", "0")
        await self.control.refresh_ai_flags()
        self.assertFalse(self.control._ai_local_on)

    async def test_disabled_engine_keeps_legacy_queue(self):
        await self.control.refresh_ai_flags()
        self.assertFalse(self.control.ai_review_enabled())
        await self.settings.set("lead_ai", 1)
        await self.settings.set("lead_ai_auto", 1)
        row = await self.queue()
        await self.control.make_queued_ai_review(row)
        review = await self.review(row["id"])
        self.assertEqual((review["state"], review["model"], review["scope"]), ("ready", "old", "general"))
        self.control.lead_ai.suggest.assert_awaited_once()
        self.ai.generate.assert_not_awaited()

    async def test_retry_reports_queues_with_new_engine_only(self):
        await self.enable()
        await self.queue(report=False)
        with patch("herald.asyncio.sleep", side_effect=asyncio.CancelledError):
            with self.assertRaises(asyncio.CancelledError):
                await self.mgr.retry_pending_leads_loop()
        row, = await self.store.q("SELECT * FROM ai_reply_reviews")
        self.assertEqual(row["state"], "queued")
        self.assertIn("💬 پیام جدید (بدون ریپلای)", self.bot.send_message.await_args.args[1])

    async def test_suggest_claims_one_lead_across_accounts_and_shows_card(self):
        await self.enable()
        row = await self.queue()
        duplicate = await self.store.ex(
            "INSERT INTO ai_reply_reviews(kind,account_id,peer_id,message_id,sender_id,incoming,created_at) "
            "VALUES('lead',2,?,?,?,?,?)", (self.group, 1, self.buyer, self.incoming, herald.utcnow()),
        )
        await self.control.make_queued_ai_review(row)
        await self.control.make_queued_ai_review(await self.review(duplicate.lastrowid))
        review = await self.review(row["id"])
        self.assertEqual((review["state"], review["draft"], review["scope"], review["conversation_id"]),
                         ("ready", self.draft, "ai:v1", row["id"]))
        self.assertEqual((await self.review(duplicate.lastrowid))["state"], "obsolete")
        self.assertEqual((await self.job())["state"], "suggested")
        self.ai.generate.assert_awaited_once_with(
            lead_type="sale", message_type="initial", message=self.incoming, conversation=[], recent_responses=[],
            prompt_template=None,
        )
        self.control.lead_ai.suggest.assert_not_awaited()
        self.bot.send_message.assert_awaited_once()
        buttons = self.bot.send_message.call_args.kwargs["reply_markup"].inline_keyboard
        self.assertEqual([button.text for line in buttons for button in line],
                         ["✅ ارسال", "❌ رد", "✏️ ویرایش و ارسال", "🔄 تولید مجدد", "🔗 مشاهده پیام اصلی"])
        self.client.send_message.assert_not_awaited()

    async def test_no_reply_sets_terminal_state_without_card(self):
        await self.enable()
        await self.set_reply_backoff(count=2, until=time.time() - 1, rounds=1)
        row = await self.queue()
        self.ai.generate.return_value = self.result(herald_ai.NO_REPLY)
        await self.control.make_queued_ai_review(row)
        review = await self.review(row["id"])
        self.assertEqual((review["state"], review["draft"], review["scope"], review["model"]),
                         ("no_reply", herald_ai.NO_REPLY, "ai", "test-model"))
        self.assertEqual((await self.job())["state"], "no_reply")
        await self.assert_reply_backoff(count=0, until=0, rounds=0)
        self.bot.send_message.assert_not_awaited()
        self.client.send_message.assert_not_awaited()

    async def test_disabled_business_skips_service_and_delivery(self):
        await self.enable("auto")
        row = await self.queue(business_id=await self.business(enabled=0))
        await self.control.make_queued_ai_review(row)
        review, job = await self.review(row["id"]), await self.job()
        self.assertEqual((review["state"], review["draft"]), ("no_reply", herald_ai.NO_REPLY))
        self.assertEqual((job["state"], job["draft"], job["attempts"]), ("no_reply", herald_ai.NO_REPLY, 0))
        self.ai.generate.assert_not_awaited()
        self.bot.send_message.assert_not_awaited()
        self.client.send_message.assert_not_awaited()

    async def test_followups_inherit_campaign_and_skip_when_continuation_is_disallowed(self):
        await self.enable()
        business_id = await self.business(continued=0, template="Campaign prompt")
        row = await self.queue(business_id=business_id)
        await self.control.make_queued_ai_review(row)
        self.assertEqual(self.ai.generate.await_args.kwargs["prompt_template"], "Campaign prompt")
        await self.control.on_ai_review(self.callback(await self.review(row["id"]), "send"))
        self.ai.generate.reset_mock()
        self.bot.send_message.reset_mock()
        self.client.send_message.reset_mock()

        for message_id, lead_type in ((2, "sale"), (3, "reseller")):
            with self.subTest(lead_type=lead_type):
                if lead_type == "reseller":
                    await self.store.ex(
                        "UPDATE lead_ai_businesses SET lead_type='reseller',continue_enabled=1 WHERE id=?",
                        (business_id,),
                    )
                await self.poster._radar(
                    self.group, SimpleNamespace(id=message_id, sender_id=self.buyer, message="یه هفته",
                                                reply_to=SimpleNamespace(reply_to_msg_id=500)), None,
                )
                self.assertIsNone(await self.store.lead(self.group, message_id))
                followup, = await self.store.q("SELECT * FROM ai_reply_reviews WHERE message_id=?", (message_id,))
                await self.control.make_queued_ai_review(followup)
                review = await self.review(followup["id"])
                job, = await self.store.q("SELECT * FROM ai_lead_jobs WHERE message_id=?", (message_id,))
                self.assertEqual((review["state"], review["draft"]), ("no_reply", herald_ai.NO_REPLY))
                self.assertEqual((job["state"], job["draft"], job["attempts"]), ("no_reply", herald_ai.NO_REPLY, 0))
        self.ai.generate.assert_not_awaited()
        self.bot.send_message.assert_not_awaited()
        self.client.send_message.assert_not_awaited()

    async def test_sale_campaign_sends_automatically_in_private(self):
        await self.enable("auto")
        row = await self.queue(business_id=await self.business(mode="p", template="Private sale"))
        await self.run_review_iteration()
        self.client.send_message.assert_awaited_once_with(
            self.private_peer, self.draft, link_preview=False, parse_mode=None,
        )
        self.assertEqual(self.ai.generate.await_args.kwargs["lead_type"], "sale")
        self.assertEqual(self.ai.generate.await_args.kwargs["prompt_template"], "Private sale")
        self.assertIsNone((await self.review(row["id"]))["outgoing_msg_id"])
        await self.assert_ai_attribution(self.draft)

    async def test_reseller_campaign_card_sends_privately_even_with_group_mode(self):
        await self.enable()
        row = await self.queue(business_id=await self.business(lead_type="reseller", mode="g"))
        reply = "برای همکاری این کانال رو ببین https://t.me/RavensVPN"
        self.ai.generate.return_value = self.result(reply)
        await self.control.make_queued_ai_review(row)
        self.assertEqual(self.ai.generate.await_args.kwargs["lead_type"], "reseller")
        await self.control.on_ai_review(self.callback(await self.review(row["id"]), "send"))
        self.client.send_message.assert_awaited_once_with(self.private_peer, reply, link_preview=False, parse_mode=None)
        await self.assert_ai_attribution(reply)

    async def test_new_engine_keeps_dm_bridge_out_of_the_review_queue(self):
        await self.enable("auto")
        await self.settings.set("lead_ai", 1)
        await self.settings.set("lead_ai_auto", 1)
        event = SimpleNamespace(
            get_sender=AsyncMock(return_value=types.User(self.buyer, first_name="Buyer")),
            message=SimpleNamespace(id=1, message=self.incoming),
        )
        await self.control.on_dm(event, self.poster.account_id)
        self.assertEqual(await self.store.q("SELECT * FROM ai_reply_reviews"), [])
        self.bot.send_message.assert_awaited_once()
        self.ai.generate.assert_not_awaited()

    async def test_api_error_fails_once_in_both_modes(self):
        for message_id, mode in enumerate(("suggest", "auto"), 1):
            with self.subTest(mode=mode):
                await self.enable(mode)
                row = await self.queue(message_id=message_id)
                self.ai.generate.side_effect = herald_ai.AIError("API failed")
                self.bot.send_message.reset_mock()
                await self.run_review_iteration()
                await self.run_review_iteration()
                self.assertEqual((await self.review(row["id"]))["state"], "failed")
                job, = await self.store.q("SELECT * FROM ai_lead_jobs WHERE message_id=?", (message_id,))
                self.assertEqual((job["state"], job["error"], job["attempts"]), ("failed", "API failed", 1))
                self.bot.send_message.assert_awaited_once()
                self.assertIn("API failed", self.bot.send_message.call_args.args[1])
                self.client.send_message.assert_not_awaited()
                await self.assert_reply_backoff(count=0, until=0, rounds=0)

    async def test_suggest_draft_clears_older_reply_failures(self):
        await self.enable("suggest")
        await self.set_reply_backoff(count=2, rounds=1, until=time.time() - 1)
        row = await self.queue()
        await self.control.make_queued_ai_review(row)
        self.assertEqual((await self.review(row["id"]))["state"], "ready")
        await self.assert_reply_backoff(count=0, until=0, rounds=0)

    async def test_three_account_failures_pause_and_leave_other_reviews_queued(self):
        await self.enable("auto")
        self.poster.online = False
        since = time.time()
        for message_id in range(1, 4):
            row = await self.queue(message_id=message_id)
            await self.run_review_iteration()
            self.assertEqual((await self.review(row["id"]))["state"], "failed")
            if message_id < 3:
                await self.assert_reply_backoff(count=message_id, until=0, rounds=0)
        await self.assert_reply_backoff(count=0, rounds=1, since=since)
        account = await self.store.account(self.poster.account_id)
        notices = [call.args[1] for call in self.bot.send_message.await_args_list]
        self.assertEqual(sum("آماده نشد" in notice for notice in notices), 3)
        pause_notices = [notice for notice in notices if "۶ ساعت" in notice]
        self.assertEqual(len(pause_notices), 1)
        self.assertIn(account["label"], pause_notices[0])

        self.bot.send_message.reset_mock()
        waiting = await self.queue(message_id=4)
        await self.run_review_iteration()
        self.assertEqual((await self.review(waiting["id"]))["state"], "queued")
        self.assertFalse(await self.store.q("SELECT 1 FROM ai_lead_jobs WHERE message_id=4"))
        self.bot.send_message.assert_not_awaited()

    async def test_first_failure_after_expiry_pauses_again(self):
        await self.enable("auto")
        await self.set_reply_backoff(until=time.time() - 1, rounds=1)
        self.poster.online = False
        row = await self.queue()
        since = time.time()
        await self.run_review_iteration()
        self.assertEqual((await self.review(row["id"]))["state"], "failed")
        await self.assert_reply_backoff(count=0, rounds=2, since=since)

    async def test_reply_queue_waits_for_each_telegram_hold_and_proxy_switch(self):
        await self.enable("auto")
        row = await self.queue()
        account_id = self.poster.account_id
        await self.store.hold_account_sends(account_id, time.time() + 3600)
        await self.run_review_iteration()
        self.assertEqual((await self.review(row["id"]))["state"], "queued")
        await self.store.ex("UPDATE accounts SET send_blocked_until=0 WHERE id=?", (account_id,))
        self.poster.limited_until = time.monotonic() + 3600
        await self.run_review_iteration()
        self.assertEqual((await self.review(row["id"]))["state"], "queued")
        self.poster.limited_until = 0
        self.poster.switching = True
        await self.run_review_iteration()
        self.assertEqual((await self.review(row["id"]))["state"], "queued")
        self.bot.send_message.assert_not_awaited()
        self.ai.generate.assert_not_awaited()

        self.poster.switching = False
        await self.run_review_iteration()
        self.assertEqual((await self.review(row["id"]))["state"], "sent")
        self.bot.send_message.assert_not_awaited()

    async def test_peer_flood_counts_once_and_leaves_next_review_queued(self):
        await self.enable("auto")
        row = await self.queue()
        waiting = await self.queue(message_id=2)
        self.client.send_message.side_effect = PeerFloodError(request=None)
        chat = AsyncMock()
        chat.get_response.return_value = SimpleNamespace(raw_text="Your account is limited until 4 Dec 2090, 12:30 UTC.")

        @asynccontextmanager
        async def conversation(*args, **kwargs):
            yield chat

        account_id = self.poster.account_id
        self.client.conversation = conversation
        self.poster.on_limit_check = lambda: self.mgr.check_spambot(account_id)
        self.poster.notify = self.control.say
        with self.assertLogs("herald", level="WARNING"):
            await self.run_review_iteration()
        for _ in range(2):
            await self.run_review_iteration()
        self.assertEqual((await self.review(row["id"]))["state"], "failed")
        self.assertEqual((await self.review(waiting["id"]))["state"], "queued")
        self.assertFalse(await self.store.q("SELECT 1 FROM ai_lead_jobs WHERE message_id=2"))
        await self.assert_reply_backoff(count=1, until=0, rounds=0)
        self.client.send_message.assert_awaited_once()
        chat.send_message.assert_awaited_once_with("/start")
        notices = [call.args[1] for call in self.bot.send_message.await_args_list]
        self.assertEqual(sum("آماده نشد" in notice for notice in notices), 1)
        self.assertEqual(sum("تا پایان محدودیت" in notice for notice in notices), 1)
        self.assertEqual(len(notices), 2)

        account = await self.store.account(account_id)
        self.client.send_message.side_effect = None
        self.bot.send_message.reset_mock()
        with patch.object(herald, "time", wraps=time) as clock:
            clock.time.return_value = account["send_blocked_until"] + 1
            clock.monotonic.return_value = self.poster.limited_until + 1
            await self.run_review_iteration()
        self.assertEqual((await self.review(waiting["id"]))["state"], "sent")
        self.bot.send_message.assert_not_awaited()

    async def test_private_peer_flood_on_a_free_account_does_not_count_towards_backoff(self):
        await self.enable("auto")
        row = await self.queue(business_id=await self.business(lead_type="reseller"))
        waiting = await self.queue(message_id=2)
        self.poster.on_limit_check = AsyncMock(return_value="free")
        self.poster.on_event = self.mgr.refresh_speed
        self.client.send_message.side_effect = [PeerFloodError(None), SimpleNamespace(id=500)]
        with self.assertLogs("herald", level="WARNING"):
            await self.run_review_iteration()
        self.assertEqual((await self.review(row["id"]))["state"], "failed")
        self.assertEqual(self.client.send_message.await_args.args[0], self.private_peer)
        self.assertEqual(self.client.send_message.await_count, 1)
        notices = [call.args[1] for call in self.bot.send_message.await_args_list]
        self.assertEqual(len(notices), 2)
        self.assertEqual(sum(herald.REPLY_ERRORS["PeerFloodError"] in notice for notice in notices), 1)
        self.assertEqual(sum("وضعیت «پرخطر»" in notice for notice in notices), 1)
        self.assertEqual(await self.store.account_health_inputs(self.poster.account_id), (0, {"peerflood": 1}))
        self.assertEqual(self.poster.speed.health_factor, 0.5)
        await self.assert_reply_backoff(count=0, until=0, rounds=0)
        await self.run_review_iteration()
        self.assertEqual((await self.review(waiting["id"]))["state"], "sent")

    async def test_reply_paused_account_does_not_hold_up_another_account(self):
        await self.enable()
        waiting = await self.queue()
        deadline = time.time() + 3600
        await self.set_reply_backoff(until=deadline, rounds=1)
        other = await self.store.add_account("other")
        ready = await self.queue(message_id=2, account_id=other)
        await self.run_review_iteration()
        self.assertEqual((await self.review(waiting["id"]))["state"], "queued")
        self.assertEqual((await self.review(ready["id"]))["state"], "ready")
        self.bot.send_message.assert_awaited_once()

    async def test_reply_backoff_blocks_replies_and_leaves_ads_available(self):
        row = await self.queue()
        self.poster.paused = False
        lead = await self.store.lead(self.group, row["message_id"])
        await self.set_reply_backoff(until=time.time() + 3600, rounds=1)
        self.assertEqual(self.poster.reply_guard(), herald.ACCOUNT_REPLY_BACKOFF)
        self.assertEqual(self.poster.advertise_guard(), "")
        self.assertEqual(await self.mgr.send_reply(lead, self.draft, "g"), herald.ACCOUNT_REPLY_BACKOFF)
        await self.poster._free_reply(self.group, row["message_id"], self.draft, 0)
        self.client.send_message.assert_not_awaited()

    async def test_disabling_account_cancels_pending_leads_and_reviews(self):
        row = await self.queue()
        await self.queue(report=False, message_id=2)
        await self.mgr.set_enabled(self.poster.account_id, False)
        self.assertEqual((await self.review(row["id"]))["state"], "obsolete")
        self.assertEqual((await self.store.lead(self.group, 2))["status"], "canceled")

        self.poster.on_private = AsyncMock()
        updates = (
            types.UpdateShortMessage(1, self.buyer, self.incoming, 1, 1, None),
            types.UpdateNewMessage(types.Message(1, types.PeerUser(self.buyer), message=self.incoming), 1, 1),
        )
        for update in updates:
            await self.poster.on_raw(update)
        self.poster.on_private.assert_not_awaited()

        sender = AsyncMock(return_value=types.User(self.buyer, first_name="مشتری"))
        await self.poster._radar(self.group, SimpleNamespace(id=3, sender_id=self.buyer, message=self.incoming), sender)
        self.assertIsNone(await self.store.lead(self.group, 3))
        sender.assert_not_awaited()
        self.bot.send_message.assert_not_awaited()

    async def test_stale_disabled_removed_and_missing_account_work_is_ignored(self):
        await self.enable()
        disabled = self.poster.account_id
        removed = await self.store.add_account("removed")
        missing = await self.store.add_account("missing")
        accounts = (disabled, removed, missing)
        for index, account_id in enumerate(accounts, 1):
            await self.queue(message_id=index, account_id=account_id)
        await self.store.update_account(disabled, enabled=0)
        await self.store.update_account(removed, removed_at=herald.utcnow())
        await self.store.ex("DELETE FROM accounts WHERE id=?", (missing,))
        for index, account_id in enumerate(accounts, 4):
            await self.queue(report=False, message_id=index, account_id=account_id)
        await self.store.queue_lead(self.group, 7, "لید قدیمی")
        pending = await self.store.pending_leads()
        self.assertEqual([row["msg_id"] for row in pending], [7])
        for index in (4, 5, 6):
            await self.store.update_lead(self.group, index, report_msg_id=200)
            await self.store.mark_lead_reported(self.group, index, queue_ai=True)
        await self.run_review_iteration()
        reviews = await self.store.q("SELECT state FROM ai_reply_reviews")
        self.assertEqual([row["state"] for row in reviews], ["obsolete"] * len(accounts))
        self.ai.generate.assert_not_awaited()
        self.bot.send_message.assert_not_awaited()

    async def test_auto_types_during_generation_and_sends_once(self):
        await self.enable("auto")
        await self.set_reply_backoff(count=2, until=time.time() - 1, rounds=1)
        row = await self.queue()
        repeated_typing = asyncio.Event()

        async def typing(request):
            self.assertEqual(request.peer, self.group_peer)
            if self.client.await_count == 2:
                repeated_typing.set()

        async def generate(**_):
            self.assertEqual(self.client.await_count, 1)
            await repeated_typing.wait()
            return self.result(self.draft)

        async def sleep(delay):
            if repeated_typing.is_set() and delay == 3:
                await asyncio.Event().wait()
            if delay == 2:
                raise asyncio.CancelledError

        self.ai.generate.side_effect = generate
        self.client.side_effect = typing
        with patch("herald.random.uniform", return_value=3), patch("herald.asyncio.sleep", side_effect=sleep) as waits:
            with self.assertRaises(asyncio.CancelledError):
                await asyncio.wait_for(self.control.ai_review_loop(), timeout=1)
        self.assertEqual(waits.await_args_list[0].args, (3,))
        self.assertTrue(repeated_typing.is_set())
        self.poster.typing_sleep.assert_awaited_once()
        self.assertGreater(self.poster.typing_sleep.call_args.args[0], 0)
        self.client.send_message.assert_awaited_once_with(
            self.group, self.draft, reply_to=1, link_preview=False, parse_mode=None,
        )
        review = await self.review(row["id"])
        self.assertEqual((review["state"], review["sent_body"], review["reviewer_id"], review["outgoing_msg_id"]),
                         ("sent", self.draft, 0, 500))
        await self.assert_ai_attribution(self.draft)
        await self.assert_reply_backoff(count=0, until=0, rounds=0)
        reply, = await self.store.lead_replies(self.group, 1)
        self.assertEqual((reply["actor_id"], reply["ok"]), (0, 1))
        self.bot.send_message.assert_not_awaited()

    async def test_auto_reseller_private_failure_never_falls_back(self):
        await self.enable("auto")
        row = await self.cooperation()
        reply = "برای همکاری این کانال رو ببین https://t.me/RavensVPN"
        self.ai.generate.return_value = self.result(reply)
        self.client.send_message.side_effect = UserPrivacyRestrictedError(request=None)
        await self.run_review_iteration()
        self.client.send_message.assert_awaited_once_with(self.private_peer, reply, link_preview=False, parse_mode=None)
        self.assertEqual(self.ai.generate.call_args.kwargs["lead_type"], "reseller")
        self.assertEqual((await self.review(row["id"]))["state"], "failed")
        self.assertEqual((await self.job())["state"], "failed")
        self.assertEqual(await self.store.q("SELECT * FROM admin_answers"), [])
        self.bot.send_message.assert_awaited_once()

    async def test_suggest_approval_attributes_the_model_once(self):
        await self.enable()
        row = await self.queue()
        await self.control.make_queued_ai_review(row)
        row = await self.review(row["id"])
        self.control.publish_admin_answer = AsyncMock()
        await self.control.on_ai_review(self.callback(row, "send"))
        await self.control.on_ai_review(self.callback(row, "send"))
        self.client.send_message.assert_awaited_once()
        await self.assert_ai_attribution(self.draft)
        self.control.publish_admin_answer.assert_not_awaited()

    async def test_regeneration_updates_card_without_sending(self):
        await self.enable()
        row = await self.queue()
        await self.control.make_queued_ai_review(row)
        row = await self.review(row["id"])
        reply = "حجم مورد نیازت چقدره؟"
        self.ai.generate.return_value = self.result(reply, version="v2", model="new-model")
        await self.control.on_ai_review(self.callback(row, "regen"))
        updated = await self.review(row["id"])
        self.assertEqual((updated["state"], updated["draft"], updated["model"], updated["scope"]),
                         ("ready", reply, "new-model", "ai:v2"))
        self.assertEqual((await self.job())["attempts"], 2)
        self.bot.edit_message_text.assert_awaited_once()
        self.assertIn(reply, self.bot.edit_message_text.call_args.args[0])
        self.client.send_message.assert_not_awaited()

    async def test_regeneration_failure_keeps_draft_and_no_reply_closes_card(self):
        await self.enable()
        row = await self.queue()
        await self.control.make_queued_ai_review(row)
        row = await self.review(row["id"])
        callback = self.callback(row, "regen")
        self.ai.generate.side_effect = herald_ai.AIError("API failed")
        await self.control.on_ai_review(callback)
        callback.answer.assert_awaited_once_with("API failed", show_alert=True)
        self.assertEqual((await self.review(row["id"]))["draft"], row["draft"])
        self.ai.generate.side_effect = None
        self.ai.generate.return_value = self.result(herald_ai.NO_REPLY)
        await self.control.on_ai_review(self.callback(row, "regen"))
        saved = await self.review(row["id"])
        self.assertEqual(saved["state"], "no_reply")
        self.assertEqual((await self.job())["attempts"], 3)
        self.assertIsNone(self.bot.edit_message_text.call_args.kwargs["reply_markup"])
        self.client.send_message.assert_not_awaited()

    async def test_auto_rechecks_for_a_prior_reply_after_generation(self):
        await self.enable("auto")
        row = await self.queue()

        async def generate(**_):
            await self.store.log_reply(self.group, 1, actor_id=10, actor_name="Owner", mode="g",
                                       template_id=None, body="Already sent", ok=True, error=None)
            return self.result(self.draft)

        self.ai.generate.side_effect = generate
        await self.run_review_iteration()
        self.client.send_message.assert_not_awaited()
        self.assertEqual((await self.review(row["id"]))["state"], "failed")
        self.assertEqual((await self.job())["state"], "failed")
        self.bot.send_message.assert_awaited_once()

    async def test_group_followup_uses_sent_turns_without_legacy_settings(self):
        await self.enable()
        row = await self.queue()
        await self.control.make_queued_ai_review(row)
        await self.control.on_ai_review(self.callback(await self.review(row["id"]), "send"))
        await self.enable("auto")
        self.bot.send_message.reset_mock()
        self.client.send_message.reset_mock()
        self.client.send_message.return_value = SimpleNamespace(id=501)
        self.client.get_messages.return_value.message = "یه هفته"
        reply = "برای یک هفته می‌تونی اول از تست استفاده کنی و بعد بستهٔ مناسب رو انتخاب کنی."
        self.ai.generate.return_value = self.result(reply)
        await self.poster._radar(
            self.group, SimpleNamespace(id=2, sender_id=self.buyer, message="یه هفته",
                                        reply_to=SimpleNamespace(reply_to_msg_id=500)), None,
        )
        followup, = await self.store.q("SELECT * FROM ai_reply_reviews WHERE message_id=2")
        await self.run_review_iteration()
        self.ai.generate.assert_awaited_with(
            lead_type="sale", message_type="reply", message="یه هفته",
            conversation=[{"role": "lead", "text": self.incoming}, {"role": "seller", "text": self.draft}],
            recent_responses=[self.draft], prompt_template=None,
        )
        self.assertEqual((await self.review(followup["id"]))["state"], "sent")
        self.client.send_message.assert_awaited_once_with(
            self.group, reply, reply_to=2, link_preview=False, parse_mode=None,
        )
        self.bot.send_message.assert_awaited_once()
        notice = self.bot.send_message.await_args
        self.assertEqual((notice.args[0], notice.kwargs["reply_to"]), (self.cfg.lead_chat_id, 200))
        for part in ("یه هفته", reply, f"↩️ ریپلای روی پیام هرالد: «{self.draft}»"):
            self.assertIn(part, notice.args[1])

    async def test_cache_loop_skips_while_off(self):
        with patch("herald.asyncio.sleep", side_effect=[None, asyncio.CancelledError]) as sleep:
            with self.assertRaises(asyncio.CancelledError):
                await self.control.ai_cache_loop()
        self.assertEqual([call.args for call in sleep.await_args_list], [(60,), (60,)])
        self.ai.renew_due.assert_not_awaited()
