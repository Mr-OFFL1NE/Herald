"""Acceptance tests for changing an account's Telegram profile name from the panel."""
import asyncio
from unittest.mock import AsyncMock

from telethon.errors import FirstNameInvalidError, FloodWaitError, PeerFloodError
from telethon.tl import functions

import herald as h
from test_herald_spec import ADMIN, SpecCase


class ProfileNameTests(SpecCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.store.update_account(self.account_id, user_id=4242, name="نام قبلی")
        self.mode = f"accname:{self.account_id}"

    async def press(self, data):
        self.bot.edit_message_text.reset_mock()
        answer = AsyncMock()
        message = h.Message(self.bot, 200, h.TgChat.of(ADMIN), h.TgUser(ADMIN), text="")
        await self.control.feed_callback(h.CallbackQuery(data, h.TgUser(ADMIN), message, answer))
        shown = self.bot.edit_message_text.await_args
        buttons = [b.callback_data for row in shown.kwargs["reply_markup"].inline_keyboard for b in row] if shown else []
        return shown.args[0] if shown else "", buttons, answer.await_args.args[0]

    async def send_name(self, text):
        """Open the prompt, answer it, and return what the bot said."""
        self.bot.send_message.reset_mock()
        await self.press(f"h:in:{self.mode}")
        await self.send_to_bot(text)
        return self.bot_said()

    def requests(self):
        return [call.args[0] for call in self.client.await_args_list
                if isinstance(call.args[0], functions.account.UpdateProfileRequest)]

    async def name(self):
        return (await self.store.account(self.account_id))["name"]

    async def test_button_on_the_account_page_opens_the_prompt(self):
        _, buttons, _ = await self.press(f"h:acc:{self.account_id}")
        self.assertIn(f"h:in:{self.mode}", buttons)
        text, buttons, _ = await self.press(f"h:in:{self.mode}")
        self.assertIn("علی رضایی", text)
        self.assertIn("۶۴", text)
        self.assertEqual(buttons, [f"h:cancel:{self.mode}"])
        self.assertEqual(self.panel.waiting_for(ADMIN, ADMIN), self.mode)

    async def test_prompt_is_refused_for_a_missing_or_removed_account(self):
        await self.store.update_account(self.account_id, removed_at=h.utcnow())
        for account_id in (self.account_id, 999):
            with self.subTest(account_id):
                _, _, toast = await self.press(f"h:in:accname:{account_id}")
                self.assertIn("وجود ندارد", toast)
                self.assertIsNone(self.panel.waiting_for(ADMIN, ADMIN))

    async def test_cancel_returns_to_the_account(self):
        await self.press(f"h:in:{self.mode}")
        text, buttons, toast = await self.press(f"h:cancel:{self.mode}")
        self.assertIn("نام قبلی", text)
        self.assertIn(f"h:adel:{self.account_id}", buttons)
        self.assertEqual(toast, "✖️ لغو شد")
        self.assertIsNone(self.panel.waiting_for(ADMIN, ADMIN))
        self.assertEqual(self.requests(), [])

    async def test_name_is_sent_saved_and_shown(self):
        for text, first, last in (("  علی رضایی ", "علی", "رضایی"), ("علی", "علی", ""),
                                  ("علی\nرضایی  اصل", "علی", "رضایی اصل"), ("a" * 64 + " " + "b" * 64, "a" * 64, "b" * 64)):
            with self.subTest(text):
                self.client.reset_mock()
                said = await self.send_name(text)
                request, = self.requests()
                # "" removes an old last name; None leaves the bio alone
                self.assertEqual((request.first_name, request.last_name, request.about), (first, last, None))
                full = f"{first} {last}".strip()
                self.assertEqual(await self.name(), full)
                self.assertIn("✅", said)
                self.assertIn(f"h:adel:{self.account_id}", said)  # back on the account page
                self.assertIsNone(self.panel.waiting_for(ADMIN, ADMIN))
                self.assertIn(full, (await self.press(f"h:acc:{self.account_id}"))[0])

    async def test_name_is_escaped(self):
        said = await self.send_name("<b>x & y")
        self.assertIn("&lt;b&gt;x &amp; y", said)
        self.assertNotIn("<b>x", said)

    async def test_empty_or_long_name_is_asked_again(self):
        for text, problem in (("   ", "نام خالی"), ("a" * 65, "۶۴"), ("علی " + "b" * 65, "۶۴")):
            with self.subTest(text):
                self.assertIn(problem, await self.send_name(text))
                self.assertEqual(self.panel.waiting_for(ADMIN, ADMIN), self.mode)
        self.assertEqual(self.requests(), [])
        await self.send_to_bot("علی رضایی")
        self.assertEqual(await self.name(), "علی رضایی")

    async def test_telegram_errors(self):
        for error, expected in ((FloodWaitError(request=None, capture=600), "۱۰ دقیقه"),
                                (FirstNameInvalidError(request=None), "FirstNameInvalidError"),
                                (OSError("secret detail"), "OSError"), (TimeoutError(), "نرسید")):
            with self.subTest(type(error).__name__):
                self.client.side_effect = error
                said = await self.send_name("علی رضایی")
                self.assertIn(expected, said)
                self.assertNotIn("✅ نام", said)
                self.assertNotIn("secret detail", said)
                self.assertEqual(await self.name(), "نام قبلی")
                self.assertEqual(self.mgr._name_changes, set())
                self.assertEqual(self.poster.limited_until, 0)  # sending goes on

    async def test_limited_account_is_paused_like_everywhere_else(self):
        self.client.side_effect = PeerFloodError(request=None)
        self.assertIn("محدودیت تلگرام موقتاً متوقف است", await self.send_name("علی"))
        self.assertGreater(self.poster.limited_until, 0)

    async def test_account_that_cannot_change_now(self):
        async def check(expected):
            self.assertIn(expected, await self.send_name("علی"))
            self.assertEqual(self.requests(), [])
            self.assertEqual(await self.name(), "نام قبلی")

        self.poster.online = False
        await check("وصل نیست")
        self.poster.online, self.poster.switching = True, True
        await check("تمام نشده")
        self.poster.switching = False
        await self.store.update_account(self.account_id, user_id=None)
        await check("وصل نیست")

    async def test_account_removed_while_the_prompt_is_open(self):
        await self.press(f"h:in:{self.mode}")
        await self.store.update_account(self.account_id, removed_at=h.utcnow())
        await self.send_to_bot("علی")
        self.assertIn("وجود ندارد", self.bot_said())
        self.assertEqual(self.requests(), [])

    async def test_only_one_change_at_a_time(self):
        started, finish = asyncio.Event(), asyncio.Event()

        async def slow(request):
            started.set()
            await finish.wait()

        self.client.side_effect = slow
        first = asyncio.create_task(self.mgr.change_name(self.account_id, "علی", ""))
        await started.wait()
        self.assertEqual(self.poster._sends, 1)  # a proxy change waits for it
        done, reason = await self.mgr.change_name(self.account_id, "رضا", "")
        self.assertFalse(done)
        self.assertIn("تمام نشده", reason)
        finish.set()
        self.assertEqual(await first, (True, ""))
        self.assertEqual((len(self.requests()), await self.name(), self.poster._sends), (1, "علی", 0))

    async def test_works_under_memory_pressure(self):
        for level in ("soft", "hard"):
            with self.subTest(level):
                self.mgr.memory.level = level
                await self.send_name(f"علی {level}")
                self.assertEqual(await self.name(), f"علی {level}")
