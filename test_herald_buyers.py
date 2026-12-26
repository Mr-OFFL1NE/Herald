"""Acceptance tests for the panel report that compares Raven's buyers with Herald's data."""
import json
import subprocess
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import herald as h
from test_herald_spec import ADMIN, GROUP, SpecCase


class BuyersCase(SpecCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.payments = []
        docker = patch("herald_sales_sync.subprocess.run", side_effect=self.docker)
        self.run = docker.start()
        self.addCleanup(docker.stop)
        self.msg = 100

    def docker(self, command, **kw):
        return NS(stdout=json.dumps(self.payments) + "\n")

    def paid(self, user, username=None, name="خریدار", **ago):
        """A confirmed payment, the way Raven's database gives it: UTC without a zone."""
        at = datetime.now(timezone.utc) - timedelta(**ago)
        self.payments.append([user, username, name, at.replace(tzinfo=None).isoformat()])

    async def reported(self, user, username=None, *, group=GROUP, title="گروه وی‌پی‌ان", **ago):
        self.msg += 1
        await self.store.queue_lead_v2(
            group_id=group, msg_id=self.msg, account_id=self.account_id, sender_id=user, sender_name="x",
            sender_username=username, group_title=title, msg_link=f"https://t.me/vpn_group/{self.msg}",
            body="کانفیگ می‌خوام", category="purchase", score=80)
        await self.store.ex("UPDATE vpn_leads SET created_at=? WHERE msg_id=?", (self.ago(**ago), self.msg))

    async def candidate(self, user, category, **ago):
        self.msg += 1
        await self.store.save_lead_candidate(GROUP, self.msg, "متن", "متن", 0, category, "", sender_id=user)
        await self.store.ex("UPDATE vpn_lead_candidates SET created_at=? WHERE msg_id=?", (self.ago(**ago), self.msg))

    async def dm(self, user, username=None, **ago):
        await self.store.ex("INSERT INTO dm_threads(user_id,username,name,first_seen,last_seen,msg_count) "
                            "VALUES(?,?,?,?,?,1)", (user, username, "x", self.ago(**ago), self.ago()))

    async def open(self, data="h:buyers"):
        """Press the button like the owner does; return the screen's text and its buttons."""
        self.bot.edit_message_text.reset_mock()
        message = h.Message(self.bot, 200, h.TgChat.of(ADMIN), h.TgUser(ADMIN), text="")
        await self.control.feed_callback(h.CallbackQuery(data, h.TgUser(ADMIN), message, AsyncMock()))
        shown = self.bot.edit_message_text.await_args
        self.assertIsNotNone(shown, "nothing was shown")
        return shown.args[0], [b.callback_data for row in shown.kwargs["reply_markup"].inline_keyboard for b in row]

    async def blocks(self):
        """The all-time numbers and the 30-day numbers."""
        text, _ = await self.open()
        total, _, recent = text.partition("۳۰ روز اخیر")
        return total, recent.partition(h._SEP)[0]


class MatchingTests(BuyersCase):
    async def test_buyers_are_split_by_what_herald_knows(self):
        for user in range(1, 9):
            self.paid(user, days=2)
        self.paid(1, days=1)  # a second payment is not a second buyer
        await self.reported(1, days=5)
        await self.dm(2, days=5)
        await self.candidate(3, "purchase", days=5)  # asked for a VPN, held back by the 6-hour rule
        await self.candidate(4, "irrelevant", days=5)
        await self.store.set_seller(5, True)  # marked from a group message, never a lead
        await self.reported(999, days=5)  # a lead who never bought
        total, recent = await self.blocks()
        for block in (total, recent):
            self.assertIn("<b>۸</b> خریدار", block)
            self.assertIn("۹ پرداخت موفق", block)
            self.assertIn("مرتبط با هرالد: <b>۳</b> (۳۸٪)", block)
            self.assertIn("فقط در گروه‌های هرالد دیده شده: <b>۲</b> (۲۵٪)", block)
            self.assertIn("نامشخص: <b>۳</b> (۳۸٪)", block)

    async def test_lead_history_that_outlived_its_messages_still_counts(self):
        self.paid(1, days=2)
        await self.store.claim_lead_slot(1, 6)
        self.assertIn("مرتبط با هرالد: <b>۱</b> (۱۰۰٪)", (await self.blocks())[0])

    async def test_username_matches_without_case_or_at_sign(self):
        self.paid(1, "Ali_Buyer", days=2)
        self.paid(2, "dm_buyer", days=2)
        self.paid(3, None, days=2)
        self.paid(4, "", days=2)
        await self.reported(71, "ali_buyer", days=5)
        await self.reported(73, None, days=5)  # no username on both sides is not a match
        await self.reported(74, "", days=5)
        await self.dm(72, "@DM_Buyer", days=5)
        self.assertIn("مرتبط با هرالد: <b>۲</b> (۵۰٪)", (await self.blocks())[0])

    async def test_only_contact_before_the_first_payment_can_have_caused_it(self):
        self.paid(1, days=10)
        await self.reported(1, days=12)
        self.paid(2, days=10)
        self.paid(2, days=1)
        await self.reported(2, days=5)  # after the first payment, before the second
        self.paid(3, days=10)
        await self.candidate(3, "irrelevant", days=12)  # seen, but no lead until later
        await self.reported(3, days=5)
        self.paid(4, days=10)
        total, _ = await self.blocks()
        self.assertIn("مرتبط با هرالد: <b>۳</b> (۷۵٪)", total)
        self.assertIn("قبل از اولین پرداخت: <b>۱</b> (۲۵٪)", total)

    async def test_recent_block_only_has_buyers_who_paid_in_the_last_30_days(self):
        self.paid(1, days=90)
        self.paid(1, days=3)
        self.paid(2, days=90)
        await self.reported(1, days=40)  # after the very first payment, so not its cause
        total, recent = await self.blocks()
        self.assertIn("<b>۲</b> خریدار", total)
        self.assertIn("۳ پرداخت موفق", total)
        self.assertIn("<b>۱</b> خریدار", recent)
        self.assertIn("۱ پرداخت موفق", recent)
        self.assertIn("مرتبط با هرالد: <b>۱</b> (۱۰۰٪)", recent)
        self.assertIn("قبل از اولین پرداخت: <b>۰</b> (۰٪)", recent)

    async def test_nobody_bought_recently(self):
        self.paid(1, days=90)
        total, recent = await self.blocks()
        self.assertIn("نامشخص: <b>۱</b> (۱۰۰٪)", total)
        self.assertIn("پرداختی نبوده", recent)
        self.assertNotIn("٪", recent)


class ScreenTests(BuyersCase):
    async def test_home_has_the_button(self):
        view = await self.panel.v_home()
        self.assertIn(("📊 خریداران ریون و منبع", "h:buyers"),
                      [(b.text, b.callback_data) for row in view.kb.inline_keyboard for b in row])

    async def test_report_says_it_is_approximate_and_can_be_refreshed(self):
        self.paid(1, days=2)
        text, buttons = await self.open()
        self.assertIn("تقریبی", text)
        self.assertIn("start_param", text)
        self.assertIn("h:buyers", buttons)
        self.assertIn("h:home", buttons)

    async def test_samples_show_who_where_and_when_and_nothing_else(self):
        self.paid(987654321, "ali_buyer", "<b>علی</b>", days=2)
        await self.reported(987654321, title="گروه <تست>", days=5)
        self.paid(987654322, None, "سارا", days=3)
        await self.dm(987654322, days=1)
        self.paid(987654323, None, "غریبه", days=1)
        text, _ = await self.open()
        self.assertIn("&lt;b&gt;علی&lt;/b&gt;", text)
        self.assertIn('<a href="https://t.me/vpn_group/101">گروه &lt;تست&gt;</a>', text)
        ali, sara = (next(x for x in text.split("\n• ")[1:] if name in x) for name in ("علی", "سارا"))
        self.assertIn("۲ روز پیش", ali)
        self.assertIn("۵ روز پیش", ali)
        self.assertIn("قبل از اولین پرداخت", ali)
        self.assertIn("پیام خصوصی", sara)
        self.assertIn("بعد از اولین پرداخت", sara)
        self.assertNotIn("غریبه", text)
        self.assertNotIn("98765432", text)
        self.assertNotIn("ali_buyer", text)

    async def test_sample_from_a_group_message_links_to_it(self):
        await self.set_group(title="گروه عمومی", username="public_group")
        self.paid(1, days=2)
        await self.candidate(1, "proxy", days=5)
        self.assertIn(f'<a href="https://t.me/public_group/{self.msg}">گروه عمومی</a>', (await self.open())[0])
        await self.set_group(username=None)
        internal = str(GROUP).removeprefix("-100").lstrip("-")
        self.assertIn(f'<a href="https://t.me/c/{internal}/{self.msg}">گروه عمومی</a>', (await self.open())[0])

    async def test_only_the_five_latest_samples_are_shown(self):
        for user in range(1, 8):
            self.paid(user, None, f"نفر{user}", days=user)
            await self.reported(user, title="گروه" * 40, days=20)
        text, _ = await self.open()
        self.assertEqual([n for n in range(1, 8) if f"نفر{n}" in text], [1, 2, 3, 4, 5])
        self.assertLess(len(text), 4096)

    async def test_no_payments_yet(self):
        text, buttons = await self.open()
        self.assertIn("هنوز پرداخت موفقی", text)
        self.assertNotIn("٪", text)
        self.assertIn("h:buyers", buttons)

    async def test_unreachable_raven_database_is_explained(self):
        secret = "postgres://user:hunter2@db"
        for error, reason in (
            (FileNotFoundError(2, secret), "داکر"),
            (subprocess.TimeoutExpired(["docker", secret], 30), "به‌موقع"),
            (subprocess.CalledProcessError(1, ["docker", secret], stderr=secret), "جواب نداد"),
            (PermissionError(13, secret), "جواب نداد"),
        ):
            with self.subTest(type(error).__name__), patch.object(h.log, "warning") as warning:
                self.run.side_effect = error
                text, buttons = await self.open()
                self.assertIn("دیتابیس ریون در دسترس نیست", text)
                self.assertIn(reason, text)
                self.assertIn("h:buyers", buttons)
                self.assertIn("h:home", buttons)
                self.assertNotIn("٪", text)
                self.assertNotIn("hunter2", text + str(warning.call_args_list))

    async def test_broken_answer_from_raven_is_explained(self):
        for answer in ("", "not json", '{"a":1}', '[[1,"x"]]', '[[1,"x","y","not a date"]]'):
            with self.subTest(answer):
                self.run.side_effect = lambda *a, **kw: NS(stdout=answer)
                self.assertIn("دیتابیس ریون در دسترس نیست", (await self.open())[0])

    async def test_nothing_is_written(self):
        self.paid(1, days=2)
        await self.reported(1, days=5)
        before = self.store._conn.total_changes
        await self.open()
        self.assertEqual(self.store._conn.total_changes, before)
        command, query = self.run.call_args.args[0], self.run.call_args.kwargs["input"]
        self.assertIn("default_transaction_read_only=on", " ".join(command))
        self.assertTrue(query.strip().upper().startswith("SELECT"))
        self.assertNotIn("PASSWORD", " ".join(command).upper())

    async def test_only_the_owner_may_open_it(self):
        self.paid(1, days=2)
        view = await self.panel._routes["buyers"](NS(from_user=h.TgUser(ADMIN + 1)), [])
        self.assertEqual(view.text, "")
        self.assertIn("مدیر اصلی", view.toast)
        self.run.assert_not_called()
        self.assertFalse(h.limited_allows("h:buyers", frozenset(h.ADMIN_PERMS)))


if __name__ == "__main__":
    import unittest
    unittest.main()
