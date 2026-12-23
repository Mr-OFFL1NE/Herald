import asyncio
import sqlite3
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from telethon import utils
from telethon.errors import CodeInvalidError, FloodWaitError, InviteRequestSentError, PeerFloodError, SessionPasswordNeededError, SlowModeWaitError
from telethon.tl import functions
from telethon.tl import types

import herald


class RestrictionTests(unittest.IsolatedAsyncioTestCase):
    channel_id = 1234
    chat_id = utils.get_peer_id(types.PeerChannel(channel_id))
    user_id = 11

    async def asyncSetUp(self):
        self.store = herald.Store(":memory:")
        self.addCleanup(self.store.close)
        self.cfg = herald.Config()
        self.settings = herald.Settings(self.store, self.cfg)
        await self.settings.load()
        self.account_id = await self.store.add_account("unused-session", warm_start=None)
        await self.store.upsert_group(self.chat_id, "Ads", None, 200, self.account_id, member_since=datetime.now(timezone.utc) - timedelta(days=2))
        self.client = MagicMock()
        self.client.send_message = AsyncMock(return_value=SimpleNamespace(id=None))
        self.poster = herald.Poster(self.client, self.store, self.cfg, self.settings, self.account_id)
        self.poster.me_id = self.user_id
        self.poster.notify = AsyncMock(return_value=True)
        self.poster.online = True
        self.poster.paused = False
        await self.poster.refresh()
        self.manager = herald.Accounts(self.store, self.cfg, self.settings)
        self.manager.posters[self.account_id] = self.poster
        self.poster.on_event = self.manager.refresh_speed
        self.stale_group = await self.store.group(self.chat_id)
        await self.store.add_text("An ad")
        self.text, = await self.store.texts()

    def participant_update(self, affected_user, *, left=False, rights=None):
        now = datetime.now(timezone.utc)
        participant = types.ChannelParticipantBanned(
            peer=types.PeerUser(affected_user), kicked_by=99, date=now,
            banned_rights=rights or types.ChatBannedRights(until_date=None, view_messages=True),
            left=left,
        )
        return types.UpdateChannelParticipant(
            self.channel_id, now, actor_id=99, user_id=affected_user, qts=1, new_participant=participant,
        )

    async def test_own_kick_blocks_stale_selection_and_extends_current_gap_once(self):
        self.poster._next_post_at = time.monotonic() + 60
        previous_next_post = self.poster._next_post_at
        await self.poster.on_raw(self.participant_update(22, left=True))
        self.assertEqual(self.poster.speed.factor, 1.0)

        update = self.participant_update(self.user_id, left=True)
        await self.poster.on_raw(update)
        await self.poster.on_raw(update)
        self.assertEqual(self.poster.speed.factor, 0.75)
        self.assertGreater(self.poster._next_post_at, previous_next_post + 15)
        self.assertEqual((await self.store.account_health_inputs(self.account_id))[1], {"kick": 1})
        self.assertFalse((await self.poster.post_once(self.stale_group, self.text))[0])
        self.client.send_message.assert_not_called()

    async def test_channel_permission_snapshot_quarantines_without_network(self):
        now = datetime.now(timezone.utc)
        rights = types.ChatBannedRights(until_date=now + timedelta(hours=2), send_plain=True)
        channel = types.Channel(
            self.channel_id, "Ads", types.ChatPhotoEmpty(), now, megagroup=True, banned_rights=rights,
        )
        update = types.UpdateChannel(self.channel_id)
        update._entities = {self.chat_id: channel}
        await self.poster.on_raw(update)
        # A message already in flight can succeed without clearing the new mute.
        await self.store.log_post(self.chat_id, self.text["id"], True)
        await self.poster._free_reply(self.chat_id, 1, "Scheduled reply", 0)
        self.assertTrue(await self.poster.group_send_guard(self.chat_id))
        self.assertEqual((await self.store.account_health_inputs(self.account_id))[1], {"mute": 1})
        self.client.get_entity.assert_not_called()
        self.client.send_message.assert_not_called()

    async def test_closed_topic_waits_a_day_instead_of_retrying_every_hour(self):
        self.client.send_message.side_effect = herald.RPCError(None, "TOPIC_CLOSED", 400)
        self.assertFalse((await self.poster.post_once(self.stale_group, self.text))[0])
        group = await self.store.group(self.stale_group["chat_id"])
        wait = datetime.fromisoformat(group["muted_until"]) - datetime.now(timezone.utc)
        self.assertGreater(wait, timedelta(hours=23))
        self.assertEqual(self.poster.account_send_guard(), "")

    async def test_slow_mode_only_defers_the_affected_group(self):
        self.client.send_message.side_effect = SlowModeWaitError(request=None, capture=60)
        self.assertFalse((await self.poster.post_once(self.stale_group, self.text))[0])
        self.assertTrue(await self.poster.group_send_guard(self.chat_id))
        self.assertFalse(self.poster.account_send_guard())
        self.assertEqual((await self.store.account_health_inputs(self.account_id))[1], {})

    async def test_crashed_posting_worker_disconnects_and_reconnects(self):
        self.client.run_until_disconnected = AsyncMock(side_effect=asyncio.Event().wait)
        self.client.is_connected.return_value = True
        self.client.disconnect = AsyncMock(side_effect=lambda: setattr(self.client.is_connected, "return_value", False))
        await self.settings.set("quiet_start", 0)
        await self.settings.set("quiet_end", 0)
        self.poster.ad_gap_remaining = AsyncMock(side_effect=TypeError("unexpected scheduling error"))
        self.manager.RECONNECT_DELAYS = (0,)

        async def restart(row, *, quiet):
            self.assertTrue(quiet)
            self.assertEqual(row["status"], "error")
            self.assertIn("TypeError", row["status_note"])
            self.assertFalse(self.poster.online)
            self.assertNotIn(self.account_id, self.manager.posters)
            self.client.disconnect.assert_awaited_once()
            return True

        self.manager.start = AsyncMock(side_effect=restart)
        with self.assertLogs("herald", level="ERROR") as logs:
            await asyncio.wait_for(self.manager._supervise(self.poster), 1)
        self.assertIn("posting worker crashed", logs.output[0])
        self.manager.start.assert_awaited_once()
        stats = await self.store.stats()
        self.assertEqual(stats[f"account_worker_error:{self.account_id}:posting"], 1)

    async def test_stopping_account_cancels_pending_reconnect(self):
        disconnected = asyncio.Event()

        async def notify(_text):
            disconnected.set()
            return True

        self.client.run_until_disconnected = AsyncMock(return_value=None)
        self.client.is_connected.return_value = False
        self.manager.notify = notify
        self.manager.start = AsyncMock(return_value=True)
        task = asyncio.create_task(self.manager._supervise(self.poster))
        self.manager._tasks[self.account_id] = task
        await asyncio.wait_for(disconnected.wait(), 1)
        await self.manager.stop(self.account_id)
        self.assertTrue(task.cancelled())
        self.manager.start.assert_not_awaited()

    async def test_flood_wait_prevents_manual_and_scheduled_sends(self):
        self.client.send_message.side_effect = FloodWaitError(request=None, capture=9)
        self.assertFalse((await self.poster.post_once(self.stale_group, self.text))[0])
        self.assertFalse((await self.poster.post_once(self.stale_group, self.text))[0])
        await self.poster._free_reply(self.chat_id, 1, "Scheduled reply", 0)
        self.assertEqual(self.client.send_message.await_count, 1)
        self.assertEqual((await self.store.account_health_inputs(self.account_id))[1], {"flood": 1})
        self.assertGreater((await self.store.account(self.account_id))["send_blocked_until"], time.time() + 9)

    async def test_peer_flood_hold_survives_starting_the_account_again(self):
        self.client.send_message.side_effect = PeerFloodError(request=None)
        self.assertFalse((await self.poster.post_once(self.stale_group, self.text))[0])
        row = await self.store.account(self.account_id)
        self.assertGreater(row["send_blocked_until"], time.time() + 5 * 3600)
        self.manager.posters.clear()
        self.client.is_user_authorized = AsyncMock(return_value=True)
        self.client.get_me = AsyncMock(return_value=SimpleNamespace(id=self.user_id))
        channel = types.Channel(
            self.channel_id, "Ads", types.ChatPhotoEmpty(), datetime.now(timezone.utc), megagroup=True,
        )
        self.client.iter_dialogs.return_value.__aiter__.return_value = [SimpleNamespace(entity=channel)]
        self.client.run_until_disconnected = AsyncMock(side_effect=asyncio.Event().wait)
        self.client.is_connected.return_value = True
        self.client.disconnect = AsyncMock(side_effect=lambda: setattr(self.client.is_connected, "return_value", False))
        self.assertTrue(await self.manager.start(row, client=self.client))
        restarted = self.manager.poster(self.account_id)
        self.assertTrue(restarted.account_send_guard())
        self.assertFalse((await restarted.post_once(self.stale_group, self.text))[0])
        self.assertEqual(self.client.send_message.await_count, 1)
        await self.manager.stop(self.account_id)

    async def test_global_switch_overrides_group_links_and_skips_unsafe_alternatives(self):
        await self.settings.set("ad_gap_floor", 0)
        await self.store.set_link_mode(self.chat_id, "on")
        text_id = self.text["id"]
        await self.store.set_text(text_id, link="VPN https://t.me/YourChannel", nolink="Free VPN")
        await self.settings.set("ad_links", 0)
        text = await self.store.text_by_id(text_id)
        self.assertTrue((await self.poster.post_once(self.stale_group, text, with_link=True))[0])
        self.client.send_message.assert_awaited_once_with(
            self.chat_id, "Free VPN", link_preview=False, parse_mode=None,
        )

        await self.store.set_text(text_id, nolink="Visit example.de")
        text = await self.store.text_by_id(text_id)
        self.assertIsNone(herald.nolink_body(text))
        self.assertFalse((await self.poster.post_once(self.stale_group, text, with_link=True))[0])
        self.assertEqual(self.client.send_message.await_count, 1)

        await self.settings.set("ad_links", 1)
        self.assertTrue((await self.poster.post_once(self.stale_group, text, with_link=True))[0])
        self.client.send_message.assert_awaited_with(
            self.chat_id, "VPN https://t.me/YourChannel", link_preview=False,
        )

    async def test_bio_follows_each_successfully_sent_text_and_can_be_disabled(self):
        await self.settings.set("ad_gap_floor", 0)
        await self.settings.set("ad_bio", 1)
        await self.settings.set("ad_links", 0)
        second_id = await self.store.add_text("Second ad")
        await self.store.set_text_bio(self.text["id"], "FreeVpnChannel")
        await self.store.set_text_bio(second_id, "OtherChannel")
        self.poster.client = AsyncMock()
        self.poster.client.send_message.return_value = SimpleNamespace(id=None)

        for text_id, channel in ((self.text["id"], "FreeVpnChannel"), (second_id, "OtherChannel")):
            text = await self.store.text_by_id(text_id)
            self.assertTrue((await self.poster.post_once(self.stale_group, text))[0])
            request, = self.poster.client.await_args.args
            self.assertIsInstance(request, herald.functions.account.UpdateProfileRequest)
            self.assertEqual(request.about, "@" + channel)

        await self.settings.set("ad_bio", 0)
        self.assertTrue((await self.poster.post_once(self.stale_group, text))[0])
        requests = [item.args[0] for item in self.poster.client.await_args_list]
        self.assertEqual(sum(isinstance(item, herald.functions.account.UpdateProfileRequest)
                             for item in requests), 2)
        self.assertEqual(sum(isinstance(item, herald.functions.users.GetFullUserRequest)
                             for item in requests), 1)

    async def test_profile_update_failure_does_not_turn_a_successful_ad_into_a_failure(self):
        await self.settings.set("ad_bio", 1)
        await self.store.set_text_bio(self.text["id"], "FreeVpnChannel")
        self.poster.client = AsyncMock(side_effect=ValueError("profile rejected"))
        self.poster.client.send_message.return_value = SimpleNamespace(id=None)
        text = await self.store.text_by_id(self.text["id"])
        with self.assertLogs("herald", "WARNING"):
            self.assertTrue((await self.poster.post_once(self.stale_group, text))[0])
        self.assertEqual(await self.store.posts_today(self.chat_id), 1)
        self.poster.notify.assert_awaited_once()

    async def test_ad_gap_applies_across_groups_and_to_concurrent_calls(self):
        other_group_id = self.chat_id - 1
        await self.store.upsert_group(other_group_id, "Other ads", None, 200, self.account_id, member_since=datetime.now(timezone.utc) - timedelta(days=2))
        other_group = await self.store.group(other_group_id)
        outcomes = await asyncio.gather(
            self.poster.post_once(self.stale_group, self.text),
            self.poster.post_once(other_group, self.text),
        )
        self.assertEqual(sum(ok for ok, _ in outcomes), 1)
        self.assertEqual(self.client.send_message.await_count, 1)
        restarted = herald.Poster(self.client, self.store, self.cfg, self.settings, self.account_id)
        self.assertGreater(await restarted.ad_gap_remaining(), 0)
        await self.settings.set("ad_gap_floor", 0)
        self.assertTrue((await restarted.post_once(other_group, self.text))[0])

    async def test_daily_limit_still_applies_when_minimum_gap_is_disabled(self):
        await self.settings.set("ad_gap_floor", 0)
        await self.store.set_group_limit(self.chat_id, 3)
        for _ in range(3):
            self.assertTrue((await self.poster.post_once(self.stale_group, self.text))[0])
        self.assertFalse((await self.poster.post_once(self.stale_group, self.text))[0])
        self.assertEqual(self.client.send_message.await_count, 3)


class BackupTests(unittest.IsolatedAsyncioTestCase):
    async def test_backup_copies_committed_wal_data_and_is_standalone(self):
        with tempfile.TemporaryDirectory() as folder:
            active = Path(folder) / "live.db"
            backup = Path(folder) / "backup.db"
            store = herald.Store(str(active))
            try:
                await store.set("backup-test", "from the live database")
                self.assertTrue(active.with_suffix(".db-wal").exists())
                store.snapshot(str(backup))
                connection = sqlite3.connect(backup)
                try:
                    self.assertEqual(connection.execute("PRAGMA journal_mode").fetchone(), ("delete",))
                    self.assertEqual(connection.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
                    self.assertEqual(connection.execute(
                        "SELECT value FROM settings WHERE key='backup-test'"
                    ).fetchone(), ("from the live database",))
                finally:
                    connection.close()
            finally:
                store.close()


class ChannelSourceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = herald.Store(":memory:")
        self.addCleanup(self.store.close)
        cfg = herald.Config()
        settings = herald.Settings(self.store, cfg)
        await settings.load()
        self.account_id = await self.store.add_account("unused-session")
        self.client = AsyncMock()
        self.poster = herald.Poster(self.client, self.store, cfg, settings, self.account_id)
        self.poster.online = True
        self.manager = herald.Accounts(self.store, cfg, settings)
        self.manager.posters[self.account_id] = self.poster
        self.channel = types.Channel(
            987654321, "Source", types.ChatPhotoEmpty(), datetime.now(timezone.utc), broadcast=True, left=True,
        )
        self.channel_id = utils.get_peer_id(self.channel)

    async def add_source(self, link="https://t.me/source"):
        await self.store.add_channel_sources([link])
        return (await self.store.channel_sources())[-1]

    def test_extracts_plain_hidden_caption_buttons_and_message_permalink(self):
        post = SimpleNamespace(
            message="telegram.dog/joinchat/Secret-A، @MyGroup https://t.me/c/987654321/7",
            entities=[types.MessageEntityTextUrl(0, 3, "tg://join?invite=Upper_Case")],
            reply_markup=types.ReplyInlineMarkup([
                types.KeyboardButtonRow([
                    types.KeyboardButtonUrl("Join", "https://t.me/s/AnotherGroup/51"),
                    types.KeyboardButtonCallback("Press", b"https://t.me/must_not_execute"),
                ]),
            ]),
        )
        self.assertEqual(herald.source_post_links(post), {
            "https://t.me/+Secret-A", "https://t.me/mygroup", "https://t.me/c/987654321",
            "https://t.me/+Upper_Case", "https://t.me/anothergroup",
        })
        self.assertEqual(
            herald.telegram_channel_links(
                "CoolGroup.t.me tg://resolve?domain=OtherGroup&post=9 "
                "https://evil.example/t.me/nope https://t.me/socks?server=bad "
                "https://t.me/SomeBot?start=foo https://t.me/addlist/abc"
            ),
            {"https://t.me/coolgroup", "https://t.me/othergroup"},
        )
        self.assertEqual(
            herald.telegram_channel_target(str(self.channel_id), bare_id=True),
            "https://t.me/c/987654321",
        )

    async def test_source_only_joins_channels_and_counts_the_join_after_removal(self):
        source = await self.add_source()
        self.client.get_entity.return_value = self.channel
        await self.poster._join_channel_source(source)
        self.assertIsInstance(self.client.await_args.args[0], functions.channels.JoinChannelRequest)
        active, = await self.store.channel_sources()
        self.assertEqual((active["status"], active["chat_id"]), ("active", self.channel_id))
        self.assertEqual(await self.store.joins_today(self.account_id), 1)
        self.assertEqual((await self.store.account_overview())[self.account_id]["joins"], 1)
        await self.store.remove_channel_source(source["id"])
        self.assertEqual(await self.store.joins_today(self.account_id), 1)
        source = await self.add_source()
        self.channel.broadcast, self.channel.megagroup = False, True
        self.client.reset_mock()
        await self.poster._join_channel_source(source)
        self.client.assert_not_awaited()
        failed, = await self.store.channel_sources()
        self.assertEqual(failed["status"], "failed")

    async def test_private_source_waits_for_approval_without_resubmitting(self):
        source = await self.add_source("https://t.me/+PrivateSource")
        invite = types.ChatInvite("Source", types.PhotoEmpty(1), 1, color=0, channel=True, broadcast=True)
        self.client.side_effect = [invite, InviteRequestSentError(None), invite, types.ChatInviteAlready(self.channel)]
        await self.poster._join_channel_source(source)
        waiting, = await self.store.channel_sources()
        self.assertEqual(waiting["status"], "requested")
        await self.poster._join_channel_source(waiting)
        await self.poster._join_channel_source(waiting)
        active, = await self.store.channel_sources()
        self.assertEqual(active["status"], "active")
        requests = [call.args[0] for call in self.client.await_args_list]
        self.assertEqual(sum(isinstance(r, functions.messages.ImportChatInviteRequest) for r in requests), 1)

    async def test_scan_deduplicates_and_resumes_after_the_saved_post(self):
        source = await self.add_source()
        await self.store.activate_channel_source(source, self.channel_id, "Source", self.account_id)
        active, = await self.store.channel_sources()

        async def messages(*ids):
            for mid in ids:
                body = "t.me/joinchat/SameHash https://t.me/+SameHash" if mid < 20 else "tg://resolve?domain=Another"
                yield SimpleNamespace(id=mid, message=body)

        self.client.iter_messages = MagicMock(side_effect=[messages(10, 8), messages(20)])
        await self.manager.scan_channel_sources()
        self.client.iter_messages.assert_called_once_with(self.channel_id, limit=100)
        job = await self.store.next_join()
        self.assertEqual((job["link"], job["groups_only"]), ("https://t.me/+SameHash", 1))
        await self.store.finish_join(job["id"], "requested", account_id=self.account_id)
        await self.manager.scan_channel_sources()
        self.client.iter_messages.assert_called_with(self.channel_id, limit=100, min_id=10, reverse=True)
        self.assertEqual((await self.store.next_join())["link"], "https://t.me/another")
        self.assertEqual(await self.store.queue_summary(), {"pending": 1, "requested": 1})
        await self.store.remove_channel_source(source["id"])
        self.assertEqual(await self.store.enqueue_channel_posts(active, {"https://t.me/removed"}, 30), 0)
        await self.manager.scan_channel_sources()
        self.assertEqual(self.client.iter_messages.call_count, 2)

    async def test_live_edit_adds_a_link_without_advancing_the_history_cursor(self):
        source = await self.add_source()
        await self.store.activate_channel_source(source, self.channel_id, "Source", self.account_id)
        post = types.Message(
            99, types.PeerChannel(self.channel.id), message="https://t.me/NewGroup", post=True,
        )
        await self.poster.on_raw(types.UpdateEditChannelMessage(post, pts=1, pts_count=1))
        self.assertEqual((await self.store.next_join())["link"], "https://t.me/newgroup")
        active, = await self.store.channel_sources()
        self.assertEqual(active["last_post_id"], 0)

    async def test_discovered_private_channel_is_filtered_and_private_group_is_joined(self):
        source = await self.add_source()
        await self.store.activate_channel_source(source, self.channel_id, "Source", self.account_id)
        active, = await self.store.channel_sources()
        await self.store.enqueue_channel_posts(active, {"https://t.me/+Channel", "https://t.me/+Group"}, 1)
        invite = types.ChatInvite("Source", types.PhotoEmpty(1), 1, color=0, channel=True, broadcast=True)
        group = types.Channel(
            876543210, "Group", types.ChatPhotoEmpty(), datetime.now(timezone.utc), megagroup=True,
        )
        group_invite = types.ChatInvite("Group", types.PhotoEmpty(2), 1, color=0, channel=True, megagroup=True)
        self.client.side_effect = [invite, group_invite, SimpleNamespace(chats=[group])]
        self.client.get_entity.return_value = group
        await self.poster._do_join(await self.store.next_join())
        self.assertIsInstance(self.client.await_args.args[0], functions.messages.CheckChatInviteRequest)
        await self.poster._do_join(await self.store.next_join())
        self.assertIsInstance(self.client.await_args.args[0], functions.messages.ImportChatInviteRequest)
        self.assertEqual(await self.store.queue_summary(), {"ignored": 1, "joined": 1})
        self.assertTrue(await self.store.queue_join("https://t.me/+Channel"))
        self.assertEqual((await self.store.next_join())["groups_only"], 0)

    async def test_panel_adds_multiple_sources_and_removes_one(self):
        control = SimpleNamespace(store=self.store, cfg=self.manager.cfg, st=self.manager.st, mgr=self.manager, bot=None)
        panel = herald.Panel(control)
        msg = SimpleNamespace(
            text="@Channel_Name\nhttps://t.me/+PrivateSource", caption=None,
            entities=[], caption_entities=[], reply_markup=None,
        )
        view, done = await panel._take_sources(msg)
        self.assertTrue(done)
        self.assertIn("کانال‌های منبع", view.text)
        self.assertIn("افزودن کانال", view.kb.inline_keyboard[0][0].text)
        sources = await self.store.channel_sources()
        self.assertEqual(len(sources), 2)
        await panel.r_source_remove(None, [str(sources[0]["id"]), "0"])
        self.assertEqual(len(await self.store.channel_sources()), 1)


class AccountLoginTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = herald.Store(":memory:")
        self.addCleanup(self.store.close)
        cfg = herald.Config()
        cfg.admin_ids = [10]
        cfg.control_chat_id = 10
        st = herald.Settings(self.store, cfg)
        await st.load()
        self.client = AsyncMock()
        self.manager = herald.Accounts(self.store, cfg, st, client_factory=lambda path: self.client)
        self.manager._new_session = lambda: "never-created-test-session"
        self.manager._login_finish = AsyncMock(return_value=4)
        self.panel = herald.Control(AsyncMock(), self.store, cfg, self.manager).panel
        self.panel._account_added = AsyncMock(return_value=herald.View("Account added"))

    @staticmethod
    def message(text):
        return SimpleNamespace(
            text=text, contact=None, chat=SimpleNamespace(id=10, type="private"),
            from_user=SimpleNamespace(id=10), delete=AsyncMock(),
        )

    async def test_login_with_existing_email_uses_email_verification(self):
        delivery = types.auth.SentCodeTypeEmailCode("u***@example.test", 6)
        self.client.send_code_request.return_value = types.auth.SentCode(delivery, "email-hash")
        notice, stage = await self.panel._take_phone(self.message("+12025550123"))
        self.assertEqual(stage, "acc_code")
        self.assertIn("u***@example.test", notice.text)
        self.client.return_value = types.auth.Authorization(types.User(42))
        code = self.message("۱ ۲ ۳ ۴ ۵ ۶")
        _, done = await self.panel._take_code(code)
        self.assertTrue(done)
        code.delete.assert_awaited_once()
        self.client.sign_in.assert_not_awaited()
        request = self.client.await_args.args[0]
        self.assertIsInstance(request, functions.auth.SignInRequest)
        self.assertIsNone(request.phone_code)
        self.assertEqual((request.email_verification.code, request.phone_code_hash), ("123456", "email-hash"))
        self.client._on_login.assert_awaited_once()
        self.manager._login_finish.assert_awaited_once_with(10)

    async def test_email_setup_verifies_address_then_uses_fresh_login_challenge(self):
        setup = types.auth.SentCodeTypeSetUpEmailRequired()
        self.client.send_code_request.return_value = types.auth.SentCode(setup, "setup-hash")
        _, stage = await self.panel._take_phone(self.message("+12025550123"))
        self.assertEqual(stage, "acc_email")
        self.client.assert_not_awaited()
        email = self.message("user@example.test")
        self.client.return_value = types.account.SentEmailCode("u***@example.test", 6)
        _, stage = await self.panel._take_login_email(email)
        self.assertEqual(stage, "acc_email_code")
        email.delete.assert_awaited_once()
        request = self.client.await_args.args[0]
        self.assertIsInstance(request, functions.account.SendVerifyEmailCodeRequest)
        self.assertEqual((request.purpose.phone_number, request.purpose.phone_code_hash), ("12025550123", "setup-hash"))
        self.client.side_effect = [
            CodeInvalidError(None),
            types.account.EmailVerifiedLogin("user@example.test", types.auth.SentCode(
                types.auth.SentCodeTypeEmailCode("u***@example.test", 6), "fresh-hash",
            )),
            SessionPasswordNeededError(None),
        ]
        _, done = await self.panel._take_login_email_code(self.message("9 9 9 9 9 9"))
        self.assertFalse(done)
        _, stage = await self.panel._take_login_email_code(self.message("1 2 3 4 5 6"))
        self.assertEqual(stage, "acc_code")
        request = self.client.await_args.args[0]
        self.assertIsInstance(request, functions.account.VerifyEmailRequest)
        self.assertEqual(request.purpose.phone_code_hash, "setup-hash")
        _, stage = await self.panel._take_code(self.message("6 5 4 3 2 1"))
        self.assertEqual(stage, "acc_pass")
        request = self.client.await_args.args[0]
        self.assertEqual(request.phone_code_hash, "fresh-hash")
        _, done = await self.panel._take_password(self.message("test password"))
        self.assertTrue(done)
        self.client.sign_in.assert_awaited_once_with(password="test password")

    async def test_existing_app_code_still_uses_normal_sign_in(self):
        self.client.send_code_request.return_value = types.auth.SentCode(types.auth.SentCodeTypeApp(5), "app-hash")
        notice, stage = await self.panel._take_phone(self.message("+12025550123"))
        self.assertEqual(stage, "acc_code")
        self.assertIn("چت رسمی Telegram", notice.text)
        _, done = await self.panel._take_code(self.message("1 2 3 4 5"))
        self.assertTrue(done)
        self.client.sign_in.assert_awaited_once_with(phone="+12025550123", code="12345", phone_code_hash="app-hash")
        self.client.assert_not_awaited()

    def prepare_qr_login(self, phone="12025550123"):
        self.manager._login_finish = herald.Accounts._login_finish.__get__(self.manager)
        self.manager.start = AsyncMock(return_value=True)
        self.client.get_me.return_value = SimpleNamespace(id=42, phone=phone)
        qr = SimpleNamespace(
            url="tg://login?token=testing", expires=datetime.now(timezone.utc) + timedelta(seconds=30),
            wait=AsyncMock(),
        )
        self.client.qr_login.return_value = qr
        self.panel.bot.send_login_qr.return_value = 120
        return qr

    async def test_qr_waits_before_display_and_registers_only_after_scanning(self):
        qr = self.prepare_qr_login()
        scan = asyncio.Event()
        qr.wait.side_effect = scan.wait

        async def send_image(chat_id, image, caption, keyboard):
            await asyncio.sleep(0)
            qr.wait.assert_awaited_once()
            self.assertEqual((chat_id, image.getvalue()[:8]), (10, b"\x89PNG\r\n\x1a\n"))
            self.assertIn("…", caption)
            self.assertEqual(keyboard.inline_keyboard[0][0].callback_data, "h:qrcancel")
            return 120

        self.panel.bot.send_login_qr.side_effect = send_image
        _, done = await self.panel._take_phone(self.message("+12025550123"), qr=True)
        self.assertTrue(done)
        self.assertEqual(await self.store.accounts(), [])
        self.client.send_code_request.assert_not_awaited()
        scan.set()
        await asyncio.gather(*self.panel._qr_tasks)
        account, = await self.store.accounts()
        self.assertEqual((account["phone"], account["user_id"]), ("+12025550123", 42))
        self.manager.start.assert_awaited_once()
        self.panel.bot.delete_message.assert_awaited_once_with(10, 120)

    async def test_qr_scanned_with_other_number_does_not_add_account(self):
        self.prepare_qr_login(phone="12025550124")
        flow, _ = await self.manager.login_qr_start(10, "+12025550123")
        with self.assertRaises(herald.LoginError):
            await self.manager.login_qr_complete(10, flow)
        self.client.log_out.assert_awaited_once()
        self.assertFalse(await self.store.accounts())
        self.assertNotIn(10, self.manager.logins)

    async def test_qr_expiry_discards_session_and_removes_image(self):
        qr = self.prepare_qr_login()
        qr.wait.side_effect = TimeoutError
        await self.panel._send_login_qr(10, 10, "12025550123")
        await asyncio.gather(*self.panel._qr_tasks)
        self.assertNotIn(10, self.manager.logins)
        self.assertFalse(await self.store.accounts())
        self.panel.bot.delete_message.assert_awaited_once_with(10, 120)
        self.assertIn("مهلت اسکن", self.panel.bot.send_message.await_args.args[1])

    async def test_qr_two_factor_uses_private_password_prompt_then_registers(self):
        qr = self.prepare_qr_login()
        qr.wait.side_effect = SessionPasswordNeededError(None)
        self.panel.bot.send_message.return_value = SimpleNamespace(message_id=300)
        await self.panel._send_login_qr(10, 10, "12025550123")
        await asyncio.gather(*self.panel._qr_tasks)
        self.assertEqual(self.panel._waiting[(10, 10)][0], "acc_pass")
        self.assertFalse(await self.store.accounts())
        _, done = await self.panel._take_password(self.message("test password"))
        self.assertTrue(done)
        self.client.sign_in.assert_awaited_once_with(password="test password")
        self.assertEqual(len(await self.store.accounts()), 1)


if __name__ == "__main__":
    unittest.main()
