"""Acceptance tests for the reply, mute, ad text, memory and small-fix rules."""
import asyncio
import contextlib
import io
import json
import os
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from telethon.errors import (
    ChatWriteForbiddenError, FloodWaitError, RPCError, UserIsBlockedError, UserPrivacyRestrictedError,
)
from telethon.tl import functions, types

import herald as h
import herald_sales

ADMIN, BUYER, GROUP = 42, 55, -1001234
API_HASH = "0123456789abcdef" * 2
REAL_SLEEP = asyncio.sleep


async def run_loop(loop, naps):
    """Run an endless loop with instant sleeps and end it at the given sleep. Returns the requested delays."""
    delays = []

    async def nap(delay):
        delays.append(delay)
        if len(delays) >= naps:
            raise asyncio.CancelledError
        await REAL_SLEEP(0)

    with patch.object(asyncio, "sleep", nap), contextlib.suppress(asyncio.CancelledError):
        await loop
    return delays


class SpecCase(unittest.IsolatedAsyncioTestCase):
    env = {}

    async def asyncSetUp(self):
        for patcher in (patch.dict(os.environ, self.env), patch.object(h.log, "disabled", True)):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.cfg = h.Config()
        self.cfg.admin_ids, self.cfg.control_chat_id, self.cfg.paused = [ADMIN], ADMIN, False
        self.store = h.Store(":memory:")
        self.addCleanup(self.store.close)
        self.st = h.Settings(self.store, self.cfg)
        await self.st.load()
        self.account_id = await self.store.add_account("spec-session", warm_start=None)
        await self.store.upsert_group(GROUP, "Group", None, 5000, self.account_id)
        await self.set_group(joined_at=self.ago(days=30))
        self.client = AsyncMock()
        self.client.send_message.return_value = NS(id=900)
        self.client.get_input_entity.return_value = types.InputPeerUser(BUYER, 1)
        self.mgr = h.Accounts(self.store, self.cfg, self.st)
        self.poster = h.Poster(self.client, self.store, self.cfg, self.st, self.account_id)
        self.poster.online = True
        self.poster.memory = self.mgr.memory
        self.poster._check_later = Mock()
        self.mgr.posters[self.account_id] = self.poster
        await self.poster.refresh()
        self.bot = AsyncMock()
        self.control = h.Control(self.bot, self.store, self.cfg, self.mgr)
        self.panel = self.control.panel
        self.mgr.notify = AsyncMock(return_value=True)  # Control sets its own
        self.lead = {"group_id": GROUP, "msg_id": 7, "sender_id": BUYER, "sender_username": None,
                     "sender_name": "Buyer", "account_id": self.account_id, "body": "کسی کانفیگ خوب داره؟"}

    @staticmethod
    def ago(**kw):
        return (datetime.now(timezone.utc) - timedelta(**kw)).isoformat(timespec="seconds")

    async def set_group(self, **fields):
        columns = ",".join(f"{name}=?" for name in fields)
        await self.store.ex(f"UPDATE groups SET {columns} WHERE chat_id=?", (*fields.values(), GROUP))

    async def group(self):
        return await self.store.group(GROUP)

    async def ad(self, body="یک متن تبلیغ ساده"):
        text_id = await self.store.add_text(body)
        return next(t for t in await self.store.texts() if t["id"] == text_id)

    def prompt(self, mode):
        self.panel._waiting[(ADMIN, ADMIN)] = (mode, time.monotonic() + 60, 100)

    async def send_to_bot(self, text, *, reply=None):
        await self.control.feed_message(
            h.Message(self.bot, 200, h.TgChat.of(ADMIN), h.TgUser(ADMIN), text=text, reply_to=reply))

    def bot_said(self):
        return "\n".join(str(call) for call in self.bot.send_message.await_args_list)


class RestTests(SpecCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.poster.rest_until = time.time() + 3600

    async def test_resting_account_answers_leads_but_does_not_advertise(self):
        text = await self.ad()
        self.assertFalse((await self.poster.post_once(await self.group(), text))[0])
        self.client.send_message.assert_not_awaited()
        for mode in ("g", "p"):
            with self.subTest(mode):
                self.assertIsNone(await self.mgr.send_reply(self.lead, "سلام", mode))
        self.assertEqual(self.client.send_message.await_count, 2)
        self.poster.rest_until = 0
        self.assertEqual(await self.poster.post_once(await self.group(), text), (True, ""))

    async def test_disabled_or_limited_account_does_not_answer(self):
        self.poster.enabled = False
        self.assertTrue(await self.mgr.send_reply(self.lead, "سلام", "g"))
        self.poster.enabled, self.poster.limited_until = True, time.monotonic() + 60
        self.assertTrue(await self.mgr.send_reply(self.lead, "سلام", "g"))
        self.client.send_message.assert_not_awaited()

    async def test_free_reply_gap_doubles_while_resting(self):
        self.poster._free_reply = AsyncMock()
        gaps = []
        for rest_until in (0, time.time() + 3600):
            self.poster.rest_until, self.poster._free_next = rest_until, 0.0
            with patch.object(h.random, "uniform", return_value=0):
                started = time.monotonic()
                await self.poster._schedule_free_reply(GROUP, 1, "بیا پیوی", "a")
            gaps.append(self.poster._free_next - started)
        self.assertAlmostEqual(gaps[0], self.poster.FREE_GAP, delta=5)
        self.assertAlmostEqual(gaps[1], 2 * self.poster.FREE_GAP, delta=5)

    async def free_reply(self):
        self.poster._free_next = 0.0
        with patch.object(h.random, "uniform", return_value=0):
            await self.poster._schedule_free_reply(GROUP, 1, "بیا پیوی", "a")
        await asyncio.gather(*self.poster._checks)

    async def test_resting_account_sends_free_replies(self):
        await self.free_reply()
        self.client.send_message.assert_awaited_once_with(
            GROUP, "بیا پیوی", reply_to=1, link_preview=False, parse_mode=None)

    async def test_disabled_or_limited_account_sends_no_free_reply(self):
        for enabled, limited in ((False, 0), (True, time.monotonic() + 60)):
            with self.subTest(enabled=enabled):
                self.poster.enabled, self.poster.limited_until = enabled, limited
                await self.free_reply()
                await self.poster._free_reply(GROUP, 1, "بیا پیوی", 0)  # scheduled before the change
        self.client.send_message.assert_not_awaited()

    async def test_joining_waits_for_the_end_of_the_rest(self):
        link = "https://t.me/somegroup"
        self.assertIsNone(await self.mgr.pick_join_account(link))
        await self.store.queue_join(link)
        self.client.reset_mock()
        await self.poster._do_join(await self.store.next_join())
        self.assertEqual(self.client.mock_calls, [])
        self.assertIsNotNone(await self.store.next_join())
        self.poster.rest_until = 0
        self.assertIs(await self.mgr.pick_join_account(link), self.poster)


class PrivateReplyTests(SpecCase):
    def refuse(self, *, private=None, group=None):
        async def send(peer, *args, **kwargs):
            error = group if peer == GROUP else private
            if error is not None:
                raise error
            return NS(id=901)
        self.client.send_message.side_effect = send

    def destinations(self):
        return ["g" if call.args[0] == GROUP else "p" for call in self.client.send_message.await_args_list]

    async def reply(self, mode):
        used = []
        return await self.mgr.send_reply(self.lead, "سلام", mode, used_mode=used), used

    async def test_closed_private_chat_falls_back_to_the_group(self):
        for error in (UserPrivacyRestrictedError(request=None), UserIsBlockedError(request=None)):
            with self.subTest(type(error).__name__):
                self.client.send_message.reset_mock()
                self.refuse(private=error)
                self.assertEqual(await self.reply("p"), (None, ["g"]))
                self.assertEqual(self.destinations(), ["p", "g"])
                self.assertEqual(self.client.send_message.await_args.kwargs["reply_to"], self.lead["msg_id"])

    async def test_unknown_sender_falls_back_to_the_group(self):
        self.client.get_input_entity.side_effect = ValueError
        self.client.get_messages.return_value = None
        self.assertEqual(await self.reply("p"), (None, ["g"]))

    async def test_closed_group_falls_back_to_private(self):
        self.refuse(group=ChatWriteForbiddenError(request=None))
        self.assertEqual(await self.reply("g"), (None, ["p"]))
        self.assertEqual(self.destinations(), ["g", "p"])

    async def test_both_destinations_closed(self):
        self.assertEqual(h.PRIVATE_REPLY_PERMISSION_REQUIRED,
                         "تلگرام اجازهٔ پیوی به این کاربر را نداد و در گروه هم قابل نوشتن نبود.")
        for mode in ("p", "g"):
            with self.subTest(mode):
                await self.set_group(muted_until=None, confirmed_mute_until=None)
                self.client.send_message.reset_mock()
                self.refuse(private=UserPrivacyRestrictedError(request=None), group=ChatWriteForbiddenError(request=None))
                self.assertEqual(await self.reply(mode), (h.PRIVATE_REPLY_PERMISSION_REQUIRED, []))
                self.assertEqual(sorted(self.destinations()), ["g", "p"])

    async def test_muted_group_is_not_tried_after_private_is_refused(self):
        self.refuse(private=UserPrivacyRestrictedError(request=None))
        await self.set_group(muted_until=(datetime.now(timezone.utc) + timedelta(days=1)).isoformat(timespec="seconds"))
        self.assertEqual(await self.reply("p"), (h.GROUP_WRITE_CLOSED, []))
        await self.set_group(muted_until=None, enabled=0)
        self.assertEqual(await self.reply("p"), (h.GROUP_STOPPED, []))
        self.assertEqual(self.destinations(), ["p", "p"])

    async def test_first_contact_goes_straight_to_private(self):
        self.assertFalse(await self.store.has_incoming_dm(self.account_id, BUYER))
        self.assertEqual(await self.reply("p"), (None, ["p"]))
        self.assertEqual(self.destinations(), ["p"])

    async def test_account_wide_failure_has_no_fallback(self):
        for mode in ("p", "g"):
            with self.subTest(mode=mode):
                self.poster.limited_until = 0
                self.client.send_message.reset_mock()
                error = FloodWaitError(request=None, capture=30)
                self.refuse(private=error, group=error)
                reason, used = await self.reply(mode)
                self.assertTrue(reason)
                self.assertEqual((used, self.destinations()), ([], [mode]))

    async def test_uncertain_send_is_raised_without_fallback(self):
        # Telethon reports repeated server errors as a plain ValueError.
        for error in (asyncio.TimeoutError(), ConnectionError(), OSError(), RPCError(None, "INTERNAL", 500),
                      RPCError(None, "Timeout", -503), ValueError("Request was unsuccessful 6 time(s)")):
            for mode in ("p", "g"):
                with self.subTest(repr(error), mode=mode):
                    self.client.send_message.reset_mock()
                    self.refuse(private=error, group=error)
                    with self.assertRaises(type(error)) as raised:
                        await self.reply(mode)
                    self.assertIs(raised.exception, error)
                    self.assertEqual(self.destinations(), [mode])

    async def test_connection_error_before_sending_is_an_ordinary_failure(self):
        self.client.get_input_entity.side_effect = ConnectionError("offline")
        self.assertEqual(await self.reply("p"), ("offline", []))
        self.client.send_message.assert_not_awaited()

    async def test_bookkeeping_error_after_sending_is_not_an_ordinary_failure(self):
        with patch.object(self.store, "touch_dm", AsyncMock(side_effect=RuntimeError)):
            with self.assertRaises(RuntimeError):
                await self.reply("p")
        self.assertEqual(self.destinations(), ["p"])

    async def queued_lead(self):
        await self.store.queue_lead_v2(
            group_id=GROUP, msg_id=7, account_id=self.account_id, sender_id=BUYER, sender_name="Buyer",
            sender_username=None, group_title="Group", msg_link="https://t.me/example/7",
            body=self.lead["body"], category="purchase", score=90,
        )
        await self.store.update_lead(GROUP, 7, report_msg_id=70)

    def lead_button(self, data, message_id=70):
        return NS(data=data, from_user=h.TgUser(ADMIN), answer=AsyncMock(),
                  message=NS(chat=h.TgChat.of(ADMIN), message_id=message_id, reply=AsyncMock()))

    async def assert_uncertain_is_logged(self):
        rows = await self.store.q("SELECT ok,error FROM lead_replies")
        self.assertEqual([tuple(row) for row in rows], [(0, h.SEND_UNCERTAIN)])
        self.assertEqual(self.control._lead_delivering, set())

    async def test_uncertain_custom_reply_is_reported(self):
        await self.queued_lead()
        self.refuse(group=ConnectionError("secret detail"))
        self.control._custom[(ADMIN, 70, ADMIN)] = (GROUP, 7, "g", time.monotonic() + 60)
        await self.send_to_bot("سلام", reply=70)
        self.assertIn(f"⚠️ {h.SEND_UNCERTAIN}", self.bot_said())
        self.assertNotIn("نرسید", self.bot_said())
        self.assertNotIn("secret detail", self.bot_said())
        await self.assert_uncertain_is_logged()

    async def test_uncertain_template_reply_is_reported(self):
        await self.queued_lead()
        self.refuse(group=asyncio.TimeoutError())
        template_id = await self.store.add_template("سلام")
        cq = self.lead_button(f"ld:s:{GROUP}:7:{template_id}:g")
        await self.control.on_lead_action(cq)
        cq.answer.assert_awaited_once_with(f"⚠️ {h.SEND_UNCERTAIN}", show_alert=True)
        await self.assert_uncertain_is_logged()

    async def test_uncertain_ai_draft_is_reported(self):
        await self.queued_lead()
        await self.st.set("lead_ai", 1)
        self.refuse(group=asyncio.TimeoutError())
        self.bot.send_message.return_value = NS(message_id=71)
        self.control._ai_drafts[(ADMIN, 71)] = h.LeadAIDraft(
            lead_id=(GROUP, 7), report_id=70, owner_id=ADMIN, body="سلام", expires=time.monotonic() + 60)
        await self.control.on_lead_action(self.lead_button(f"ld:ais:{GROUP}:7", 71))
        text = self.bot.edit_message_text.await_args.args[0]
        self.assertTrue(text.startswith(f"⚠️ {h.SEND_UNCERTAIN}"), text)
        await self.assert_uncertain_is_logged()

    async def test_incoming_dm_is_also_found_in_the_threads(self):
        self.assertFalse(await self.store.has_incoming_dm(self.account_id, BUYER))
        await self.store.touch_dm(BUYER, None, "Buyer")
        self.assertTrue(await self.store.has_incoming_dm(self.account_id, BUYER))
        self.assertFalse(await self.store.has_incoming_dm(self.account_id, BUYER + 1))

    async def test_sender_is_resolved_by_username(self):
        self.lead["sender_username"] = "buyer"
        entities = {"buyer": types.InputPeerUser(BUYER, 2)}

        async def entity(key):
            if key not in entities:
                raise ValueError("unknown")
            return entities[key]

        self.client.get_input_entity.side_effect = entity
        self.assertEqual(await self.mgr._resolve_sender(self.client, self.lead), entities["buyer"])

        # The username now belongs to someone else: take the sender from the group message.
        entities["buyer"] = types.InputPeerUser(BUYER + 1, 3)
        expected = types.InputPeerUser(BUYER, 4)
        self.client.get_messages.return_value = NS(get_input_sender=AsyncMock(return_value=expected))
        self.assertEqual(await self.mgr._resolve_sender(self.client, self.lead), expected)
        self.client.get_messages.assert_awaited_once_with(GROUP, ids=self.lead["msg_id"])

        # Last resort: ask Telegram for the username, and still check the id.
        self.client.get_messages.return_value = None
        self.client.return_value = NS(users=[types.User(id=BUYER, access_hash=5)])
        peer = await self.mgr._resolve_sender(self.client, self.lead)
        self.assertEqual((peer.user_id, peer.access_hash), (BUYER, 5))
        self.assertIsInstance(self.client.await_args.args[0], functions.contacts.ResolveUsernameRequest)
        self.client.return_value = NS(users=[types.User(id=BUYER + 1, access_hash=6)])
        with self.assertRaises(LookupError):
            await self.mgr._resolve_sender(self.client, self.lead)

    async def test_flood_wait_while_resolving_is_not_hidden(self):
        self.client.get_input_entity.side_effect = FloodWaitError(request=None, capture=30)
        with self.assertRaises(FloodWaitError):
            await self.mgr._resolve_sender(self.client, self.lead)


class MuteExitTests(SpecCase):
    PERMANENT_UNTIL = datetime(2038, 1, 19, 3, 14, 7, tzinfo=timezone.utc)

    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.st.set("auto_leave", 1)
        self.until = (datetime.now(timezone.utc) + timedelta(days=60)).replace(microsecond=0)
        self.client.get_entity.return_value = types.Channel(
            1234, "Group", types.ChatPhotoEmpty(), datetime.now(timezone.utc), megagroup=True,
            banned_rights=types.ChatBannedRights(until_date=self.until, send_messages=True),
        )
        self.poster.leave = AsyncMock()

    async def muted_for(self, **age):
        until = self.until.isoformat(timespec="seconds")
        await self.set_group(muted_until=until, confirmed_mute_until=until, confirmed_mute_kind="personal",
                             confirmed_mute_started_at=self.ago(**age))

    async def test_setting_decides_when_a_muted_group_is_left(self):
        cases = ((None, 47, False), (None, 49, True), (1, 25, True), (5, 119, False), (5, 121, True),
                 (14, 14 * 24 - 1, False), (14, 14 * 24 + 1, True))
        for days, hours, leaves in cases:
            with self.subTest(days=days, hours=hours):
                await self.st.reset(["mute_exit_days"])
                if days is not None:
                    await self.st.set("mute_exit_days", days)
                await self.muted_for(hours=hours)
                due = await self.store.groups_for_mute_review(self.account_id, self.st.mute_exit_age())
                self.assertEqual([g["chat_id"] for g in due], [GROUP] if leaves else [])
                self.poster.leave.reset_mock()
                await self.poster.review_muted_groups()
                self.assertEqual(self.poster.leave.await_count, int(leaves))
                if leaves:
                    self.assertIn(f"{h.fa(days or 2)} روز", self.poster.leave.await_args.args[1])

    async def test_newly_confirmed_mute_is_not_left_at_once(self):
        # The start of the mute is not known until this review: it must not leave yet.
        await self.st.set("mute_exit_days", 1)
        await self.set_group(muted_until=self.until.isoformat(timespec="seconds"))
        await self.poster.review_muted_groups()
        self.poster.leave.assert_not_awaited()

    async def permanently_muted(self, kind="personal", *, confirmed=True):
        until = self.PERMANENT_UNTIL.isoformat(timespec="seconds")
        await self.set_group(muted_until=until, confirmed_mute_until=until if confirmed else None,
                             confirmed_mute_kind=kind if confirmed else None,
                             confirmed_mute_started_at=self.ago() if confirmed else None)

    async def test_permanent_mute_leaves_on_the_first_review(self):
        await self.st.set("mute_exit_days", 14)
        rights = types.ChatBannedRights(until_date=self.PERMANENT_UNTIL, send_messages=True)
        chat = self.client.get_entity.return_value
        for kind, confirmed in (("personal", True), ("everyone", True), ("everyone", False)):
            with self.subTest(kind=kind, confirmed=confirmed):
                chat.banned_rights = rights if kind == "personal" else None
                chat.default_banned_rights = rights if kind == "everyone" else None
                await self.permanently_muted(kind, confirmed=confirmed)
                self.poster.leave.reset_mock()
                await self.poster.review_muted_groups()
                self.poster.leave.assert_awaited_once_with(
                    GROUP, "سکوت تأییدشده برای همیشه", blocked=True, require_confirmation=True,
                )

    async def test_permanent_mute_must_still_be_permanent_on_review(self):
        await self.permanently_muted()
        await self.poster.review_muted_groups()
        self.poster.leave.assert_not_awaited()
        self.assertEqual((await self.group())["confirmed_mute_until"], self.until.isoformat(timespec="seconds"))

    async def test_permanent_mute_respects_leave_setting_and_account_state(self):
        self.client.get_entity.return_value.banned_rights.until_date = self.PERMANENT_UNTIL
        await self.permanently_muted()
        for auto_leave, enabled, limited in ((0, True, False), (1, False, False), (1, True, True)):
            with self.subTest(auto_leave=auto_leave, enabled=enabled, limited=limited):
                await self.st.set("auto_leave", auto_leave)
                self.poster.enabled = enabled
                self.poster.limited_until = time.monotonic() + 60 if limited else 0
                await self.poster.review_muted_groups()
                self.poster.leave.assert_not_awaited()

    async def test_damaged_value_means_two_days(self):
        self.assertEqual(self.st.get("mute_exit_days"), 2)
        for raw, days in (("0", 2), ("15", 2), ("-1", 2), ("abc", 2), ("", 2), ("1", 1), ("14", 14)):
            with self.subTest(raw):
                await self.store.set("set:mute_exit_days", raw)
                await self.st.load()
                self.assertEqual(self.st.mute_exit_age(), timedelta(days=days))


class PlainAdTests(SpecCase):
    LINKED = ("بیا @some_channel", "بیا t.me/some_channel", "سایت example.com")

    async def test_ad_is_sent_as_written(self):
        text = await self.ad("قیمت *ویژه* برای _امروز_")
        self.assertEqual(await self.poster.post_once(await self.group(), text), (True, ""))
        sent = self.client.send_message.await_args
        self.assertEqual(sent.args[0], GROUP)
        # only ordinary spaces may turn into no-break spaces (seeded variation)
        self.assertEqual(sent.args[1].replace("\u00a0", " "), text["body"])
        self.assertEqual(sent.kwargs, {"link_preview": False, "parse_mode": None})
        self.client.get_input_entity.assert_awaited_once_with(GROUP)
        request = self.client.await_args.args[0]
        self.assertIsInstance(request, h.functions.messages.SetTypingRequest)
        self.assertIsInstance(request.action, types.SendMessageTypingAction)
        row, = await self.store.q("SELECT ok, with_link FROM post_log")
        self.assertEqual((row["ok"], row["with_link"]), (1, 0))

    async def test_stored_text_with_a_link_is_never_sent(self):
        for body in self.LINKED:
            with self.subTest(body):
                self.assertFalse((await self.poster.post_once(await self.group(), await self.ad(body)))[0])
        self.client.send_message.assert_not_awaited()

    async def test_panel_refuses_a_text_with_a_link(self):
        kept = await self.ad("متن قبلی")
        for mode in ("text", f"tedl:{kept['id']}", "freetxt"):
            for body in self.LINKED:
                with self.subTest(mode, body=body):
                    self.bot.send_message.reset_mock()
                    self.prompt(mode)
                    await self.send_to_bot(body)
                    self.assertIn("این متن لینک یا آیدی @ دارد؛ برای گروه باید بدون آن باشد", self.bot_said())
        self.assertEqual([t["body"] for t in await self.store.texts()], ["متن قبلی"])
        self.assertIsNone(await self.store.get("free_reply_text"))
        self.prompt("text")
        await self.send_to_bot("متن بدون لینک")
        self.assertEqual([t["body"] for t in await self.store.texts()], ["متن قبلی", "متن بدون لینک"])

    async def two_versions(self, body, second):
        text = await self.ad(body)
        await self.store.ex("UPDATE ad_texts SET body_nolink=? WHERE id=?", (second, text["id"]))
        return await self.store.text_by_id(text["id"])

    async def test_old_ad_with_two_versions_is_sent_without_the_link(self):
        await self.st.set("ad_gap_floor", 0)
        self.poster.ad_limiter = h.AdLimiter(0, 0)
        await self.store.set_group_limit(GROUP, 20)
        for linked in self.LINKED:
            with self.subTest(linked):
                text = await self.two_versions(linked, "پیوی پیام بدید")
                self.assertEqual((await h.pick_text(self.store))["id"], text["id"])
                self.client.send_message.reset_mock()
                self.assertEqual(await self.poster.post_once(await self.group(), text), (True, ""))
                self.client.send_message.assert_awaited_once_with(
                    GROUP, "پیوی پیام بدید", link_preview=False, parse_mode=None)
                await self.store.del_text(text["id"])

    async def test_first_version_wins_and_two_linked_versions_are_not_sent(self):
        text = await self.two_versions("متن اصلی", "نسخهٔ دوم")
        self.assertEqual(h.ad_body(text), "متن اصلی")
        await self.store.del_text(text["id"])
        for second in (None, "", "بیا @other_channel"):
            with self.subTest(second):
                text = await self.two_versions("بیا @some_channel", second)
                self.assertIsNone(await h.pick_text(self.store))
                self.assertFalse((await self.poster.post_once(await self.group(), text))[0])
                self.assertIn("ارسال نمی‌شود", (await self.panel.v_text(text["id"], 0)).text)
        self.client.send_message.assert_not_awaited()

    async def test_panel_shows_the_version_that_is_sent(self):
        text = await self.two_versions("بیا @some_channel", "پیوی پیام بدید")
        cq = NS(message=NS(chat=NS(id=ADMIN), message_id=1), from_user=NS(id=ADMIN))
        views = [await self.panel.v_text(text["id"], 0), await self.panel.r_tdel(cq, [str(text["id"])]),
                 await self.panel.r_input(cq, ["tedl", str(text["id"])])]
        for view in views:
            self.assertIn("پیوی پیام بدید", view.text)
            self.assertNotIn("some_channel", view.text)
        self.assertIn("نسخهٔ بدون لینک", views[0].text)
        listing = await self.panel.v_texts(0)
        self.assertIn("پیوی پیام بدید", str([b.text for row in listing.kb.inline_keyboard for b in row]))
        for shown in (listing.text, (await self.panel.v_home()).text, await self.control.build_report(0)):
            self.assertNotIn("ارسال نمی‌شو", shown)
        self.prompt(f"tedl:{text['id']}")
        await self.send_to_bot("متن تازه")
        self.assertEqual(h.ad_body(await self.store.text_by_id(text["id"])), "متن تازه")

    async def log_ads(self, sent, checked, deleted, text_id=1):
        await self.store.ex("DELETE FROM post_log")
        for number in range(sent):
            await self.store.log_post(GROUP, text_id, True, msg_id=number + 1, account_id=self.account_id)
            if number < checked:
                await self.store.post_checked(GROUP, number + 1, number < deleted)

    async def test_deleted_share_counts_only_checked_posts(self):
        text = await self.ad()
        await self.log_ads(20, 10, 5, text["id"])
        (_, deleted, _, numbers), = (await self.control.best_texts())[0]
        self.assertEqual((deleted, numbers["checked"], numbers["deleted"]), (50, 10, 5))
        report = await self.control.build_report(0)
        self.assertIn("پاک‌شده: ۵ از ۱۰ بررسی‌شده", report)
        for shown in (report, (await self.panel.v_text_rank()).text):
            self.assertIn(h.deleted_share(50.0, 10), shown)
        for view in (await self.panel.v_text(text["id"], 0), await self.panel.v_group(GROUP, 0)):
            self.assertRegex(view.text, "۵ (پاک‌شده )?از ۱۰ بررسی‌شده")
        await self.log_ads(20, 0, 0, text["id"])  # nothing known about deletions is not the same as none
        self.assertIsNone((await self.control.best_texts())[0][0][1])
        self.assertIn("بررسی نشده", (await self.panel.v_text_rank()).text)

    async def test_group_that_deletes_most_ads_is_left_after_the_first_week(self):
        # (sent, checked, deleted, days of membership)
        for sent, checked, deleted, days, dead in (
            (6, 6, 3, 8, True), (20, 10, 9, 30, True), (20, 10, 5, 8, True), (12, 6, 3, 7, True),
            (6, 6, 2, 8, False), (20, 10, 4, 8, False), (20, 5, 5, 8, False), (12, 12, 12, 6, False), (0, 0, 0, 8, False),
        ):
            with self.subTest(sent=sent, checked=checked, deleted=deleted, days=days):
                await self.log_ads(sent, checked, deleted)
                await self.set_group(joined_at=self.ago(days=days))
                reason = await self.poster._dead_reason(await self.group(), 0, {}, set(), 3, confirm=False)
                self.assertEqual(reason, "اکثر تبلیغ‌ها پاک می‌شود" if dead else None)

    async def test_deletions_of_an_earlier_membership_do_not_count(self):
        await self.log_ads(12, 12, 10)
        await self.store.ex("UPDATE post_log SET sent_at=? WHERE msg_id<=10", (self.ago(days=12),))
        for days, counted, dead in ((13, (12, 10), True), (8, (2, 0), False)):
            with self.subTest(days):
                await self.set_group(joined_at=self.ago(days=days))
                self.assertEqual(await self.store.group_deletions(GROUP), counted)
                reason = await self.poster._dead_reason(await self.group(), 0, {}, set(), 3, confirm=False)
                self.assertEqual(reason is not None, dead)

    async def test_ai_menu_names_an_ad_by_the_version_that_is_sent(self):
        text = await self.two_versions("بیا @some_channel", "پیوی پیام بدید")
        await self.store.set_text_ai_context(text["id"], "اطلاعات")
        cq = NS(message=NS(chat=NS(id=ADMIN), message_id=1), from_user=NS(id=ADMIN), answer=AsyncMock())
        with patch.object(self.control, "_ai_reply_unavailable", AsyncMock(return_value="")), \
                patch.object(self.control, "_redraw_lead", AsyncMock()) as redraw:
            await self.control._ai_campaign_menu(cq, self.lead, 0)
        labels = [b.text for row in redraw.await_args.kwargs["kb"].inline_keyboard for b in row]
        self.assertTrue(any("پیوی پیام بدید" in label for label in labels), labels)
        self.assertNotIn("some_channel", str(labels))

    async def test_unknown_join_date_never_counts_as_past_the_first_week(self):
        await self.log_ads(10, 10, 10)
        for joined_at in (None, "", "damaged"):
            with self.subTest(joined_at):
                await self.set_group(joined_at=joined_at)
                self.assertIsNone(await self.poster._dead_reason(await self.group(), 0, {}, set(), 3, confirm=False))

    async def test_link_feature_is_gone(self):
        # Written in two parts, so that searching the repository for these names finds nothing.
        names = ["_".join(parts) for parts in (
            ("probe", "links"), ("group", "wants", "link"), ("has", "link"), ("LINK", "IN", "TEXT", "RE"),
            ("NO", "LINK", "RULE", "RE"), ("LINK", "OK", "RULE", "RE"), ("link", "rule", "from", "text"),
            ("set", "link", "status"), ("reset", "link", "detection"), ("link", "summary"), ("r", "glink"),
            ("r", "link", "reset"), ("link", "probe"), ("ad", "links"), ("allow", "nolink"),
        )]
        source = Path(h.__file__).read_text(encoding="utf-8")
        for name in names:
            with self.subTest(name):
                self.assertNotRegex(source, rf"\b{name}\b")
        self.assertNotIn("link", self.panel.CATEGORIES)
        self.assertNotIn("tnl", self.panel.PROMPTS)


class MemoryGuardTests(unittest.TestCase):
    def test_levels_and_way_back_below_75_percent(self):
        guard = h.MemoryGuard(100)
        for step, (used, level, changed) in enumerate((
            (79.9, "ok", False), (80, "soft", True), (75, "soft", False), (74.9, "ok", True),
            (79.9, "ok", False),                                  # 75 to 80% alone is no pressure
            (100, "hard", True), (99.9, "hard", False), (90, "hard", False), (100, "hard", False),
            (89.9, "soft", True), (99.9, "soft", False),          # 90 to 100% alone is not hard
            (100, "hard", True), (80, "soft", True), (75, "soft", False),
            (120, "hard", True), (76, "soft", True), (130, "hard", True), (74.9, "ok", True),
        )):
            with self.subTest(step=step, used=used):
                self.assertEqual((guard.update(used), guard.level), (changed, level))

    def test_zero_turns_the_check_off(self):
        guard = h.MemoryGuard(0)
        self.assertFalse(guard.update(1e9))
        self.assertEqual(guard.level, "ok")


class MemoryPressureTests(SpecCase):
    env = {"MEMORY_LIMIT_MB": "1"}

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.text = await self.ad()
        for patcher in (patch.object(h, "rss_mb", return_value=50.0),
                        patch.object(h, "pick_group", AsyncMock(return_value=await self.group())),
                        patch.object(self.st, "in_quiet_hours", return_value=False)):
            patcher.start()
            self.addCleanup(patcher.stop)

    async def measure(self, naps=1):
        with patch.object(h, "free_memory") as freed:
            await run_loop(h.memory_loop(self.mgr), naps)
        return freed.call_count

    async def test_posting_stops_and_answers_continue(self):
        await self.measure()
        self.assertEqual(self.mgr.memory.level, "hard")
        await run_loop(self.poster.posting_loop(), 3)
        self.client.send_message.assert_not_awaited()
        for mode in ("g", "p"):
            with self.subTest(mode):
                self.assertIsNone(await self.mgr.send_reply(self.lead, "سلام", mode))
        self.mgr.memory.level = "ok"
        self.client.send_message.reset_mock()
        # one nap is the typing pause before the message, the next is the loop waiting
        await run_loop(self.poster.posting_loop(), 2)
        self.client.send_message.assert_awaited_once()

    async def test_panel_and_manual_messages_stay_open(self):
        await self.measure()
        view = await self.panel.v_home()
        self.assertIn("رم ربات پر است", view.text)
        self.assertIn("از ۱ مگابایت", view.text)
        await self.store.touch_dm(BUYER, None, "Buyer")
        await self.store.map_control_msg(99, BUYER, self.account_id)
        await self.send_to_bot("در خدمتم", reply=99)
        self.client.send_message.assert_awaited_once_with(types.InputPeerUser(BUYER, 1), "در خدمتم")
        self.client.send_message.reset_mock()
        await self.control.cmd_now(h.Message(self.bot, 201, h.TgChat.of(ADMIN), h.TgUser(ADMIN), text="/now"))
        self.client.send_message.assert_awaited_once()

    async def test_automatic_work_per_level(self):
        await self.store.queue_join("https://t.me/somegroup")
        self.poster._free_reply = AsyncMock()
        # level: (joins, pruning, free replies, dialog sync)
        for level, expected in (("ok", (1, 1, 1, 1)), ("soft", (0, 0, 1, 1)), ("hard", (0, 0, 0, 0))):
            with self.subTest(level):
                self.mgr.memory.level = level
                self.poster._free_reply.reset_mock()
                self.poster._watched = set()  # an account without groups syncs right away
                with patch.object(self.poster, "_do_join", AsyncMock()) as join, \
                        patch.object(self.poster, "_dead_reason", AsyncMock(return_value=None)) as judge, \
                        patch.object(self.poster, "sync_dialogs", AsyncMock()) as sync:
                    await run_loop(self.mgr.join_loop(), 1)
                    await self.poster._prune_round()
                    await self.poster._schedule_free_reply(GROUP, 1, "بیا پیوی", "a")
                    await run_loop(self.poster.dialog_sync_loop(), 1)
                done = (join.await_count, judge.await_count, self.poster._free_reply.call_count, sync.await_count)
                self.assertEqual(done, expected)

    async def test_one_notice_per_change(self):
        self.assertEqual(await self.measure(naps=4), 1)
        self.mgr.notify.assert_awaited_once()
        self.assertIn("🔴", self.mgr.notify.await_args.args[0])

    async def test_memory_is_freed_only_under_pressure(self):
        self.mgr.memory.limit_mb = 100
        # one measurement every 30 seconds: (used, freed)
        steps = ((79, 0), (80, 1), (85, 0), (76, 1), (74, 0), (79, 0), (82, 1), (74, 0), (100, 1), (90, 0), (90, 1), (74, 0), (60, 0))
        freed, seen = [], []

        def measure():
            seen.append(len(freed))
            return steps[len(seen) - 1][0]

        clock = NS(monotonic=Mock(side_effect=range(0, 30 * len(steps), 30)))
        with patch.object(h, "rss_mb", side_effect=measure), patch.object(h, "time", clock), \
                patch.object(h, "free_memory", side_effect=lambda: freed.append(1)):
            await run_loop(h.memory_loop(self.mgr), len(steps))
        seen.append(len(freed))
        self.assertEqual([after - before for before, after in zip(seen, seen[1:])], [count for _, count in steps])

    async def test_home_follows_the_level(self):
        self.mgr.memory.limit_mb = 100
        for used, paused in ((85, True), (76, True), (74, False)):
            self.mgr.memory.update(used)
            with self.subTest(used), patch.object(h, "rss_mb", return_value=used):
                text = (await self.panel.v_home()).text
                self.assertEqual("رم ربات پر است" in text, paused)
                self.assertIn("تا زیر ۷۵٪" if paused else "عادی", text)

    async def test_accounts_start_one_by_one(self):
        for name in ("second", "third"):
            await self.store.add_account(name)
        accounts = len(await self.store.accounts())
        self.mgr.start = AsyncMock(return_value=True)
        delays = await run_loop(self.mgr.start_all(), 99)
        self.assertEqual((self.mgr.start.await_count, len(delays)), (accounts, accounts - 1))
        self.assertTrue(all(45 <= delay <= 90 for delay in delays))

    async def test_dialog_sync_is_daily_and_only_sometimes_at_start(self):
        for chance, at_start in ((0.29, 1), (0.31, 0)):
            with self.subTest(chance), patch.object(h.random, "random", return_value=chance), \
                    patch.object(self.poster, "sync_dialogs", AsyncMock()) as sync:
                delay, = await run_loop(self.poster.dialog_sync_loop(), 1)
                self.assertEqual(sync.await_count, at_start)
                self.assertTrue(24 * 3600 <= delay <= 25.5 * 3600)

    async def test_failed_dialog_sync_is_tried_again_soon(self):
        self.poster._watched = set()
        for error, expected in ((OSError(), 900), (FloodWaitError(request=None, capture=60), 900),
                                (FloodWaitError(request=None, capture=4000), 4005)):
            with self.subTest(error=error), \
                    patch.object(self.poster, "sync_dialogs", AsyncMock(side_effect=[error, 0])) as sync:
                retry, usual = await run_loop(self.poster.dialog_sync_loop(), 2)
                self.assertEqual((sync.await_count, retry), (2, expected))
                self.assertTrue(24 * 3600 <= usual <= 25.5 * 3600)

    async def test_dialog_sync_waits_longer_after_each_failure(self):
        self.poster._watched = set()
        flood = [FloodWaitError(request=None, capture=seconds) for seconds in (60, 9000, 200000)]
        results = [OSError(), flood[0], OSError(), flood[1], *[OSError()] * 5, flood[2], 0, OSError()]
        with patch.object(self.poster, "sync_dialogs", AsyncMock(side_effect=results)):
            delays = await run_loop(self.poster.dialog_sync_loop(), len(results))
        minutes = [delay / 60 for delay in delays]
        self.assertEqual(minutes[:3], [15, 30, 60])
        self.assertEqual(delays[3], 9005)  # Telegram asked for more than the two hours due
        self.assertEqual(minutes[4:9], [240, 480, 960, 1440, 1440])
        self.assertEqual(delays[9], 200005)
        self.assertTrue(1440 <= minutes[10] <= 1530)
        self.assertEqual(minutes[11], 15)  # a success starts over

    async def test_sync_keeps_a_group_joined_meanwhile(self):
        async def dialogs():
            await self.store.upsert_group(GROUP - 1, "New", None, 10, self.account_id)
            for dialog in ():
                yield dialog

        self.client.iter_dialogs = dialogs
        await self.poster.sync_dialogs()
        self.assertEqual(self.poster._watched, {GROUP - 1})


class SmallFixTests(SpecCase):
    def test_private_group_links_are_found(self):
        for text, links in (
            ("t.me/c/1234567890", ["https://t.me/c/1234567890"]),
            ("بیا http://t.me/c/123 اینجا", ["https://t.me/c/123"]),
            ("https://t.me/c/123/456 t.me/c/123/4/5", []),  # messages, not groups
            ("t.me/somegroup/1234 t.me/some_bot", []),
            ("t.me/somegroup https://t.me/+AbCdEf", ["https://t.me/somegroup", "https://t.me/+AbCdEf"]),
        ):
            with self.subTest(text):
                self.assertEqual(h.find_group_links(text), links)
        self.assertEqual(h.telegram_join_input("https://t.me/c/123"), types.PeerChannel(123))

    async def test_open_prompt_comes_before_the_credential_filter(self):
        for mode in ("acc_phone", "acc_qr_phone", "acc_email", "acc_email_code", "acc_code", "acc_pass", "accountapi:1",
                     "join", "source", "coopgroup", "leadapi", "leadmodel", "tedl:1"):
            with self.subTest(mode), patch.object(self.panel, "on_input", AsyncMock()) as on_input:
                self.prompt(mode)
                await self.send_to_bot(API_HASH)
                on_input.assert_awaited_once()
        self.bot.delete_message.assert_not_awaited()

    async def test_published_prompts_still_refuse_credentials(self):
        for mode in ("text", "tpl", "freetxt", "adfacts", "leadfacts", "aibusiness"):
            with self.subTest(mode), patch.object(self.panel, "on_input", AsyncMock()) as on_input:
                self.bot.delete_message.reset_mock()
                self.prompt(mode)
                await self.send_to_bot(API_HASH)
                on_input.assert_not_awaited()
                self.bot.delete_message.assert_awaited_once_with(ADMIN, 200)
                await self.send_to_bot("یک متن معمولی")
                on_input.assert_awaited_once()

    def test_env_numbers(self):
        for raw, value in (("7", 7), (" 8 ", 8), ("-3", -3), ("", 5), ("  ", 5)):
            with self.subTest(raw), patch.dict(os.environ, {"SPEC_NUMBER": raw}):
                self.assertEqual(h._env_int("SPEC_NUMBER", 5), value)
        self.assertEqual(h._env_int("SPEC_NUMBER_NOT_SET", 5), 5)
        for name, raw in (("JOINS_PER_DAY", "3.5"), ("TG_API_ID", API_HASH), ("TZ_OFFSET_HOURS", "tehran")):
            output = io.StringIO()
            with self.subTest(name), patch.dict(os.environ, {name: raw}), contextlib.redirect_stdout(output):
                with self.assertRaises(SystemExit) as stopped:
                    h.Config()
                self.assertEqual(stopped.exception.code, 1)
                self.assertIn(name, output.getvalue())
                self.assertNotIn(raw, output.getvalue())  # it may be a secret on the wrong line

    def test_env_numbers_of_the_settings(self):
        for name, key in (("WARMUP_DAYS", "warmup_days"), ("LEAD_COOLDOWN_HOURS", "lead_cooldown_h")):
            with self.subTest(name), patch.dict(os.environ, {name: "9"}):
                self.assertEqual(self.st.defaults()[key], 9)
            output = io.StringIO()
            with self.subTest(name), patch.dict(os.environ, {name: "abc"}), contextlib.redirect_stdout(output):
                with self.assertRaises(SystemExit):
                    self.st.defaults()
                self.assertIn(name, output.getvalue())

    async def test_activity_is_kept_as_long_as_pruning_needs_it(self):
        def day(age):
            return (datetime.now(timezone.utc) + timedelta(hours=self.store.tz_offset, days=-age)).strftime("%Y-%m-%d")

        for judge_after, kept in ((30, [10, 20, 29]), (3, [10])):
            with self.subTest(judge_after):
                await self.store.ex("DELETE FROM activity")
                for age in (10, 20, 29, 40):
                    await self.store.ex("INSERT INTO activity(group_id,day,hour,n) VALUES(?,?,0,1)", (GROUP, day(age)))
                with patch.object(h, "free_memory"):  # the daily clean-up is in the third round
                    await run_loop(h.maintenance_loop(self.store, judge_after), 4)
                rows = await self.store.q("SELECT day FROM activity ORDER BY day DESC")
                self.assertEqual([row["day"] for row in rows], [day(age) for age in kept])

    async def test_now_command_sends_an_ad(self):
        await self.ad("تبلیغ فوری")
        await self.send_to_bot("/now")
        self.client.send_message.assert_awaited_once_with(GROUP, "تبلیغ فوری", link_preview=False, parse_mode=None)
        self.assertIn("ارسال شد", self.bot_said())

    async def test_memory_limit_follows_the_usage_after_start(self):
        with patch.dict(os.environ):
            os.environ.pop("MEMORY_LIMIT_MB", None)
            self.assertEqual(h.Config().memory_limit_mb, 380)
        client = AsyncMock(add_event_handler=Mock())
        done = AsyncMock()
        for limit, used, expected in ((380, 200, 380), (380, 300, 480), (0, 300, 0)):
            self.mgr.memory.limit_mb = limit
            with self.subTest(limit=limit, used=used), contextlib.ExitStack() as stack:
                for owner, name, value in (
                    (h, "TelegramClient", Mock(return_value=client)), (h, "rss_mb", Mock(return_value=used)),
                    (h, "free_memory", Mock()), (h.gc, "freeze", Mock()), (h, "memory_loop", done),
                    (h, "maintenance_loop", done), (h, "_watch_control_bot", done), (self.mgr, "start_all", done),
                    (self.mgr, "retry_pending_leads_loop", done), (self.mgr, "join_loop", done),
                    (self.mgr, "source_scan_loop", done), (self.mgr, "speed_loop", done), (self.mgr, "proxy_loop", done), (self.mgr, "source_loop", done), (self.mgr, "photo_loop", done), (self.mgr, "spambot_loop", done),
                    (h.Control, "ai_review_loop", done), (h.Control, "ai_cache_loop", done), (h.Control, "report_loop", done),
                    (h.Control, "answers_topic_loop", done),
                ):
                    stack.enter_context(patch.object(owner, name, value))
                await asyncio.wait_for(h._serve(self.cfg, self.store, self.st, self.mgr), 5)
                self.assertEqual(self.mgr.memory.limit_mb, expected)

    async def test_buttons_of_a_removed_settings_section(self):
        await self.st.set("gap_min", 20)
        removed = "_".join(("link", "probe"))
        for data in ("h:setc:link", "h:setrst:link", "h:setrst", f"h:setn:{removed}:1", f"h:hint:{removed}"):
            with self.subTest(data):
                answer = AsyncMock()
                message = h.Message(self.bot, 200, h.TgChat.of(ADMIN), h.TgUser(ADMIN), text="")
                await self.panel.on_callback(h.CallbackQuery(data, h.TgUser(ADMIN), message, answer))
                answer.assert_awaited_once_with("این منو قدیمی است. دوباره /start را بزن.", True)
        self.bot.edit_message_text.assert_not_awaited()
        self.assertEqual(self.st.get("gap_min"), 20)  # no other section was reset
        for cat in self.panel.CATEGORIES:
            with self.subTest(cat):
                self.assertTrue((await self.panel.r_setcat(None, [cat])).text)

    async def test_loops_survive_an_unexpected_error(self):
        broken = AsyncMock(side_effect=TypeError("bug"))
        with patch.object(self.st, "in_quiet_hours", return_value=False), \
                patch.object(self.poster, "ad_gap_remaining", broken):
            self.assertEqual(await run_loop(self.poster.posting_loop(), 3), [60] * 3)
        self.assertEqual(broken.await_count, 3)
        with patch.object(self.store, "next_join", AsyncMock(side_effect=TypeError("bug"))) as next_join:
            self.assertEqual(await run_loop(self.mgr.join_loop(), 3), [300] * 3)
        self.assertEqual(next_join.await_count, 3)

    async def test_loops_can_be_cancelled(self):
        for name, owner, inner in (("posting_loop", self.poster, (self.poster, "ad_gap_remaining")),
                                   ("join_loop", self.mgr, (self.store, "next_join"))):
            entered = asyncio.Event()

            async def wait_forever(*args):
                entered.set()
                await asyncio.Event().wait()

            with self.subTest(name), patch.object(self.st, "in_quiet_hours", return_value=False), \
                    patch.object(*inner, wait_forever):
                task = asyncio.create_task(getattr(owner, name)())
                await asyncio.wait_for(entered.wait(), 5)
                task.cancel()
                done, _ = await asyncio.wait({task}, timeout=5)
                self.assertTrue(done)
                self.assertTrue(task.cancelled())

    def test_sales_catalog_with_missing_handles(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "catalog.json"
            for value in (None, "", "bad handle"):
                with self.subTest(value):
                    path.write_text(json.dumps({
                        "paid_bot": "Paid_bot", "free_bot": value, "channel": value, "plans": [],
                        "checked_at": datetime.now(timezone.utc).isoformat(),
                    }), encoding="utf-8")
                    desk = herald_sales.SalesDesk(str(path))
                    self.assertIsInstance(desk.offer("price", "direct", "قیمت چنده؟", links=True), herald_sales.Offer)
                    self.assertEqual(desk.allowed_links("بیا @Paid_bot و @other_one").split(), ["بیا", "و", "@other_one"])


if __name__ == "__main__":
    unittest.main()
