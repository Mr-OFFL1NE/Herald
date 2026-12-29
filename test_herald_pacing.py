"""Acceptance tests for the limits on ads and the @SpamBot check. Nothing here reaches Telegram."""
import asyncio
import json
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from telethon.errors import (
    FloodWaitError, InputUserDeactivatedError, PeerFloodError, RPCError,
    UserDeactivatedError, UserIsBlockedError, UserPrivacyRestrictedError, YouBlockedUserError,
)
from telethon.tl import functions, types

import herald as h
from test_herald_spec import BUYER, GROUP, SpecCase, run_loop

FREE = "Good news, no limits are currently applied to your account. You're free as a bird!"
LIMITED = "Unfortunately, your account is now limited until 4 Dec 2090, 12:30 UTC."
LIMIT_END = datetime(2090, 12, 4, 12, 30, tzinfo=timezone.utc).timestamp()


class PacingCase(SpecCase):
    env = {"PROXY_ENABLED": "0", "GLOBAL_AD_GAP_SECONDS": "0", "GLOBAL_ADS_PER_HOUR": "0"}

    async def post(self, text=None):
        return await self.poster.post_once(await self.group(), text or await self.ad())


class GroupPlanTests(PacingCase):
    async def test_first_ad_waits_the_time_drawn_for_the_group(self):
        for n in range(1, 60):
            await self.store.upsert_group(GROUP - n, f"G{n}", None, 100, self.account_id)
        await self.store.plan_groups()
        waits = {g["chat_id"]: g["ad_wait_h"] for g in await self.store.all_groups()}
        self.assertTrue(all(12 <= wait <= 40 for wait in waits.values()))
        self.assertGreater(len(set(waits.values())), 10)
        await self.store.ex("UPDATE groups SET cap_day='2000-01-01'")
        await self.store.plan_groups()
        self.assertEqual({g["chat_id"]: g["ad_wait_h"] for g in await self.store.all_groups()}, waits)

    async def test_ads_before_and_after_the_wait(self):
        await self.set_group(ad_wait_h=30, joined_at=self.ago(hours=29))
        self.assertIsNone(await h.pick_group(self.store, self.cfg, self.st, self.account_id))
        ok, reason = await self.post()
        self.assertFalse(ok)
        self.assertIn("۳۰ ساعت", reason)
        self.client.send_message.assert_not_awaited()
        await self.set_group(joined_at=self.ago(hours=31))
        self.assertIsNotNone(await h.pick_group(self.store, self.cfg, self.st, self.account_id))
        self.assertEqual(await self.post(), (True, ""))

    async def test_daily_cap_is_1_to_3_and_drawn_once_a_day(self):
        for n in range(1, 60):
            await self.store.upsert_group(GROUP - n, f"G{n}", None, 100, self.account_id)

        async def caps():
            await self.store.plan_groups()
            return [g["day_cap"] for g in await self.store.all_groups()]
        first = await caps()
        self.assertEqual(set(first), {1, 2, 3})
        self.assertEqual(await caps(), first)
        with patch.object(self.store, "local_day", lambda: "2090-01-01"):
            self.assertNotEqual(await caps(), first)

    async def test_cap_stops_the_group(self):
        await self.st.set("ad_gap_floor", 0)
        await self.set_group(ad_wait_h=12, day_cap=2, cap_day=self.store.local_day())
        text = await self.ad()
        self.assertEqual([(await self.post(text))[0] for _ in range(3)], [True, True, False])

    async def test_panel_limits_and_the_cap(self):
        await self.set_group(day_cap=3)
        self.assertEqual(h.group_day_limit(await self.group(), self.st), 3)
        await self.st.set("posts_per_group", 2)
        self.assertEqual(h.group_day_limit(await self.group(), self.st), 2)
        self.assertEqual(await self.st.set("posts_per_group", 9), 3)
        await self.store.set("set:posts_per_group", "12")  # saved by an older version
        await self.st.load()
        self.assertEqual(self.st.get("posts_per_group"), 3)
        await self.store.set_group_limit(GROUP, 7)
        self.assertEqual(h.group_day_limit(await self.group(), self.st), 7)
        for view in (await self.panel.v_groups(0), await self.panel.v_group(GROUP, 0)):
            self.assertIsInstance(view, h.View)


class TextHistoryTests(PacingCase):
    async def test_recent_texts_of_the_group_are_avoided(self):
        ids = [(await self.ad(f"متن {word}"))["id"] for word in ("یک", "دو", "سه", "چهار")]
        for text_id in ids[:3]:
            await self.store.record_group_text(GROUP, text_id)
        for _ in range(20):
            self.assertIn((await h.pick_text(self.store, GROUP))["id"], (ids[0], ids[3]))
        other = {(await h.pick_text(self.store, GROUP - 1))["id"] for _ in range(100)}
        self.assertEqual(other, set(ids))

    async def test_a_single_text_is_still_sent_and_recorded(self):
        text = await self.ad()
        self.assertEqual(await self.post(text), (True, ""))
        self.assertEqual(await self.store.recent_group_texts(GROUP), [text["id"]])
        self.assertEqual((await h.pick_text(self.store, GROUP))["id"], text["id"])

    async def test_failed_ad_is_not_recorded(self):
        self.client.send_message.side_effect = PeerFloodError(None)
        self.assertFalse((await self.post())[0])
        self.assertEqual(await self.store.recent_group_texts(GROUP), [])


class LimiterTests(PacingCase):
    def test_gap_and_hourly_cap(self):
        limiter, now = h.AdLimiter(60, 3), 10_000.0
        with patch.object(h.time, "monotonic", lambda: now):
            self.assertEqual(limiter.take(), 0)
            self.assertEqual(limiter.take(), 60)
            for now in (10_060.0, 10_120.0):
                self.assertEqual(limiter.take(), 0)
            now = 10_200.0
            self.assertEqual(limiter.take(), 3400)
            now = 13_601.0
            self.assertEqual(limiter.take(), 0)

    async def test_accounts_share_it_and_answers_ignore_it(self):
        limiter = self.poster.ad_limiter = h.AdLimiter(60, 0)
        limiter.take()
        ok, reason = await self.post()
        self.assertFalse(ok)
        self.assertIn("سقف سرعت", reason)
        self.client.send_message.assert_not_awaited()
        self.assertIsNone(await self.mgr.send_reply(self.lead, "سلام", "g"))

    async def test_slot_is_returned_only_when_nothing_was_sent(self):
        limiter = self.poster.ad_limiter = h.AdLimiter(60, 0)

        async def stop(_):
            self.poster.enabled = False
        self.poster.typing_sleep = stop
        self.assertFalse((await self.post())[0])  # stopped while typing
        self.client.send_message.assert_not_awaited()
        self.assertEqual(limiter.remaining(), 0)

        self.poster.enabled, self.poster.typing_sleep = True, AsyncMock()
        self.client.send_message.side_effect = ConnectionError  # it may have arrived
        self.assertFalse((await self.post())[0])
        self.assertGreater(limiter.remaining(), 0)

        limiter = self.poster.ad_limiter = h.AdLimiter(60, 0)
        self.client.send_message.side_effect = PeerFloodError(None)  # refused
        self.assertFalse((await self.post())[0])
        self.assertEqual(limiter.remaining(), 0)

    def test_refund_leaves_the_slots_of_others(self):
        limiter, now = h.AdLimiter(0, 2), 10_000.0
        with patch.object(h.time, "monotonic", lambda: now):
            limiter.take()
            slot = limiter.last()
            now = 10_010.0
            limiter.take()
            limiter.refund(slot)
            self.assertEqual(limiter._sent, [10_010.0])
            self.assertEqual(limiter.take(), 0)

    def test_defaults(self):
        with patch.dict(h.os.environ):
            for name in ("GLOBAL_AD_GAP_SECONDS", "GLOBAL_ADS_PER_HOUR"):
                h.os.environ.pop(name, None)
            cfg = h.Config()
        self.assertEqual((cfg.global_ad_gap, cfg.global_ads_per_hour), (60, 20))


class BioTests(PacingCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        await self.st.set("ad_bio", 1)
        text = await self.ad()
        await self.store.set_text_bio(text["id"], "FreeVpnChannel")
        self.text = await self.store.text_by_id(text["id"])
        self.steps, self.bio_error = [], None
        self.client.side_effect = self.request
        self.client.send_message.side_effect = lambda *a, **k: self.steps.append("ad") or NS(id=900)

    def request(self, request):
        if isinstance(request, functions.account.UpdateProfileRequest):
            self.steps.append("bio")
            if self.bio_error:
                raise self.bio_error
        return NS(full_user=NS(about=""))

    async def test_bio_changes_before_the_ad(self):
        self.assertEqual(await self.post(self.text), (True, ""))
        self.assertEqual(self.steps, ["bio", "ad"])

    async def test_bio_failure_does_not_stop_the_ad(self):
        for error in (ValueError("no"), FloodWaitError(None, capture=600)):
            with self.subTest(type(error).__name__):
                self.steps.clear()
                self.bio_error = error
                await self.store.ex("DELETE FROM post_log")
                self.assertEqual(await self.post(self.text), (True, ""))
                self.assertEqual(self.steps, ["bio", "ad"])

    async def test_limited_account_does_not_send(self):
        self.bio_error = PeerFloodError(None)
        self.assertFalse((await self.post(self.text))[0])
        self.assertEqual(self.steps, ["bio"])


class PeerFloodSpeedTests(PacingCase):
    async def test_peer_flood_slows_even_a_high_volume_account(self):
        account = await self.store.account(self.account_id)
        for count, pct, health in ((1, 50, "پرخطر"), (2, 25, "بحرانی")):
            with self.subTest(count=count):
                speed = h.compute_speed(account, 500, {"peerflood": count}, self.st)
                self.assertEqual((speed.pct, speed.health_name), (pct, health))

    async def test_speed_recovers_when_peer_flood_ages_out(self):
        await self.store.add_event(self.account_id, "peerflood")
        self.assertEqual((await self.mgr.refresh_speed(self.account_id)).pct, 50)
        await self.store.ex("UPDATE account_events SET at=? WHERE account_id=?",
                            (self.ago(hours=25), self.account_id))
        self.assertEqual(await self.store.account_health_inputs(self.account_id), (0, {}))
        await run_loop(self.mgr.speed_loop(), 2)
        self.assertEqual((self.poster.speed.pct, self.poster.speed.health_name), (100, "عالی"))

    async def test_peer_flood_preserves_manual_speed_and_disabled_auto_brake(self):
        events = {"peerflood": 2}
        account = dict(await self.store.account(self.account_id))
        manual = dict(account, speed_mode="manual", speed_pct=80)
        speed = h.compute_speed(manual, 500, events, self.st)
        self.assertEqual((speed.mode, speed.pct), ("manual", 80))

        await self.st.set("auto_brake", 0)
        speed = h.compute_speed(account, 500, events, self.st)
        self.assertEqual((speed.health_factor, speed.factor), (1.0, 1.0))


class SpamBotTests(PacingCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.client.is_connected = Mock(return_value=True)
        self.client.get_me.return_value = NS(id=42)
        self.client.add_event_handler = Mock()
        with patch.object(self.mgr, "_run_account", AsyncMock()):
            self.assertTrue(await self.mgr._start_account(await self.store.account(self.account_id), self.poster, True))
            await self.mgr._tasks[self.account_id]
        self.poster.typing_sleep = AsyncMock()
        self.client.reset_mock()
        self.chat = AsyncMock()
        self.asked = []

        @asynccontextmanager
        async def conversation(who, **_):
            self.asked.append(who)
            yield self.chat
        self.client.conversation = conversation
        self.answer(FREE)

    def answer(self, text):
        self.chat.get_response.return_value = NS(raw_text=text)

    async def check(self):
        return await self.mgr.check_spambot(self.account_id)

    async def hold_until(self):
        return (await self.store.account(self.account_id))["send_blocked_until"]

    async def events(self):
        return [row["kind"] for row in await self.store.q("SELECT kind FROM account_events")]

    async def assert_no_hold(self):
        self.assertEqual(self.poster.limited_until, 0)
        self.assertEqual(await self.hold_until(), 0)

    async def assert_hold(self, deadline, *, notice="ارسال ۶ ساعت متوقف شد"):
        self.assertAlmostEqual(await self.hold_until(), deadline, delta=1)
        self.assertAlmostEqual(self.poster.limited_until - time.monotonic(), deadline - time.time(), delta=1)
        self.assertEqual(await self.events(), ["peerflood"])
        notices = [call.args[0] for call in self.poster.notify.await_args_list]
        self.assertEqual(sum(notice in message for message in notices), 1)

    def test_answers(self):
        for text, expected in ((FREE, ("free", None)), (LIMITED, ("limited", LIMIT_END)),
                               ("Your account is limited.", ("limited", None)),
                               ("پاسخی دیگر", ("unknown", None)), ("", ("unknown", None))):
            with self.subTest(text):
                self.assertEqual(h.read_spambot(text), expected)

    async def test_free_account(self):
        self.assertEqual(await self.check(), "free")
        self.assertEqual(self.asked, ["SpamBot"])
        self.chat.send_message.assert_awaited_once_with("/start")
        self.assertEqual(self.poster.advertise_guard(), "")
        self.poster.notify.assert_not_awaited()
        self.assertIn("بدون محدودیت", (await self.panel.v_account(self.account_id)).text)

    async def test_limited_account_stops_and_is_reported_once(self):
        self.answer(LIMITED)
        self.assertTrue(await self.poster._account_send_error(PeerFloodError(None)))
        self.assertEqual(self.asked, ["SpamBot"])
        self.assertEqual(await self.check(), "limited")
        self.assertEqual(self.poster.advertise_guard(), h.ACCOUNT_LIMITED)
        self.assertEqual(await self.hold_until(), LIMIT_END)
        await self.assert_hold(LIMIT_END, notice="تا پایان محدودیت")
        self.assertEqual((self.poster.speed.pct, self.poster.speed.health_name), (50, "پرخطر"))
        self.poster.notify.assert_awaited_once()
        self.assertIn("محدود", (await self.panel.v_account(self.account_id)).text)

    async def test_private_peer_flood_on_a_free_account_slows_but_leaves_sending_enabled(self):
        async def answer():
            await self.assert_no_hold()
            self.assertEqual(await self.events(), [])
            self.poster.notify.assert_not_awaited()
            return NS(raw_text=FREE)

        self.chat.get_response.side_effect = answer
        request = functions.messages.SendMessageRequest(types.InputPeerUser(BUYER, 1), "سلام")
        self.client.send_message.side_effect = PeerFloodError(request)
        with patch.object(h.log, "disabled", False), self.assertLogs("herald", level="WARNING") as logs:
            reason = await self.mgr.send_reply(self.lead, "سلام", "p")
        self.assertIn("is free after PeerFloodError", "\n".join(logs.output))
        self.assertEqual(reason, h.REPLY_ERRORS["PeerFloodError"])
        self.assertFalse(h.is_account_reply_failure(reason))
        self.assertEqual(self.asked, ["SpamBot"])
        self.client.send_message.assert_awaited_once()
        await self.assert_no_hold()
        self.assertEqual(await self.events(), ["peerflood"])
        self.assertEqual((self.poster.speed.pct, self.poster.speed.health_name), (50, "پرخطر"))
        self.poster.notify.assert_awaited_once()
        self.assertIn("سرعتش خودکار به ۵۰٪ کم شد", self.poster.notify.await_args.args[0])
        self.assertEqual(self.poster.advertise_guard(), "")

        self.client.send_message.side_effect = None
        for mode in ("p", "g"):
            self.assertIsNone(await self.mgr.send_reply(self.lead, "سلام", mode))
        self.assertEqual(await self.post(), (True, ""))

    async def test_peer_flood_and_frozen_method_on_a_free_account_do_not_require_a_hold(self):
        errors = (PeerFloodError(None), RPCError(None, "FROZEN_METHOD_INVALID", 403))
        for count, error in enumerate(errors, start=1):
            with self.subTest(error=error):
                self.assertFalse(await self.poster._account_send_error(error))
                self.assertEqual(self.asked, ["SpamBot"] * count)
                await self.assert_no_hold()
                self.assertEqual(await self.events(), ["peerflood"] * count)

    async def test_private_contact_refusals_do_not_brake_or_hold_the_account(self):
        errors = (UserPrivacyRestrictedError(None), YouBlockedUserError(None), UserIsBlockedError(None),
                  InputUserDeactivatedError(None), UserDeactivatedError(None), LookupError())
        for error in errors:
            with self.subTest(error=type(error).__name__):
                self.client.send_message.side_effect = error
                reason = await self.mgr.send_reply(self.lead, "سلام", "p", allow_fallback=False)
                self.assertEqual(reason, h.REPLY_ERRORS[type(error).__name__])
                await self.assert_no_hold()
                self.assertEqual(await self.events(), [])
                self.assertEqual(self.poster.speed.pct, 100)
        self.assertEqual(self.asked, [])
        self.poster.notify.assert_not_awaited()

    async def test_limited_answer_without_date_holds_for_six_hours(self):
        self.answer("Your account is limited.")
        now = time.time()
        self.assertTrue(await self.poster._account_send_error(PeerFloodError(None)))
        await self.assert_hold(now + h.Poster.LIMIT_PAUSE, notice="تا پایان محدودیت")
        self.poster.notify.assert_awaited_once()

    async def test_unavailable_limit_checks_fall_back_to_six_hours(self):
        for callback in (None, AsyncMock(return_value="unknown"), AsyncMock(return_value="error"),
                         AsyncMock(side_effect=TimeoutError)):
            with self.subTest(callback=callback):
                self.poster.on_limit_check = callback
                self.poster.limited_until = 0
                await self.store.ex("UPDATE accounts SET send_blocked_until=0")
                await self.store.ex("DELETE FROM account_events")
                self.poster.notify.reset_mock()
                now = time.time()
                self.assertTrue(await self.poster._account_send_error(PeerFloodError(None)))
                if callback is not None:
                    callback.assert_awaited_once()
                await self.assert_hold(now + h.Poster.LIMIT_PAUSE)

    async def test_spambot_peer_flood_does_not_recurse(self):
        self.chat.send_message.side_effect = PeerFloodError(None)
        now = time.time()
        self.assertTrue(await self.poster._account_send_error(PeerFloodError(None)))
        self.assertEqual(self.asked, ["SpamBot"])
        self.assertEqual((await self.mgr.spambot_info(self.account_id))["state"], "error")
        await self.assert_hold(now + h.Poster.LIMIT_PAUSE)

    async def test_concurrent_checks_do_not_open_overlapping_conversations(self):
        pending, release, checking = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def answer():
            pending.set()
            await release.wait()
            return NS(raw_text=FREE)

        async def check_after_peer_flood():
            checking.set()
            return await self.poster._account_send_error(PeerFloodError(None))

        self.chat.get_response.side_effect = answer
        scheduled = asyncio.create_task(self.check())
        await pending.wait()
        triggered = asyncio.create_task(check_after_peer_flood())
        await checking.wait()
        asked_while_pending = list(self.asked)
        release.set()
        self.assertEqual(await asyncio.gather(scheduled, triggered), ["free", False])
        self.assertEqual(asked_while_pending, ["SpamBot"])
        await self.assert_no_hold()
        self.assertEqual(await self.events(), ["peerflood"])
        self.poster.notify.assert_awaited_once()

    async def test_flood_wait_holds_for_its_wait_without_checking_spambot(self):
        now, monotonic = time.time(), time.monotonic()
        self.assertTrue(await self.poster._account_send_error(FloodWaitError(None, capture=30)))
        self.assertEqual(self.asked, [])
        self.assertAlmostEqual(self.poster.limited_until, monotonic + 35, delta=1)
        self.assertAlmostEqual(await self.hold_until(), now + 35, delta=1)
        self.assertEqual(await self.events(), ["flood"])

    async def test_sends_joins_and_profile_changes_wait_for_the_reported_deadline(self):
        self.answer(LIMITED)
        link = "https://t.me/somegroup"
        await self.store.queue_join(link)
        await self.store.add_channel_sources([link], kind="cooperation")
        source, = await self.store.channel_sources(kind="cooperation")
        await self.store.ex("UPDATE accounts SET added_at=NULL")

        with patch.object(h, "time", wraps=time) as clock, patch.object(h, "photo_pool", return_value=[Path("photo.jpg")]):
            clock.time.return_value = LIMIT_END - 10
            clock.monotonic.return_value = time.monotonic()
            self.assertEqual(await self.check(), "limited")
            self.assertEqual(await self.hold_until(), LIMIT_END)
            self.assertEqual(self.poster.limited_until, clock.monotonic.return_value + 10)
            self.assertEqual(self.poster.advertise_guard(), h.ACCOUNT_LIMITED)
            self.assertEqual(await self.post(), (False, h.ACCOUNT_LIMITED))
            for mode in ("p", "g"):
                self.assertEqual(await self.mgr.send_reply(self.lead, "سلام", mode), h.ACCOUNT_LIMITED)
            await self.poster._schedule_free_reply(GROUP, 7, "بیا پیوی", "دوست")
            self.assertFalse(self.poster._checks)
            await self.poster._free_reply(GROUP, 7, "بیا پیوی", 0)
            self.assertIsNone(await self.mgr.pick_join_account(link))
            await self.poster._do_join(await self.store.next_join())
            await self.poster._join_channel_source(source)
            self.assertEqual(await self.mgr.change_name(self.account_id, "علی", ""), (False, h.ACCOUNT_LIMITED))
            self.assertEqual(await self.mgr.change_photo(self.account_id), (False, h.ACCOUNT_LIMITED))
            self.assertEqual(self.client.mock_calls, [])

            clock.time.return_value = LIMIT_END + 1
            clock.monotonic.return_value += 11
            self.assertEqual(self.poster.advertise_guard(), "")
            self.assertEqual(await self.post(), (True, ""))
            self.assertIsNone(await self.mgr.send_reply(self.lead, "سلام", "g"))
            await self.poster._free_reply(GROUP, 8, "بیا پیوی", 0)
            self.assertEqual(self.client.send_message.await_count, 3)
            self.assertIs(await self.mgr.pick_join_account(link), self.poster)
            self.assertEqual(await self.mgr.change_name(self.account_id, "علی", ""), (True, ""))
            self.assertEqual(await self.mgr.change_photo(self.account_id), (True, ""))

    async def test_unknown_answer_and_failure_stop_nothing(self):
        self.answer("???")
        self.assertEqual(await self.check(), "unknown")
        self.chat.get_response.side_effect = TimeoutError()
        self.assertEqual(await self.check(), "error")
        self.assertEqual(self.poster.advertise_guard(), "")

    async def test_every_six_hours(self):
        await self.mgr.spambot_round()
        await self.mgr.spambot_round()
        self.assertEqual(len(self.asked), 1)
        await self.store.set(f"spambot:{self.account_id}", json.dumps(
            {"at": time.time() - h.SPAMBOT_EVERY, "state": "free", "until": None}))
        for level in ("soft", "hard"):
            with patch.object(self.mgr.memory, "level", level):
                await self.mgr.spambot_round()
        with patch.object(self.poster, "enabled", False):
            await self.mgr.spambot_round()
        with patch.object(self.poster, "limited_until", time.monotonic() + 60):
            await self.mgr.spambot_round()
        self.assertEqual(len(self.asked), 1)
        await self.mgr.spambot_round()
        self.assertEqual(len(self.asked), 2)

    async def test_loop_survives_an_error(self):
        with patch.object(self.mgr, "spambot_round", AsyncMock(side_effect=ValueError)) as round_:
            await run_loop(self.mgr.spambot_loop(), 3)
        self.assertGreaterEqual(round_.await_count, 2)
