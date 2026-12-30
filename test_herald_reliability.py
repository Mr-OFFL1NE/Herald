import asyncio
import itertools
import os
import signal
import tempfile
import threading
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from telethon import errors
from telethon.extensions import BinaryReader
from telethon.tl import functions
from telethon.tl import types as tl_types

import herald


def basic_chat(chat_id, **fields):
    return tl_types.Chat(
        id=chat_id, title=f"chat {chat_id}", photo=tl_types.ChatPhotoEmpty(), participants_count=50,
        date=datetime.now(timezone.utc), version=1, **fields,
    )


def supergroup(channel_id, **fields):
    return tl_types.Channel(
        id=channel_id, title=f"group {channel_id}", photo=tl_types.ChatPhotoEmpty(),
        date=datetime.now(timezone.utc) - timedelta(days=30), megagroup=True, access_hash=1, **fields,
    )


INVITE = tl_types.ChatInvite("group", tl_types.PhotoEmpty(1), 1, color=0, channel=True, megagroup=True)


class ReliabilityTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = herald.Store(":memory:")
        self.addCleanup(self.store.close)
        self.cfg = herald.Config()
        self.settings = herald.Settings(self.store, self.cfg)
        await self.settings.load()
        self.account_id = await self.store.add_account("test-session", warm_start=None)
        self.manager = herald.Accounts(self.store, self.cfg, self.settings, client_factory=Mock())
        self.manager.paused = False
        self.client = AsyncMock()
        self.client.add_event_handler = Mock()
        self.client.is_connected = Mock(return_value=True)

    def poster(self, account_id=None):
        poster = herald.Poster(self.client, self.store, self.cfg, self.settings, account_id or self.account_id)
        poster.online = True
        return poster

    # -- dialogs of upgraded basic groups --------------------------------

    async def test_upgraded_or_left_basic_groups_are_not_ad_targets(self):
        chats = [
            basic_chat(1),
            basic_chat(2, deactivated=True, migrated_to=tl_types.InputChannel(20, 1)),
            basic_chat(3, left=True),
            supergroup(20),
        ]
        await self.store.upsert_group(-2, "old id", None, 50, self.account_id)

        async def dialogs():
            for chat in chats:
                yield SimpleNamespace(entity=chat)

        self.client.iter_dialogs = dialogs
        await self.poster().sync_dialogs()
        active = {g["chat_id"] for g in await self.store.active_groups(self.account_id)}
        self.assertEqual(active, {-1, herald.full_chat_id(chats[3])})
        self.assertEqual(self.store.vpn_ok, active)

    async def test_synced_and_registered_groups_send_messages_to_the_radar(self):
        synced, registered = supergroup(20), supergroup(21)
        synced_id = herald.full_chat_id(synced)
        await self.store.upsert_group(synced_id, synced.title, None, 50, self.account_id)
        self.assertFalse(await self.store.is_vpn_approved(synced_id))

        async def dialogs():
            yield SimpleNamespace(entity=synced)

        self.client.iter_dialogs = dialogs
        poster = self.poster()
        await poster.sync_dialogs()
        await poster._register_chat(registered, new_membership=True)

        for chat in (synced, registered):
            with self.subTest(chat=chat.title):
                chat_id = herald.full_chat_id(chat)
                self.assertTrue(await self.store.is_vpn_approved(chat_id))
                buyer = tl_types.User(id=500 + chat.id, first_name="مشتری")
                self.client.get_entity.return_value = buyer
                message = tl_types.Message(
                    id=7, peer_id=tl_types.PeerChannel(chat.id), from_id=tl_types.PeerUser(buyer.id),
                    message="قیمت کانفیگ وی‌پی‌ان چنده؟",
                )
                await poster.on_raw(tl_types.UpdateNewChannelMessage(message, pts=1, pts_count=1))
                self.assertTrue(await self.store.lead_exists(chat_id, message.id))

    async def test_flood_wait_on_a_join_request_does_not_drop_current_groups(self):
        chat = supergroup(25)
        chat_id = herald.full_chat_id(chat)
        await self.store.upsert_group(chat_id, chat.title, None, 50, self.account_id)

        async def dialogs():
            yield SimpleNamespace(entity=chat)
            yield SimpleNamespace(entity=supergroup(26))  # perhaps the approved cooperation group

        self.client.iter_dialogs = dialogs
        poster = self.poster()  # its group list has not been loaded yet
        with patch.object(poster, "_check_cooperation_requests", AsyncMock(return_value=False)):
            await poster.sync_dialogs()
        self.assertEqual({g["chat_id"] for g in await self.store.active_groups(self.account_id)}, {chat_id})
        self.assertEqual(self.store.vpn_ok, {chat_id})

    # -- joining a group we are already in -------------------------------

    async def test_resent_link_of_current_group_keeps_its_mute_and_join_date(self):
        chat = supergroup(30, username="known_group")
        chat_id = herald.full_chat_id(chat)
        await self.store.upsert_group(chat_id, chat.title, chat.username, 10, self.account_id, member_since=chat.date)
        until = datetime.now(timezone.utc) + timedelta(days=1)
        await self.store.record_confirmed_mute(chat_id, self.account_id, until, "personal")
        before = await self.store.group(chat_id)
        self.client.get_entity.return_value = chat
        await self.store.queue_join("https://t.me/known_group")

        await self.poster()._do_join(await self.store.next_join())

        after = await self.store.group(chat_id)
        self.assertEqual(after["muted_until"], before["muted_until"])
        self.assertEqual(after["confirmed_mute_until"], before["confirmed_mute_until"])
        self.assertEqual(after["joined_at"], before["joined_at"])
        self.assertEqual(await self.store.joins_today(self.account_id), 0)

    async def test_public_group_is_joined_unless_telegram_says_we_are_in(self):
        # Round-trip through Telegram's wire format: this is what get_entity returns.
        cases = {"not a member": ({"left": True}, True, True), "member": ({}, True, False),
                 "incomplete answer": ({"min": True}, True, True), "unknown group": ({}, False, True)}
        for number, (name, (fields, recorded, asks)) in enumerate(cases.items(), 40):
            with self.subTest(name):
                if recorded:
                    chat_id = herald.full_chat_id(supergroup(number))
                    await self.store.upsert_group(chat_id, name, None, 10, self.account_id)
                chat = BinaryReader(bytes(supergroup(number, username=f"group_{number}", **fields))).tgread_object()
                self.client.reset_mock()
                self.client.get_entity.return_value = chat
                await self.store.queue_join(f"https://t.me/group_{number}")
                await self.poster()._do_join(await self.store.next_join())
                requests = [call.args[0] for call in self.client.await_args_list]
                self.assertEqual(any(isinstance(r, functions.channels.JoinChannelRequest) for r in requests), asks)

    async def test_flood_wait_after_already_member_answer_is_respected(self):
        checks = itertools.count()

        async def answer(request):
            if isinstance(request, functions.messages.ImportChatInviteRequest):
                raise errors.UserAlreadyParticipantError(request)
            if next(checks) == 0:
                return INVITE
            raise errors.FloodWaitError(request, capture=120)

        self.client.side_effect = answer
        await self.store.queue_join("https://t.me/+secretInvite")
        poster = self.poster()
        await poster._do_join(await self.store.next_join())
        self.assertGreater(poster.join_blocked_until, time.monotonic() + 100)
        self.assertIsNotNone(await self.store.next_join())  # still queued

    async def test_failed_lookup_after_already_member_answer_does_not_stay_queued(self):
        checks = itertools.count()

        async def answer(request):
            if isinstance(request, functions.messages.ImportChatInviteRequest):
                raise errors.UserAlreadyParticipantError(request)
            if next(checks) == 0:
                return INVITE
            raise errors.InviteHashExpiredError(request)

        self.client.side_effect = answer
        await self.store.queue_join("https://t.me/+secretInvite")
        await self.poster()._do_join(await self.store.next_join())
        self.assertIsNone(await self.store.next_join())

    # -- one unavailable account must not block the shared queue ----------

    async def test_source_of_offline_account_does_not_block_other_joins(self):
        other = await self.store.add_account("other-session", warm_start=None)
        await self.store.upsert_group(-10055, "coop", "coop_group", 10, other)
        await self.store.add_channel_sources(["https://t.me/coop_group"], kind="cooperation")
        await self.store.queue_join("https://t.me/wanted_group")
        poster = self.manager.posters[self.account_id] = self.poster()
        joined = asyncio.Event()
        poster._do_join = AsyncMock(side_effect=lambda job: joined.set())
        loop = asyncio.create_task(self.manager.join_loop())
        try:
            await asyncio.wait_for(joined.wait(), 1)
        finally:
            loop.cancel()
            await asyncio.gather(loop, return_exceptions=True)
        self.assertEqual(poster._do_join.await_args.args[0]["link"], "https://t.me/wanted_group")

    # -- panel changes made while an account connects --------------------

    async def start_with(self, row):
        self.client.get_me.return_value = tl_types.User(id=10)

        async def dialogs():
            for dialog in ():
                yield dialog

        self.client.iter_dialogs = dialogs
        self.client.disconnect.side_effect = lambda: setattr(self.client.is_connected, "return_value", False)
        idle = asyncio.Event()
        self.client.run_until_disconnected.side_effect = idle.wait
        self.addAsyncCleanup(self.manager.stop, self.account_id)
        return await self.manager.start(row, client=self.client)

    async def test_start_uses_current_enabled_switch(self):
        stale = await self.store.account(self.account_id)
        await self.manager.set_enabled(self.account_id, False)
        self.assertTrue(await self.start_with(stale))
        poster = self.manager.poster(self.account_id)
        self.assertFalse(poster.enabled)
        self.assertTrue(poster.paused)

    async def test_switch_changed_during_connect_is_respected(self):
        async def authorized():
            await self.manager.set_enabled(self.account_id, False)
            return True

        self.client.is_user_authorized.side_effect = authorized
        self.assertTrue(await self.start_with(await self.store.account(self.account_id)))
        self.assertTrue(self.manager.poster(self.account_id).paused)

    async def test_start_restores_reply_backoff(self):
        until = await self.store.note_reply_failure(self.account_id, limit=1)
        self.assertTrue(await self.start_with(await self.store.account(self.account_id)))
        poster = self.manager.poster(self.account_id)
        self.assertEqual(poster.reply_paused_until, until)
        self.assertEqual(poster.reply_guard(), herald.ACCOUNT_REPLY_BACKOFF)

    async def test_removed_account_is_not_started_from_a_stale_row(self):
        stale = await self.store.account(self.account_id)
        await self.manager.remove(self.account_id)
        self.assertFalse(await self.manager.start(stale))
        self.manager.client_factory.assert_not_called()
        self.assertEqual((await self.store.account(self.account_id))["status"], "removed")

    # -- an account that is registered but not online ---------------------

    async def test_offline_poster_is_reported_down_and_cannot_leave_groups(self):
        poster = self.manager.posters[self.account_id] = self.poster()
        poster.online = False
        await self.store.upsert_group(-10070, "group", None, 10, self.account_id)
        control = herald.Control(AsyncMock(), self.store, self.cfg, self.manager)
        label = (await self.store.account(self.account_id))["label"]
        self.assertIn(label, (await control.panel.v_home()).text)
        message = SimpleNamespace(text="/leave -10070", answer=AsyncMock())
        await control.cmd_leave(message)
        self.client.delete_dialog.assert_not_awaited()
        self.assertIsNone((await self.store.group(-10070))["left_at"])

    # -- removing an account whose logout fails --------------------------

    async def test_remove_deletes_session_and_warns_when_logout_fails(self):
        with tempfile.TemporaryDirectory() as folder:
            session = str(Path(folder) / "account")
            file = herald._session_file(session)
            file.write_bytes(b"key")
            await self.store.update_account(self.account_id, session=session)
            await self.store.ex(
                "INSERT INTO vpn_leads(group_id,msg_id,report_text,account_id) VALUES(-10070,1,'',?)",
                (self.account_id,),
            )
            await self.store.ex(
                "INSERT INTO ai_reply_reviews(kind,account_id,peer_id,message_id,sender_id,incoming,created_at) "
                "VALUES('lead',?,-10070,2,123,'قیمت چنده؟',?)", (self.account_id, herald.utcnow()),
            )
            self.manager.notify = AsyncMock()
            self.manager.posters[self.account_id] = self.poster()
            self.client.log_out.side_effect = OSError("offline")
            self.client.disconnect.side_effect = lambda: setattr(self.client.is_connected, "return_value", False)
            with self.assertLogs("herald", level="WARNING"):
                await self.manager.remove(self.account_id)
            self.assertFalse(file.exists())
            self.manager.notify.assert_awaited_once()
            self.assertEqual((await self.store.lead(-10070, 1))["status"], "canceled")
            review, = await self.store.q("SELECT state FROM ai_reply_reviews")
            self.assertEqual(review["state"], "obsolete")


class ShutdownTests(unittest.IsolatedAsyncioTestCase):
    async def run_until(self, trigger):
        """Run cmd_run with fake clients; return what was saved and who was still connected."""
        with tempfile.TemporaryDirectory() as folder:
            cfg = herald.Config()
            cfg.db_path = str(Path(folder) / "herald.db")
            ready, order = asyncio.Event(), []
            stores = []
            bot_closed = asyncio.get_running_loop().create_future()
            bot = AsyncMock()
            bot.add_event_handler = Mock()

            async def until_disconnected():
                await bot_closed

            bot.run_until_disconnected.side_effect = until_disconnected

            class Recorded(herald.Store):
                def __init__(self, *args):
                    super().__init__(*args)
                    stores.append(self)

                def close(self):
                    order.append("store")
                    super().close()

            async def speed_loop(manager):
                await stores[0].bump_stat("posts", 7)
                ready.set()
                await asyncio.Event().wait()

            async def stop(manager, account_id, logout=False):
                order.append("account")

            async def start_all(manager):
                await manager.store.ensure_first_account("test")
                manager.posters[1] = Mock(online=True)

            with patch.multiple(herald.Accounts, start_all=start_all, speed_loop=speed_loop, stop=stop), \
                    patch.object(herald, "Store", Recorded), patch.object(herald, "TelegramClient", return_value=bot), \
                    patch.object(herald.gc, "freeze"):
                run = asyncio.create_task(herald.cmd_run(cfg))
                await asyncio.wait_for(ready.wait(), 5)
                trigger(bot_closed)
                done, _ = await asyncio.wait({run}, timeout=2)
                finished = bool(done)
                run.cancel()
                result = (await asyncio.gather(run, return_exceptions=True))[0]
            saved = herald.Store(cfg.db_path)
            try:
                stats = await saved.stats()
            finally:
                saved.close()
            return finished, result, stats, order

    async def test_sigterm_saves_counters_and_stops_accounts(self):
        # Keep a failing implementation from killing the test process.
        previous = signal.signal(signal.SIGTERM, lambda *_: None)
        self.addCleanup(signal.signal, signal.SIGTERM, previous)
        finished, result, stats, order = await self.run_until(lambda _: os.kill(os.getpid(), signal.SIGTERM))
        self.assertTrue(finished)
        self.assertIsNone(result)
        self.assertEqual(stats.get("posts"), 7)
        self.assertEqual(order, ["account", "store"])

    async def test_shutdown_finishes_when_a_service_ignores_cancellation(self):
        release = asyncio.Event()

        async def stubborn():
            while not release.is_set():
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    pass

        task = asyncio.create_task(stubborn())
        await asyncio.sleep(0)
        with patch.object(herald, "CLOSE_TIMEOUT", 0.05, create=True):
            closing = asyncio.create_task(herald._cancel_all(task))
            done, _ = await asyncio.wait({closing}, timeout=2)
        release.set()
        await asyncio.gather(closing, task, return_exceptions=True)
        self.assertTrue(done)

    async def test_database_close_waits_for_a_running_backup(self):
        with tempfile.TemporaryDirectory() as folder:
            store = herald.Store(str(Path(folder) / "herald.db"))
            entered, release, closed = threading.Event(), threading.Event(), threading.Event()
            real = store._conn

            class SlowBackup:
                def __getattr__(self, name):
                    return getattr(real, name)

                def backup(self, target):
                    entered.set()
                    release.wait(5)
                    real.backup(target)

            store._conn = SlowBackup()
            errors_seen = []

            def backup():
                try:
                    store.snapshot(str(Path(folder) / "copy.db"))
                except Exception as error:
                    errors_seen.append(error)

            def close():
                store.close()
                closed.set()

            threads = [threading.Thread(target=backup), threading.Thread(target=close)]
            threads[0].start()
            self.assertTrue(entered.wait(5))
            threads[1].start()
            early = closed.wait(0.2)
            release.set()
            for thread in threads:
                thread.join(5)
            self.assertFalse(early, "closed in the middle of a backup")
            self.assertEqual(errors_seen, [])

    async def test_stop_all_has_an_overall_time_limit(self):
        manager = herald.Accounts(Mock(), herald.Config(), Mock(), client_factory=Mock())
        manager.posters[1] = Mock(online=True)

        async def stuck(account_id, logout=False):
            await asyncio.Event().wait()

        manager.stop = stuck
        with patch.object(herald, "CLOSE_TIMEOUT", 0.05):
            task = asyncio.create_task(manager.stop_all())
            done, _ = await asyncio.wait({task}, timeout=2)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.assertTrue(done)

    async def test_lost_control_bot_ends_the_run_with_an_error(self):
        finished, result, _, order = await self.run_until(lambda closed: closed.set_result(None))
        self.assertTrue(finished)
        self.assertIsInstance(result, ConnectionError)
        self.assertEqual(order, ["account", "store"])


if __name__ == "__main__":
    unittest.main()
