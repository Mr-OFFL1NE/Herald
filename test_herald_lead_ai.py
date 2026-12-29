import asyncio
import json
import threading
import unittest
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telethon.tl import types

import herald


class ModelEndpoint(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def respond(self, status, body, **headers):
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(json.dumps(body).encode("utf-8"))

    def do_GET(self):
        self.server.calls.append((self.path, self.headers.get("Authorization"), None))
        if self.path == "/v1/models":
            self.respond(200, {"data": [{"id": "nomic-embed-text:latest"}, {"id": "local-qwen"}]})
        elif self.path == "/redirect/models":
            self.respond(302, {}, Location="/v1/models")
        else:
            self.respond(404, {})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.calls.append((self.path, self.headers.get("Authorization"), body))
        if self.path != "/v1/chat/completions":
            self.respond(404, {})
            return
        if body["messages"][0]["content"].startswith("متن لید را بر اساس"):
            self.respond(200, {"choices": [{"message": {"content": self.server.routing_choice}}]})
            return
        status, text = self.server.completion
        self.respond(status, {"choices": [{
            "finish_reason": getattr(self.server, "finish_reason", "stop"),
            "message": {"content": text, "reasoning_content": getattr(self.server, "reasoning_content", None)},
        }]})


class LeadAITests(unittest.IsolatedAsyncioTestCase):
    chat_id = -1000000001234
    group_id = -1000000005234
    lead_msg_id = 23
    report_id = 90
    preview_id = 91
    reply = "سلام، سرویس را برای چه دستگاهی می‌خواهید؟"

    async def asyncSetUp(self):
        env = patch.dict("os.environ", {
            "LEAD_AI_BASE_URL": "", "LEAD_AI_MODEL": "", "LEAD_AI_API_KEY": "", "LEAD_AI_CONTEXT": "",
        })
        self.addCleanup(env.stop)
        env.start()
        self.store = herald.Store(":memory:")
        self.addCleanup(self.store.close)
        await self.store.add_account("lead-test")
        self.cfg = herald.Config()
        self.cfg.lead_chat_id = self.chat_id
        self.cfg.admin_ids = [1]
        self.settings = herald.Settings(self.store, self.cfg)
        await self.settings.load()
        self.mgr = herald.Accounts(self.store, self.cfg, self.settings)
        self.mgr.send_reply = AsyncMock(return_value=None)
        self.bot = AsyncMock()
        self.control = herald.Control(self.bot, self.store, self.cfg, self.mgr)
        await self.store.queue_lead_v2(
            group_id=self.group_id, msg_id=self.lead_msg_id, account_id=1, sender_id=123,
            sender_name="مشتری", sender_username="private_handle", group_title="گروه واقعی",
            msg_link="https://t.me/example/23", body="سرویس رایگان دارید؟", category="free", score=9,
        )

    def model_url(self):
        model = ThreadingHTTPServer(("127.0.0.1", 0), ModelEndpoint)
        model.calls = []
        model.completion = (200, f"<think>hidden</think>{self.reply}")
        model.routing_choice = "0"
        thread = threading.Thread(target=model.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        thread.start()
        self.addCleanup(model.server_close)
        self.addCleanup(thread.join, 1)
        self.addCleanup(model.shutdown)
        self.endpoint = model
        return f"http://127.0.0.1:{model.server_port}"

    def callback(self, action, message_id=None, user_id=1, arg=None):
        chat = SimpleNamespace(id=self.chat_id, type="supergroup")
        msg = SimpleNamespace(
            chat=chat, message_id=self.report_id if message_id is None else message_id,
            reply=AsyncMock(return_value=SimpleNamespace(message_id=self.preview_id)),
        )
        sender = SimpleNamespace(id=user_id, first_name="Admin", last_name="")
        return SimpleNamespace(
            data=f"ld:{action}:{self.group_id}:{self.lead_msg_id}" + (f":{arg}" if arg is not None else ""),
            from_user=sender, message=msg, answer=AsyncMock(),
        )

    async def test_local_endpoint_discovers_model_and_only_sends_lead_text(self):
        url = self.model_url()
        await self.store.set("lead_ai_url", f"{url}/v1/chat/completions")
        with patch.dict("os.environ", {"LEAD_AI_API_KEY": "test-key"}):
            model, reply = await self.control.lead_ai.suggest("سرویس رایگان دارید؟")
        self.assertEqual(model, "local-qwen")
        self.assertEqual(reply, self.reply)
        self.assertEqual(self.endpoint.calls[0], ("/v1/models", "Bearer test-key", None))
        path, auth, payload = self.endpoint.calls[1]
        self.assertEqual(path, "/v1/chat/completions")
        self.assertEqual(auth, "Bearer test-key")
        self.assertEqual(payload["model"], "local-qwen")
        self.assertEqual(payload["messages"][1], {"role": "user", "content": "سرویس رایگان دارید؟"})
        self.assertFalse(payload["stream"])

    async def test_final_reply_isolated_when_opening_reasoning_tag_is_implicit(self):
        await self.store.set("lead_ai_url", self.model_url())
        self.endpoint.reasoning_content = "separate model reasoning"
        self.endpoint.completion = (200, f"prior deliberation</think>\n\n{self.reply}")
        _, body = await self.control.lead_ai.suggest("کنترل کیفیت")
        self.assertEqual(body, self.reply)

    async def test_reasoning_only_and_truncated_completion_cannot_be_reviewed(self):
        await self.store.set("lead_ai_url", self.model_url())
        for finish, body in (
            ("stop", "Okay, so the user provided a VPN offer."),
            ("stop", "<think>deliberation without a final response"),
            ("stop", "تحلیل: باید به کاربر جواب بدهم."),
            ("length", f"</think>{self.reply}"),
        ):
            with self.subTest(finish=finish, body=body):
                self.endpoint.finish_reason = finish
                self.endpoint.completion = (200, body)
                with self.assertRaises(herald.LeadAIError):
                    await self.control.lead_ai.suggest("کنترل کیفیت", for_review=True)

    async def test_generic_reply_cannot_repeat_unverified_commercial_claims(self):
        await self.store.set("lead_ai_url", self.model_url())
        for claim in ("این سرویس تخفیف دارد.", "قیمت ۱۵۰ هزار تومنه.", "این سرویس رایگانه."):
            with self.subTest(claim=claim):
                self.endpoint.completion = (200, claim)
                with self.assertRaises(herald.LeadAIError):
                    await self.control.lead_ai.suggest(claim, history=claim, guidance=claim, for_review=True)
        self.endpoint.completion = (200, "قیمت ۱۵۰ هزار تومنه.")
        await self.store.set("lead_ai_context", "قیمت ۱۵۰ هزار تومنه.")
        _, body = await self.control.lead_ai.suggest("قیمت چنده؟", for_review=True)
        self.assertEqual(body, self.endpoint.completion[1])

    async def test_catalog_choice_accepts_only_the_expected_json_field(self):
        await self.store.set("lead_ai_url", self.model_url())
        for value in ('{"choice": 2, "extra": true}', '{"choice": true}', '{"choice": 3}', "{invalid"):
            with self.subTest(value=value):
                self.endpoint.completion = (200, value)
                reply = await self.control.lead_ai.choose_reply_option("قیمت", ("اول", "دوم"), "فروش", "catalog")
                self.assertEqual(reply, ("catalog", "اول"))
        self.endpoint.completion = (200, '{"choice": 2}')
        reply = await self.control.lead_ai.choose_reply_option("قیمت", ("اول", "دوم"), "فروش", "catalog")
        self.assertEqual(reply, ("local-qwen", "دوم"))

    async def test_review_rechecks_older_drafts_against_current_facts(self):
        await self.enable_auto_review()
        await self.store.update_lead(self.group_id, self.lead_msg_id, report_msg_id=self.report_id)
        await self.store.mark_lead_reported(self.group_id, self.lead_msg_id, queue_ai=True)
        row = await self.queued_review()
        await self.store.ex(
            "UPDATE ai_reply_reviews SET scope='general', state='ready', draft=?, admin_msg_id=? WHERE id=?",
            ("این سرویس تخفیف دارد.", self.preview_id, row["id"]),
        )
        callback = self.review_callback("send", row["id"], message_id=self.preview_id)
        await self.control.feed_callback(callback)
        self.assertIn("تأیید نشده", callback.answer.await_args.args[0])
        self.mgr.send_reply.assert_not_awaited()

    async def test_panel_requires_endpoint_and_off_prevents_model_calls(self):
        panel = self.control.panel
        self.assertTrue((await panel.r_setn(None, ["lead_ai", "1"])).alert)
        url = self.model_url()
        _, done = await panel._take_lead_ai_url(SimpleNamespace(text=url), "")
        self.assertTrue(done)
        self.assertFalse((await panel.r_setn(None, ["lead_ai", "1"])).alert)
        panel_view = await panel.v_setcat("ai")
        self.assertIn(f"{url}/v1", panel_view.text)
        await panel.r_setn(None, ["lead_ai", "-1"])
        await self.control.feed_callback(self.callback("ai"))
        self.assertEqual(self.endpoint.calls, [])
        self.mgr.send_reply.assert_not_called()
        restored = herald.Settings(self.store, self.cfg)
        await restored.load()
        self.assertEqual(restored.get("lead_ai"), 0)

    async def test_draft_requires_same_operator_and_sends_once(self):
        await self.store.set("lead_ai_url", self.model_url())
        await self.settings.set("lead_ai", 1)
        generate = self.callback("ai")
        await self.control.feed_callback(generate)
        self.mgr.send_reply.assert_not_called()
        self.assertIn(self.reply, generate.message.reply.await_args.args[0])
        wrong_operator = self.callback("ais", self.preview_id, user_id=2)
        await self.control.feed_callback(wrong_operator)
        self.mgr.send_reply.assert_not_called()
        confirm = self.callback("ais", self.preview_id)
        await self.control.feed_callback(confirm)
        await self.control.feed_callback(confirm)
        self.assertEqual(self.mgr.send_reply.await_count, 1)
        args, kwargs = self.mgr.send_reply.await_args
        self.assertEqual((args[0]["group_id"], args[0]["msg_id"]), (self.group_id, self.lead_msg_id))
        self.assertEqual(args[1:], (self.reply, "g"))
        self.assertEqual(kwargs, {"plain": True, "delivery_ids": None, "used_mode": []})
        self.assertEqual(len(await self.store.lead_replies(self.group_id, self.lead_msg_id)), 1)

    async def test_model_errors_and_redirects_never_send_a_lead_reply(self):
        url = self.model_url()
        await self.settings.set("lead_ai", 1)
        await self.store.set("lead_ai_url", f"{url}/redirect")
        failed = self.callback("ai")
        await self.control.feed_callback(failed)
        self.assertEqual([entry[0] for entry in self.endpoint.calls], ["/redirect/models"])
        self.assertIn("302", failed.message.reply.await_args.args[0])

        await self.store.set("lead_ai_url", url)
        self.endpoint.completion = (200, "برای اطلاعات بیشتر به https://example.de بروید.")
        await self.control.feed_callback(failed)
        self.assertIn("لینک دارد", failed.message.reply.await_args.args[0])
        self.assertEqual(self.control._ai_drafts, {})
        self.mgr.send_reply.assert_not_called()

    async def test_switch_off_after_draft_prevents_confirmation(self):
        await self.store.set("lead_ai_url", self.model_url())
        await self.settings.set("lead_ai", 1)
        await self.control.feed_callback(self.callback("ai"))
        await self.control.panel.r_setn(None, ["lead_ai", "-1"])
        await self.control.feed_callback(self.callback("ais", self.preview_id))
        self.assertEqual(self.control._ai_drafts, {})
        self.mgr.send_reply.assert_not_called()

    async def test_business_context_from_panel_overrides_environment_and_can_be_cleared(self):
        panel = self.control.panel
        facts = "لحن دوستانه\nپشتیبانی تا ساعت ۲۰"
        with patch.dict("os.environ", {"LEAD_AI_CONTEXT": "اطلاعات قبلی"}):
            self.assertEqual(await self.control.lead_ai.business_context(), "اطلاعات قبلی")
            view, done = await panel._take_lead_ai_context(SimpleNamespace(text=facts), "")
            self.assertTrue(done)
            self.assertIn("ثبت شده", view.text)
            self.assertEqual(await self.control.lead_ai.business_context(), facts)
            await panel._take_lead_ai_context(SimpleNamespace(text="-"), "")
            self.assertEqual(await self.control.lead_ai.business_context(), "")

    async def test_explicit_campaign_selection_sends_only_its_context_and_business_facts(self):
        await self.store.set("lead_ai_url", self.model_url())
        await self.settings.set("lead_ai", 1)
        panel = self.control.panel
        vpn = await self.store.add_text("اد اول")
        other = await self.store.add_text("اد دوم")
        business = "لحن دوستانه و پشتیبانی تا ساعت ۲۰"
        vpn_facts = "اطلاعات وی‌پی‌ان\nهدف پیشنهاد نسخه آزمایشی"
        other_facts = "اطلاعات اشتراک دوم\nهدف معرفی پلن ماهانه"
        await panel._take_lead_ai_context(SimpleNamespace(text=business), "")
        view, done = await panel._take_lead_ai_context(SimpleNamespace(text=vpn_facts), str(vpn))
        self.assertTrue(done)
        self.assertIn("اطلاعات و هدف تبلیغ: ثبت شده", view.text)
        await panel._take_lead_ai_context(SimpleNamespace(text=other_facts), str(other))

        await self.control.feed_callback(self.callback("aip", arg=0))
        buttons = self.bot.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertIn(f"ld:ai:{self.group_id}:{self.lead_msg_id}:{vpn}",
                      {button.callback_data for row in buttons for button in row})
        self.assertEqual(self.endpoint.calls, [])

        await self.control.feed_callback(self.callback("ai", arg=other))
        system, message = self.endpoint.calls[-1][2]["messages"]
        self.assertIn(business, system["content"])
        self.assertIn(other_facts, system["content"])
        self.assertNotIn(vpn_facts, system["content"])
        self.assertEqual(message["content"], "سرویس رایگان دارید؟")

        await self.control.feed_callback(self.callback("ai", arg=0))
        system = self.endpoint.calls[-1][2]["messages"][0]["content"]
        self.assertIn(business, system)
        self.assertNotIn(other_facts, system)
        self.mgr.send_reply.assert_not_called()

    async def test_direct_ad_question_is_attributed_and_uses_its_context(self):
        await self.store.set("lead_ai_url", self.model_url())
        await self.settings.set("lead_ai", 1)
        ad = await self.store.add_text("اشتراک ابزار طراحی")
        await self.store.set_text_ai_context(ad, "توضیحات ابزار طراحی")
        await self.store.upsert_group(self.group_id, "گروه واقعی", None, 200, 1)
        await self.store.log_post(self.group_id, ad, True, msg_id=42)
        poster = herald.Poster(AsyncMock(), self.store, self.cfg, self.settings, account_id=1)
        self.lead_msg_id = 24
        msg = SimpleNamespace(
            id=self.lead_msg_id, sender_id=345, message="قیمت",
            reply_to=SimpleNamespace(reply_to_msg_id=42, reply_to_peer_id=None),
        )
        get_sender = AsyncMock(return_value=SimpleNamespace(bot=False, first_name="مشتری"))
        await poster._radar(self.group_id, msg, get_sender)
        lead = await self.store.lead(self.group_id, self.lead_msg_id)
        self.assertEqual(lead["ad_text_id"], ad)
        self.assertEqual(lead["category"], "ad_reply")
        await self.control.feed_callback(self.callback("ai"))
        self.assertIn("توضیحات ابزار طراحی", self.endpoint.calls[-1][2]["messages"][0]["content"])

        msg.id = 25
        msg.reply_to.reply_to_peer_id = herald.tl_types.PeerChannel(9999)
        await poster._radar(self.group_id, msg, get_sender)
        self.assertIsNone(await self.store.lead(self.group_id, msg.id))


    async def test_ai_routes_existing_report_without_ad_and_uses_only_selected_business(self):
        await self.store.set("lead_ai_url", self.model_url())
        await self.settings.set("lead_ai", 1)
        await self.store.set("lead_ai_context", "لحن دوستانه")
        panel = self.control.panel
        _, done = await panel._take_lead_ai_business(SimpleNamespace(
            text="وی‌پی‌ان\nسؤال دربارهٔ کانفیگ و تست\nپلن وی‌پی‌ان دارای نسخه آزمایشی است."
        ), "0")
        self.assertTrue(done)
        await panel._take_lead_ai_business(SimpleNamespace(
            text="ابزار طراحی\nسؤال دربارهٔ اشتراک برنامه طراحی\nاشتراک طراحی ماهانه است."
        ), "0")
        businesses = await self.store.lead_ai_businesses()
        self.endpoint.routing_choice = str(businesses[0]["id"])
        lead = await self.store.lead(self.group_id, self.lead_msg_id)
        self.assertIsNone(lead["ad_text_id"])

        generated = self.callback("ai")
        await self.control.feed_callback(generated)
        requests = [payload for _, _, payload in self.endpoint.calls if payload is not None]
        self.assertEqual(len(requests), 2)
        route_prompt, lead_message = requests[0]["messages"]
        self.assertIn("سؤال دربارهٔ کانفیگ و تست", route_prompt["content"])
        self.assertIn("سؤال دربارهٔ اشتراک برنامه طراحی", route_prompt["content"])
        self.assertNotIn("اشتراک طراحی ماهانه است.", route_prompt["content"])
        self.assertEqual(lead_message["content"], "سرویس رایگان دارید؟")
        answer = requests[1]["messages"][0]["content"]
        self.assertIn("لحن دوستانه", answer)
        self.assertIn("پلن وی‌پی‌ان دارای نسخه آزمایشی است.", answer)
        self.assertNotIn("اشتراک طراحی ماهانه است.", answer)
        self.assertIn("وی‌پی‌ان", generated.message.reply.await_args.args[0])
        self.mgr.send_reply.assert_not_called()

    async def test_invalid_business_choice_requires_manual_selection_before_drafting(self):
        await self.store.set("lead_ai_url", self.model_url())
        await self.settings.set("lead_ai", 1)
        await self.store.save_lead_ai_business(0, "وی‌پی‌ان", "کانفیگ و اتصال", "شرایط سرویس وی‌پی‌ان")
        business, = await self.store.lead_ai_businesses()
        self.endpoint.routing_choice = "9999"

        await self.control.feed_callback(self.callback("ai"))
        requests = [payload for _, _, payload in self.endpoint.calls if payload is not None]
        self.assertEqual(len(requests), 1)
        self.assertFalse(self.control._ai_drafts)
        buttons = self.bot.edit_message_text.await_args.kwargs["reply_markup"].inline_keyboard
        self.assertIn(f"ld:ab:{self.group_id}:{self.lead_msg_id}:{business['id']}",
                      {button.callback_data for row in buttons for button in row})
        await self.control.feed_callback(self.callback("ab", arg=business["id"]))
        answer = self.endpoint.calls[-1][2]["messages"][0]["content"]
        self.assertIn("شرایط سرویس وی‌پی‌ان", answer)
        self.assertTrue(self.control._ai_drafts)
        self.mgr.send_reply.assert_not_called()


    async def test_panel_rule_reports_other_product_and_picks_its_tone_without_reclassification(self):
        await self.store.set("lead_ai_url", self.model_url())
        await self.settings.set("lead_ai", 1)
        await self.store.save_lead_ai_business(0, "ابزار طراحی", "درخواست اشتراک طراحی", "اشتراک ماهانه داریم.")
        business, = await self.store.lead_ai_businesses()
        panel = self.control.panel
        _, terms_saved = await panel._take_lead_rule_field(
            SimpleNamespace(text="اشتراک طراحی | creative tools"), str(business["id"]), "lead_terms",
        )
        _, tone_saved = await panel._take_lead_rule_field(
            SimpleNamespace(text="رسمی و کوتاه"), str(business["id"]), "tone",
        )
        self.assertTrue(terms_saved and tone_saved)
        await self.store.upsert_group(self.group_id, "گروه واقعی", None, 200, 1)
        self.lead_msg_id = 36
        message = SimpleNamespace(id=self.lead_msg_id, sender_id=339, message="اشتراک طراحی دارید؟")
        sender = AsyncMock(return_value=SimpleNamespace(bot=False, first_name="مشتری"))
        poster = herald.Poster(AsyncMock(), self.store, self.cfg, self.settings, account_id=1)
        await poster._radar(self.group_id, message, sender)
        lead = await self.store.lead(self.group_id, self.lead_msg_id)
        self.assertEqual(lead["business_id"], business["id"])
        self.assertEqual(lead["business_name"], "ابزار طراحی")
        self.assertEqual(lead["category"], "business")

        await self.control.feed_callback(self.callback("ai"))
        requests = [payload for _, _, payload in self.endpoint.calls if payload is not None]
        self.assertEqual(len(requests), 1)
        self.assertIn("اشتراک ماهانه داریم.", requests[0]["messages"][0]["content"])
        self.assertIn("رسمی و کوتاه", requests[0]["messages"][0]["content"])
        self.mgr.send_reply.assert_not_called()

    async def test_rule_phrase_boundaries_and_disable_refresh_the_radar(self):
        await self.store.save_lead_ai_business(0, "ابزار", "درخواست ابزار", "اطلاعات سرویس")
        business, = await self.store.lead_ai_businesses()
        await self.store.set_lead_ai_business_field(business["id"], "lead_terms", "C++\ntelegram premium")
        self.assertEqual(self.store.matching_lead_businesses("c++ دارید?"), [business["id"]])
        self.assertEqual(self.store.matching_lead_businesses("telegram premiumplus دارید?"), [])
        self.assertEqual(self.store.matching_lead_businesses("cqq دارید?"), [])
        await self.store.disable_lead_ai_business(business["id"])
        self.assertEqual(self.store.matching_lead_businesses("c++ دارید?"), [])

    async def enable_auto_review(self):
        self.cfg.control_chat_id = 1
        self.bot.send_message.return_value = SimpleNamespace(message_id=self.preview_id)
        await self.store.set("lead_ai_url", self.model_url())
        await self.settings.set("lead_ai", 1)
        await self.settings.set("lead_ai_auto", 1)

    async def queued_review(self):
        return (await self.store.q("SELECT * FROM ai_reply_reviews WHERE state='queued' ORDER BY id"))[0]

    def review_callback(self, action, review_id, *, user_id=1, chat_id=1, message_id=91):
        return SimpleNamespace(
            data=f"ar:{action}:{review_id}", from_user=SimpleNamespace(id=user_id, first_name="Admin", last_name=""),
            message=SimpleNamespace(chat=SimpleNamespace(id=chat_id, type="private"), message_id=message_id),
            answer=AsyncMock(),
        )

    async def test_automatic_draft_survives_restart_and_requires_authorized_approval(self):
        await self.enable_auto_review()
        await self.store.update_lead(self.group_id, self.lead_msg_id, report_msg_id=self.report_id)
        await self.store.mark_lead_reported(self.group_id, self.lead_msg_id, queue_ai=True)
        await self.store.mark_lead_reported(self.group_id, self.lead_msg_id, queue_ai=True)
        review = await self.queued_review()
        await self.control.make_queued_ai_review(review)
        self.assertIn(self.reply, self.bot.send_message.await_args.args[1])
        self.mgr.send_reply.assert_not_called()
        restored = herald.Control(self.bot, self.store, self.cfg, self.mgr)
        await restored.feed_callback(self.review_callback("send", review["id"], user_id=2))
        await restored.feed_callback(self.review_callback("send", review["id"], message_id=99))
        self.mgr.send_reply.assert_not_called()
        await asyncio.gather(*(restored.feed_callback(self.review_callback("send", review["id"])) for _ in range(2)))
        self.assertEqual(self.mgr.send_reply.await_count, 1)
        saved, = await self.store.q("SELECT draft, state, feedback, reviewer_id FROM ai_reply_reviews")
        self.assertEqual(tuple(saved), (self.reply, "sent", "approved", 1))

    async def test_negative_feedback_is_saved_and_reused_without_sharing_text(self):
        await self.enable_auto_review()
        await self.store.update_lead(self.group_id, self.lead_msg_id, report_msg_id=self.report_id)
        await self.store.mark_lead_reported(self.group_id, self.lead_msg_id, queue_ai=True)
        self.endpoint.completion = (200, "متن نامناسب شامل https://example.invalid/private")
        review = await self.queued_review()
        await self.control.make_queued_ai_review(review)
        markup = self.bot.send_message.await_args.kwargs["reply_markup"]
        self.assertEqual([b.text for row in markup.inline_keyboard for b in row], ["👎 نامناسب", "✍️ جواب خودم"])
        await self.control.feed_callback(self.review_callback("send", review["id"]))
        await self.control.feed_callback(self.review_callback("reject", review["id"]))
        reason = self.review_callback("reason", review["id"])
        reason.data += ":fact"
        await self.control.feed_callback(reason)
        self.mgr.send_reply.assert_not_called()
        saved, = await self.store.q("SELECT draft, state, feedback FROM ai_reply_reviews")
        self.assertEqual(tuple(saved), (self.endpoint.completion[1], "rejected", "fact"))
        other = dict(review, sender_id=999)
        guidance, examples = await self.control.ai_review_context(other, "general")
        self.assertIn("واقعیت‌های تأییدشده", guidance)
        self.assertEqual(examples, "")
        _, examples = await self.control.ai_review_context(review, "general")
        self.assertIn("پیش‌نویس ردشده", examples)

    async def test_draft_can_be_sent_later_when_both_destinations_are_closed(self):
        await self.enable_auto_review()
        await self.store.update_lead(self.group_id, self.lead_msg_id, report_msg_id=self.report_id)
        await self.store.mark_lead_reported(self.group_id, self.lead_msg_id, queue_ai=True)
        review = await self.queued_review()
        await self.control.make_queued_ai_review(review)
        for error in (herald.GROUP_WRITE_CLOSED, herald.GROUP_STOPPED, herald.PRIVATE_REPLY_PERMISSION_REQUIRED):
            with self.subTest(error):
                self.mgr.send_reply.reset_mock()
                self.mgr.send_reply.return_value = error
                await self.control.feed_callback(self.review_callback("private", review["id"]))
                self.assertEqual(self.mgr.send_reply.await_args.args[2], "p")
                saved, = await self.store.q("SELECT state FROM ai_reply_reviews")
                self.assertEqual(saved["state"], "ready")
                self.assertIn(error, self.bot.send_message.await_args.args[1])

    async def test_new_private_message_invalidates_an_older_draft(self):
        await self.enable_auto_review()
        sender = SimpleNamespace(id=123, username="customer")
        peer = types.InputPeerUser(123, 1)
        client = SimpleNamespace(get_input_entity=AsyncMock(return_value=peer),
                                 get_messages=AsyncMock(return_value=[]), send_message=AsyncMock())
        self.mgr.posters[2] = SimpleNamespace(online=True, client=client, reply_guard=lambda: '', sending=nullcontext)
        await self.store.record_ai_dm(2, 20, sender, "مشتری", "سلام", queue_ai=True)
        first = await self.queued_review()
        await self.control.make_queued_ai_review(first)
        await self.store.record_ai_dm(2, 21, sender, "مشتری", "قیمت چقدره؟", queue_ai=True)
        await self.control.feed_callback(self.review_callback("send", first["id"]))
        client.send_message.assert_not_called()
        second = await self.queued_review()
        await self.control.make_queued_ai_review(second)
        client.get_messages.return_value = [SimpleNamespace(id=21, out=False, message="قیمت چقدره؟")]
        await self.control.feed_callback(self.review_callback("send", second["id"]))
        client.send_message.assert_awaited_once_with(peer, self.reply, reply_to=21, parse_mode=None, link_preview=False)
        states = await self.store.q("SELECT state FROM ai_reply_reviews ORDER BY id")
        self.assertEqual([r["state"] for r in states], ["obsolete", "sent"])


if __name__ == "__main__":
    unittest.main()
