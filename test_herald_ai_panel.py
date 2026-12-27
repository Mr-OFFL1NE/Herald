import base64
import os
import stat
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import AsyncMock, patch

import herald
import herald_ai as ai
import herald_ai_panel
from herald_ai_service import MAX_TEMPLATE_BYTES, Service


class AIPanelTests(unittest.IsolatedAsyncioTestCase):
    OWNER, FULL_ADMIN, LIMITED, STRANGER = 10, 11, 12, 13
    NOW = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)
    SECRET = "a1b2" * 8

    async def asyncSetUp(self):
        env = patch.dict(os.environ, {"HERALD_VPN_CATALOG": ""})
        env.start()
        self.addCleanup(env.stop)
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.key_path = root / "venice.key"
        self.prompt_path = root / "default.txt"
        self.prompt_path.write_bytes(b"Default template\r\n")
        self.store = herald.Store(":memory:")
        self.addCleanup(self.store.close)
        self.store.local_day = lambda: self.NOW.date().isoformat()
        await ai.ensure_schema(self.store)
        self.cfg = herald.Config()
        self.cfg.control_chat_id = self.OWNER
        self.cfg.admin_ids = [self.OWNER, self.FULL_ADMIN]
        self.cfg.lead_chat_id = -10001
        settings = herald.Settings(self.store, self.cfg)
        await settings.load()
        self.bot = AsyncMock(spec=herald.Bot)
        self.bot.download.side_effect = self.download
        self.client = AsyncMock()
        self.client.chat.return_value = {
            "id": "test-call",
            "choices": [{"message": {"content": "پاسخ <آزمایشی>"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 1000, "completion_tokens": 20},
        }
        self.service = Service(
            self.store, key_path=self.key_path, prompt_path=self.prompt_path,
            client_factory=lambda *_: self.client, now_fn=self.NOW.timestamp,
        )
        self.control = herald.Control(
            self.bot, self.store, self.cfg, herald.Accounts(self.store, self.cfg, settings),
            ai_service=self.service,
        )

    @staticmethod
    async def download(message, *, destination):
        destination.write_bytes(message._raw)

    async def press(self, data, user=None, chat=None):
        self.bot.edit_message_text.reset_mock()
        user = user or self.OWNER
        answer = AsyncMock()
        message = herald.Message(self.bot, 50, herald.TgChat.of(chat or user))
        await self.control.feed_callback(herald.CallbackQuery(data, herald.TgUser(user), message, answer=answer))
        shown = self.bot.edit_message_text.await_args
        if shown is None:
            return "", [], answer
        kb = shown.kwargs["reply_markup"]
        return shown.args[0], kb.inline_keyboard if kb else [], answer

    async def enter(self, text=None, *, file=None, metadata=None):
        self.bot.send_message.reset_mock()
        message = herald.Message(
            self.bot, 51, herald.TgChat(self.OWNER), herald.TgUser(self.OWNER), text,
            image=metadata, raw=file, reply_to=50,
        )
        await self.control.feed_message(message)
        return self.bot.send_message.await_args.args[1]

    async def job(self, msg_id, state, *, created=None):
        created = created or self.NOW
        await ai.claim_lead(self.store, -1000, msg_id, 1, now_iso=created.isoformat(), expires_iso=created.isoformat())
        await ai.set_job(self.store, -1000, msg_id, state=state, updated_at=created.isoformat())

    async def review(self, msg_id, state, *, scope="ai:v1", created=None, incoming=None, draft="پیش‌نویس",
                     sent=None, feedback=None):
        created = (created or self.NOW).isoformat()
        result = await self.store.ex(
            "INSERT INTO ai_reply_reviews(kind,account_id,peer_id,message_id,sender_id,incoming,scope,state,draft,"
            "created_at,reviewed_at,sent_body,feedback) VALUES('lead',1,-1000,?,?,?,?,?,?,?,?,?,?)",
            (msg_id, msg_id + 100, incoming or f"پیام {msg_id}", scope, state, draft, created, created, sent, feedback),
        )
        return result.lastrowid

    async def usage(self, at, cost):
        day = (at + timedelta(hours=self.store.tz_offset)).date().isoformat()
        with patch.object(ai, "_utcnow", return_value=at.isoformat()):
            await ai.record_usage(
                self.store, day=day, month=day[:7], prompt_version="v1", model=ai.DEFAULT_MODEL,
                request_id=None, purpose="reply", usage={"prompt_tokens": 1_000_000, "cache_read_tokens": 500_000,
                                                        "cache_write_1h_tokens": 1000, "completion_tokens": 20_000},
                cost=cost,
            )

    async def test_home_and_cache_show_ledger_and_attribution(self):
        await self.service.set_setting("enabled", True)
        await self.service.set_setting("daily_cap", 0.075)
        await self.service.set_setting("monthly_cap", 0.2)
        ai.write_key(self.key_path, self.SECRET)
        _, version = await self.service.system_prompt()
        await ai.note_cache(self.store, "cache", ai.DEFAULT_MODEL, version, now_epoch=self.NOW.timestamp() - 600)
        await self.usage(self.NOW, 0.06)
        await self.usage(self.NOW - timedelta(days=2), 0.04)
        for msg_id, state in enumerate(("suggested", "no_reply", "sent", "suggested", "failed", "queued"), 1):
            await self.job(msg_id, state)
        await self.job(9, "no_reply", created=self.NOW - timedelta(days=1))
        await self.review(4, "rejected")
        for msg_id, admin_id in ((3, 0), (7, self.OWNER)):
            review = await self.review(msg_id, "sent")
            with patch.object(herald, "utcnow", return_value=self.NOW.isoformat()):
                await self.store.add_admin_answer(
                    review_id=review, admin_id=admin_id, admin_name="Answerer", account_id=1, kind="lead",
                    sender_id=msg_id + 100, topic="manual", incoming="پیام", draft="پیش‌نویس", body="پاسخ",
                    own=0, mode="g", ok=1,
                )
            await self.store.ex("INSERT INTO ai_vpn_purchases VALUES(?,?,?)",
                                (review, msg_id, (self.NOW + timedelta(hours=1)).isoformat()))

        _, herald_rows, _ = await self.press("h:home", user=self.FULL_ADMIN)
        self.assertIn(("🧠 مدیریت هوش مصنوعی", "ai:home"),
                      [(b.text, b.callback_data) for row in herald_rows for b in row])
        home, rows, _ = await self.press("ai:home", user=self.FULL_ADMIN)
        self.assertEqual([[(b.text, b.callback_data) for b in row] for row in rows], [
            [("🟡 حالت پاسخ‌دهی", "ai:mode"), ("🟢 روشن", "ai:toggle")],
            [("📝 پرامپت", "ai:prompt"), ("⚡ کش و هزینه", "ai:cache")],
            [("📊 تاریخچه", "ai:history"), ("⚙️ تنظیمات", "ai:settings")],
            [("🔄 بروزرسانی", "ai:home"), ("🔙 بازگشت", "h:home")],
        ])
        for part in (
            ai.DEFAULT_MODEL, "🟡 پیشنهاد پاسخ", "🔑 کلید API 🟢 ذخیره شده", "🔌 اتصال 🟡 آزمایش نشده",
            "📥 دریافتی <b>۶</b>", "🤖 پیشنهادی <b>۱</b>", "🔇 NO_REPLY <b>۱</b>",
            "✅ تأیید/ارسال <b>۱</b>", "❌ ردشده <b>۱</b>", "⚠️ خطا <b>۱</b>",
            "⚡ کش 🟢 فعال · ⏳ <b>۵۰ دقیقه مانده</b>",
            "صرفه‌جویی امروز <b>۴۵٫۵٪</b>  ▰▰▱▱▱",
            "سقف روزانه <b>$۰٫۰۶۰۰۰۰</b> / <b>$۰٫۰۷۵۰۰۰</b>  ▰▰▰▰▱",
            "سقف ماهانه <b>$۰٫۱۰۰۰۰۰</b> / <b>$۰٫۲۰۰۰۰۰</b>  ▰▰▰▱▱",
            "خریداران هوش مصنوعی <b>۱</b>", "سهم از خریداران منتسب <b>۵۰٫۰٪</b>  ▰▰▰▱▱",
        ):
            self.assertIn(part, home)
        self.assertNotIn(self.SECRET, home)

        cache, _, _ = await self.press("ai:cache")
        for part in (
            version, "۲۴ ساعت اخیر", "درخواست‌ها <b>۱</b>", "<b>۵۰۰٬۰۰۰</b>", "<b>۱٬۰۰۰</b>",
            "هزینهٔ واقعی <b>$۰٫۰۶۰۰۰۰</b>", "تخمین بدون کش <b>$۰٫۱۱۰۰۰۰</b>",
            "صرفه‌جویی <b>۴۵٫۵٪</b>  ▰▰▱▱▱", "هزینهٔ ۷ روز اخیر", "<code>▁▁▁▁▆▁█</code>",
        ):
            self.assertIn(part, cache)

    async def test_cost_chart_groups_local_days_and_limits_the_window(self):
        cache, _, _ = await self.press("ai:cache")
        self.assertIn("<code>▁▁▁▁▁▁▁</code>", cache)

        # With UTC+03:30, the seven-day window starts on Dec 20 at 20:30 UTC.
        start = (self.NOW - timedelta(days=7)).replace(hour=20, minute=30)
        await self.usage(start - timedelta(minutes=1), 0.20)
        await self.usage(start, 0.02)
        await self.usage(start + timedelta(hours=5), 0.04)
        await self.usage(start + timedelta(days=6), 0.03)
        await self.usage(start + timedelta(days=7), 0.40)
        cache, _, _ = await self.press("ai:cache")
        self.assertIn("<code>█▁▁▁▁▁▅</code>", cache)
        self.assertIn("بیشترین هزینهٔ روزانه <b>$۰٫۰۶۰۰۰۰</b>", cache)

    async def test_toggle_and_mode_confirmation(self):
        await self.job(1, "suggested")
        await self.review(1, "ready")
        mode, _, _ = await self.press("ai:mode")
        self.assertIn("حالت فعلی <b>🟡 پیشنهاد پاسخ</b>", mode)
        _, _, denied = await self.press("ai:mode:auto!")
        self.assertTrue(denied.await_args.args[1])
        mode, _, _ = await self.press("ai:mode:auto")
        self.assertIn("⚠️ تأیید حالت خودکار", mode)
        self.assertEqual((await self.service.settings())["mode"], "suggest")
        await self.press("ai:mode:auto!", self.FULL_ADMIN)
        self.assertEqual((await self.service.settings())["mode"], "suggest")
        mode, rows, _ = await self.press("ai:mode:auto!")
        self.assertIn("حالت فعلی <b>🟢 پاسخ خودکار</b>", mode)
        self.assertEqual([b.text for row in rows for b in row], ["🟡 پیشنهاد پاسخ", "🟢 پاسخ خودکار", "🔙 بازگشت"])
        self.assertEqual(await self.store.get("ai_send_mode"), "auto")
        await self.press("ai:mode:suggest")
        self.assertEqual(await self.store.get("ai_send_mode"), "suggest")
        await self.control.st.set("lead_ai", 1)
        await self.control.st.set("lead_ai_auto", 1)
        for enabled in (True, False):
            home, rows, toast = await self.press("ai:toggle")
            self.assertIn("شد", toast.await_args.args[0])
            self.assertEqual(rows[0][1].text, "🟢 روشن" if enabled else "🔴 خاموش")
            self.assertIn(f"<b>{rows[0][1].text}</b>", home)
            self.assertEqual(self.control._ai_new_on, enabled)
            self.assertEqual(await self.store.get("ai_new_enabled"), str(int(enabled)))
            self.assertEqual((self.control.st.get("lead_ai"), self.control.st.get("lead_ai_auto")),
                             (0, 0) if enabled else (1, 1))
        row, = await self.store.q("SELECT state FROM ai_reply_reviews")
        self.assertEqual(row["state"], "ready")

    async def test_secret_and_settings_inputs(self):
        prompt, _, _ = await self.press("ai:input:ai_key")
        self.assertIn("کلید API", prompt)
        saved = await self.enter(self.SECRET)
        self.assertIn("ذخیره شده", saved)
        self.assertNotIn(self.SECRET, saved)
        self.assertIn((self.OWNER, 51), [call.args for call in self.bot.delete_message.await_args_list])
        self.assertEqual(self.key_path.read_text(), self.SECRET)
        self.assertEqual(stat.S_IMODE(self.key_path.stat().st_mode), 0o600)
        self.assertFalse(await self.store.q("SELECT 1 FROM settings WHERE value=?", (self.SECRET,)))
        for setting, text, stored in (("model", "custom<model>", "custom<model>"),
                                      ("monthly_cap", "۲٫۷۵", "2.75"), ("daily_cap", "0.15", "0.15")):
            await self.press(f"ai:input:ai_{setting}")
            shown = await self.enter(text)
            self.assertNotIn(self.SECRET, shown)
            self.assertEqual(await self.store.get(f"ai_{setting}"), stored)
        shown, _, _ = await self.press("ai:settings:thinking")
        self.assertIn("custom&lt;model&gt;", shown)
        self.assertIn("🧠 تفکر <b>🟢 روشن</b>", shown)

    async def test_prompt_text_document_download_and_rollback(self):
        initial, _, _ = await self.press("ai:prompt")
        _, old_version = await self.service.system_prompt()
        self.assertIn(f"نسخهٔ فعال <b>{old_version}</b>", initial)
        self.assertIn("⚡ کش 🟡 هنوز ایجاد نشده", initial)
        await ai.note_cache(self.store, "old-cache", ai.DEFAULT_MODEL, old_version, now_epoch=self.NOW.timestamp())
        text = "  قالب اول\r\n"
        await self.press("ai:input:ai_prompt")
        self.assertIn("ذخیره شد", await self.enter(text))
        self.assertEqual(await self.store.get("ai_prompt_template"), text)
        _, text_version = await self.service.system_prompt()
        self.assertNotEqual(old_version, text_version)
        row, = await self.store.q("SELECT state FROM ai_cache")
        self.assertEqual(row["state"], "stale")

        uploaded = "قالب فایل\r\n  \r\n".encode()
        await self.press("ai:input:ai_prompt")
        for metadata, body in ((("prompt.md", 2), b"xx"), (("prompt.txt", MAX_TEMPLATE_BYTES + 1), b"x"),
                               (("prompt.txt", 1), b"\xff"), (("prompt.txt", 1), b"x" * (MAX_TEMPLATE_BYTES + 1))):
            self.assertIn("❌", await self.enter(file=body, metadata=metadata))
            self.assertEqual(await self.service.template(), text)
        self.assertIn("ذخیره شد", await self.enter(file=uploaded, metadata=("prompt.TXT", len(uploaded))))
        _, file_version = await self.service.system_prompt()
        self.assertNotEqual(file_version, text_version)
        await self.press("ai:prompt:download")
        chat_id, document = self.bot.send_document.await_args.args
        self.assertEqual((chat_id, document.filename, document.data), (self.OWNER, "herald_ai_prompt.txt", uploaded))
        await self.press("ai:prompt:previous")
        self.assertEqual(await self.service.template(), text)
        self.assertEqual((await ai.active_prompt(self.store))["version"], text_version)
        rows = await self.store.q("SELECT version,body FROM ai_prompt_templates ORDER BY rowid")
        self.assertEqual([tuple(row) for row in rows], [
            (old_version, "Default template\r\n"), (text_version, text),
            (file_version, uploaded.decode()), (text_version, text),
        ])

    async def test_sample_and_connection_work_off_with_budget_and_key_guards(self):
        with self.assertRaisesRegex(ai.AIError, "خاموش"):
            await self.service.test_connection()
        shown, _, _ = await self.press("ai:settings:test")
        self.assertIn("ناموفق", shown)
        self.assertIn("🔌 اتصال <b>🔴 ناموفق</b>", shown)
        self.client.chat.assert_not_awaited()
        ai.write_key(self.key_path, self.SECRET)
        await self.press("ai:input:ai_sample")
        result = await self.enter("قیمت چنده؟")
        self.assertIn("پاسخ &lt;آزمایشی&gt;", result)
        self.assertIn("قیمت چنده؟", self.client.chat.await_args.args[0]["messages"][1]["content"])
        shown, _, _ = await self.press("ai:settings:test")
        self.assertIn("🔌 اتصال <b>🟢 موفق</b>", shown)
        self.assertIn("پاسخ آزمایشی", shown)
        self.assertFalse((await self.service.settings())["enabled"])
        await self.service.set_setting("daily_cap", 0.000001)
        shown, _, _ = await self.press("ai:settings:test")
        self.assertIn("سقف هزینه", shown)
        self.assertEqual(self.client.chat.await_count, 2)

    async def test_cache_toggles_change_payload_and_renewal(self):
        ai.write_key(self.key_path, self.SECRET)
        await self.press("ai:toggle")
        shown, rows, _ = await self.press("ai:cache:toggle")
        self.assertIn("⚡ کش 🔴 خاموش", shown)
        self.assertEqual(rows[0][0].text, "🔴 خاموش · کش")
        self.assertEqual(await self.store.get("ai_cache_enabled"), "0")
        await self.service.test_connection()
        payload = self.client.chat.await_args.args[0]
        self.assertNotIn("cache_control", payload["messages"][0]["content"][0])
        self.assertNotIn("prompt_cache_key", payload)
        self.assertFalse(await self.store.q("SELECT * FROM ai_cache"))
        await self.press("ai:cache:toggle")
        await self.service.test_connection()
        payload = self.client.chat.await_args.args[0]
        self.assertIn("cache_control", payload["messages"][0]["content"][0])
        key = payload["prompt_cache_key"]
        due = self.NOW.timestamp() + 3300
        shown, rows, _ = await self.press("ai:cache:renew")
        self.assertIn("تمدید خودکار <b>🔴 خاموش</b>", shown)
        self.assertEqual(rows[0][1].text, "🔴 خاموش · تمدید")
        self.assertEqual(await self.store.get("ai_cache_renew"), "0")
        self.assertEqual(await self.service.renew_due(now=due), [])
        await self.press("ai:cache:renew")
        await self.press("ai:cache:toggle")
        self.assertEqual(await self.service.renew_due(now=due), [])
        await self.press("ai:cache:toggle")
        self.assertEqual(await self.service.renew_due(now=due), [key])
        self.assertEqual(self.client.chat.await_args.args[0]["max_completion_tokens"], 1)

    async def test_history_pagination_no_reply_and_export(self):
        await self.review(1, "sent", incoming="<مشتری اول>", sent="جواب نهایی", feedback="approved")
        await self.review(2, "no_reply", scope="ai", draft=ai.NO_REPLY)
        for msg_id in range(3, 7):
            await self.review(msg_id, "ready")
        await self.review(7, "ready", scope="general", incoming="Legacy")
        await self.review(8, "ready", created=self.NOW - timedelta(days=40), incoming="Old")
        summary, rows, _ = await self.press("ai:history")
        self.assertIn("خریداران هوش مصنوعی", summary)
        self.assertEqual([b.text for row in rows for b in row],
                         ["📋 بررسی‌ها", "🔇 NO_REPLY", "📥 خروجی Markdown", "🔙 بازگشت"])
        listing, rows, _ = await self.press("ai:history:list:0")
        self.assertNotIn("مشتری اول", listing)
        next_page = rows[0][0].callback_data
        self.assertEqual(next_page, "ai:history:list:1")
        listing, _, _ = await self.press(next_page)
        self.assertIn("&lt;مشتری اول&gt;", listing)
        self.assertIn("✅ ارسال تأییدشده · <b>#۱</b> · <b>۲۰۲۶-۱۲-۲۷ ۱۲:۰۰</b>", listing)
        listing, _, _ = await self.press("ai:history:no_reply:0")
        self.assertIn("پیام 2", listing)
        self.assertNotIn("پیام 3", listing)
        await self.press("ai:history:export")
        _, document = self.bot.send_document.await_args.args
        self.assertEqual(document.filename, "herald_ai_history.md")
        markdown = document.data.decode()
        for part in ("<مشتری اول>", "پیش‌نویس", "جواب نهایی", "sent / approved", self.NOW.isoformat(), "NO_REPLY", "پیام 6"):
            self.assertIn(part, markdown)
        self.assertNotIn("Legacy", markdown)
        self.assertNotIn("Old", markdown)

    async def test_business_settings_render_toggle_and_require_owner(self):
        await self.store.save_lead_ai_business(0, "Ravens <Campaign>", "rules", "facts")
        route = "ai:biz:1"
        _, rows, _ = await self.press("h:aibiz:0")
        self.assertIn(("🧠 هوش مصنوعی", route), [(b.text, b.callback_data) for row in rows for b in row])
        shown, rows, _ = await self.press(route)
        for value in ("Ravens &lt;Campaign&gt;", "وضعیت <b>🟢 فعال</b>", "نوع لید <b>🟢 فروش</b>",
                      "محل پاسخ <b>🟢 گروه</b>", "ادامهٔ مکالمه <b>🟢 روشن</b>", "پرامپت <b>🔵 پیش‌فرض</b>"):
            self.assertIn(value, shown)
        self.assertEqual(rows[-1][0].callback_data, "h:aibiz:0")

        self.store.panel_admins[self.LIMITED] = frozenset({"leads"})
        for user, chat in ((self.FULL_ADMIN, None), (self.LIMITED, None), (self.STRANGER, None),
                           (self.OWNER, self.cfg.lead_chat_id)):
            for action in (route, f"{route}:on", f"{route}:prompt:custom", "h:in:ai_bizprompt:1"):
                with self.subTest(user=user, chat=chat, action=action):
                    shown, _, _ = await self.press(action, user, chat)
                    self.assertEqual(shown, "")
                    self.assertIsNone(self.control.panel.waiting_for(chat or user, user))
        denied = herald.Message(self.bot, 51, herald.TgChat(self.FULL_ADMIN), herald.TgUser(self.FULL_ADMIN),
                                "Forged prompt")
        view, done = await self.control.ai_panel.take_input(denied, "ai_bizprompt", "1")
        self.assertTrue(done)
        self.assertIn("فقط برای مدیر اصلی", view.text)
        business = await self.store.lead_ai_business(1)
        self.assertEqual(business["ai_enabled"], 1)
        self.assertIsNone(business["prompt_template"])

        for action in ("on", "lead", "mode", "cont"):
            await self.press(f"{route}:{action}")
        business = await self.store.lead_ai_business(1)
        self.assertEqual((business["ai_enabled"], business["lead_type"], business["reply_mode"],
                          business["continue_enabled"]), (0, "reseller", "p", 0))
        shown, _, _ = await self.press(route)
        for value in ("وضعیت <b>🔴 غیرفعال</b>", "نوع لید <b>🟢 همکاری</b>",
                      "محل پاسخ <b>🟢 خصوصی</b>", "ادامهٔ مکالمه <b>🔴 خاموش</b>"):
            self.assertIn(value, shown)

    async def test_business_prompt_upload_test_replace_and_reset(self):
        await self.store.save_lead_ai_business(0, "Campaign", "rules", "facts")
        route = "ai:biz:1"
        _, global_version = await self.service.system_prompt()
        ai.write_key(self.key_path, self.SECRET)
        await self.press(f"{route}:prompt")
        await self.press(f"{route}:prompt:custom")
        self.assertEqual(self.control.panel.waiting_for(self.OWNER, self.OWNER), "ai_bizprompt:1")
        self.assertIn("❌", await self.enter(file=b"x", metadata=("bad.txt", MAX_TEMPLATE_BYTES + 1)))
        self.assertIn("ذخیره شد", await self.enter("Campaign template"))
        self.assertEqual((await self.store.lead_ai_business(1))["prompt_template"], "Campaign template")

        shown, _, _ = await self.press(f"{route}:test")
        self.assertIn("پاسخ آزمایشی", shown)
        payload = self.client.chat.await_args.args[0]
        self.assertTrue(payload["messages"][0]["content"][0]["text"].startswith("Campaign template"))
        key = payload["prompt_cache_key"]
        row, = await self.store.q("SELECT prompt_version,state FROM ai_cache WHERE key=?", (key,))
        self.assertNotEqual(row["prompt_version"], global_version)
        self.assertEqual(row["state"], "active")
        self.assertEqual((await ai.active_prompt(self.store))["version"], global_version)

        await self.press(f"{route}:prompt:custom")
        raw = "قالب اختصاصی\r\n"
        self.assertIn("ذخیره شد", await self.enter(file=raw.encode(), metadata=("prompt.txt", len(raw.encode()))))
        self.assertEqual((await self.store.lead_ai_business(1))["prompt_template"], raw)
        row, = await self.store.q("SELECT state FROM ai_cache WHERE key=?", (key,))
        self.assertEqual(row["state"], "stale")
        shown, _, _ = await self.press(f"{route}:prompt:default")
        self.assertIn("پرامپت <b>🔵 پیش‌فرض</b>", shown)
        self.assertIsNone((await self.store.lead_ai_business(1))["prompt_template"])

    async def test_limited_stranger_and_group_callbacks_are_denied(self):
        self.store.panel_admins[self.LIMITED] = frozenset({"leads", "power", "texts"})
        _, rows, _ = await self.press("h:home", self.LIMITED)
        self.assertNotIn("ai:home", [b.callback_data for row in rows for b in row])
        for user, chat in ((self.LIMITED, None), (self.STRANGER, None), (self.OWNER, self.cfg.lead_chat_id)):
            for action in ("ai:home", "ai:toggle", "ai:mode:auto!", "ai:prompt:download", "ai:input:ai_key",
                           "h:in:ai_key", "ai:history:export"):
                with self.subTest(user=user, chat=chat, action=action):
                    shown, _, _ = await self.press(action, user, chat)
                    self.assertEqual(shown, "")
                    self.assertIsNone(self.control.panel.waiting_for(chat or user, user))
        self.bot.send_document.assert_not_awaited()
        self.assertIsNone(await self.store.get("ai_new_enabled"))
        self.assertIsNone(await self.store.get("ai_send_mode"))

    async def test_jarvis_uses_shared_callbacks_and_transfers_files_locally(self):
        client = AsyncMock()
        bot = herald.Bot(client)
        control = herald.Control(bot, self.store, self.cfg, self.control.mgr, ai_service=self.service)
        door = herald_ai_panel.AIAppDoor(control, herald)

        async def press(data):
            return await door.handle({"op": "press", "data": data, "id": 1})

        home = await press("h:home")
        self.assertIn("ai:home", [
            button["data"] for message in home["messages"] for row in message["buttons"] for button in row
        ])
        self.assertIn("مدیریت هوش مصنوعی", (await press("ai:home"))["messages"][0]["text"])
        self.assertTrue((await press("ai:input:ai_key"))["input"]["secret"])
        result = await door.handle({"op": "input", "text": self.SECRET})
        self.assertNotIn(self.SECRET, str(result))
        self.assertIsNone(result["input"])
        self.assertEqual(self.key_path.read_text(), self.SECRET)

        upload = await press("ai:input:ai_prompt")
        self.assertTrue(upload["input"]["file"])
        raw = "قالب جارویس\r\n".encode()
        uploaded = await door.handle({"op": "input", "filename": "new.txt", "file": base64.b64encode(raw).decode()})
        self.assertIsNone(uploaded["input"])
        self.assertEqual((await self.service.template()).encode(), raw)
        download = (await press("ai:prompt:download"))["document"]
        self.assertEqual((download["filename"], base64.b64decode(download["data"])), ("herald_ai_prompt.txt", raw))
        await self.store.save_lead_ai_business(0, "Campaign", "rules", "facts")
        self.assertTrue((await press("ai:biz:1:prompt:custom"))["input"]["file"])
        uploaded = await door.handle({"op": "input", "filename": "biz.txt", "file": base64.b64encode(raw).decode()})
        self.assertIsNone(uploaded["input"])
        self.assertEqual((await self.store.lead_ai_business(1))["prompt_template"].encode(), raw)
        export = (await press("ai:history:export"))["document"]
        self.assertEqual(export["filename"], "herald_ai_history.md")
        self.assertNotIn("document", door.state())
        self.assertEqual(client.mock_calls, [])
