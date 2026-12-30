import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from telethon.tl import functions
from telethon.tl import types as tl_types

import herald
from test_herald_reliability import supergroup


def broadcast(channel_id, **fields):
    chat = supergroup(channel_id, **fields)
    chat.megagroup, chat.broadcast = False, True
    return chat


def invite(title, **kind):
    return tl_types.ChatInvite(title, tl_types.PhotoEmpty(1), 10, color=0, channel=True, **kind)


class JoinRuleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = herald.Store(":memory:")
        self.addCleanup(self.store.close)
        self.cfg = herald.Config()
        self.settings = herald.Settings(self.store, self.cfg)
        await self.settings.load()
        self.manager = herald.Accounts(self.store, self.cfg, self.settings, client_factory=Mock())
        self.manager.notify = AsyncMock()
        self.first = await self.add_account("first")
        self.second = await self.add_account("second")

    async def add_account(self, session):
        account_id = await self.store.add_account(session, warm_start=None)
        poster = herald.Poster(AsyncMock(), self.store, self.cfg, self.settings, account_id)
        poster.online = True
        poster.notify = AsyncMock(return_value=True)
        self.manager.posters[account_id] = poster
        return poster

    async def join(self, poster, link):
        self.assertTrue(await self.store.queue_join(link))
        await poster._do_join(await self.store.next_join())

    def requests(self, poster):
        return [type(call.args[0]) for call in poster.client.await_args_list]

    async def add_cooperation_group(self, poster, chat):
        link = f"https://t.me/{chat.username}"
        await self.store.add_channel_sources([link], kind="cooperation")
        source = (await self.store.channel_sources("pending", kind="cooperation"))[0]
        await self.store.activate_channel_source(
            source, herald.full_chat_id(chat), chat.title, poster.account_id, joined=True, username=chat.username)
        await poster.refresh()
        return link, source["id"]

    # -- a group without any of our accounts is open again ----------------

    async def test_another_account_joins_a_group_that_kicked_the_first(self):
        chat = supergroup(1, username="open_group", left=True)
        chat_id, link = herald.full_chat_id(chat), "https://t.me/open_group"
        for poster in (self.first, self.second):
            poster.client.get_entity.return_value = chat
        await self.join(self.first, link)
        await self.first._group_kicked(chat_id)
        self.assertTrue(await self.store.queue_join(link))
        # The second account is preferred even when it has more groups.
        await self.store.upsert_group(-10099, "other", None, 10, self.second.account_id)
        self.assertIs(await self.manager.pick_join_account(link), self.second)
        await self.second._do_join(await self.store.next_join())
        group = await self.store.group(chat_id)
        self.assertEqual((group["account_id"], group["left_at"], group["blocked"], group["enabled"]),
                         (self.second.account_id, None, 0, 1))
        self.assertIsNone(await self.second.group_send_guard(chat_id) or None)
        # A later kick of the new owner is recorded as well.
        await self.second._group_kicked(chat_id)
        self.assertIsNotNone((await self.store.group(chat_id))["left_at"])

    async def test_group_with_one_of_our_accounts_stays_closed_to_the_others(self):
        chat = supergroup(2, username="busy_group", left=True)
        self.first.client.get_entity.return_value = self.second.client.get_entity.return_value = chat
        await self.join(self.first, "https://t.me/busy_group")
        self.assertFalse(await self.store.queue_join("https://t.me/busy_group"))
        self.second.client.reset_mock()
        await self.join(self.second, "@busy_group")
        self.assertNotIn(functions.channels.JoinChannelRequest, self.requests(self.second))
        self.assertEqual((await self.store.group(herald.full_chat_id(chat)))["account_id"], self.first.account_id)

    async def test_private_link_can_be_sent_again_only_after_leaving(self):
        chat, link = supergroup(3), "https://t.me/+PrivateGroup"
        self.first.client.side_effect = [invite(chat.title, megagroup=True), SimpleNamespace(chats=[chat])]
        self.first.client.get_entity.return_value = chat
        await self.join(self.first, link)
        self.assertFalse(await self.store.queue_join(link))
        await self.first.leave(herald.full_chat_id(chat), "panel")
        self.assertTrue(await self.store.queue_join(link))

    async def test_source_reopens_a_kicked_group_but_not_one_we_chose_to_leave(self):
        await self.store.add_channel_sources(["https://t.me/news"])
        source = (await self.store.channel_sources("pending"))[0]
        await self.store.activate_channel_source(source, -10050, "news", self.first.account_id)
        source = (await self.store.channel_sources())[0]
        for number, name in enumerate(("kicked_group", "left_group", "current_group"), 60):
            await self.store.upsert_group(-number, name, name, 10, self.first.account_id)
            await self.store.queue_join(f"https://t.me/{name}")
            await self.store.finish_join((await self.store.next_join())["id"], "joined")
        await self.first.refresh()
        await self.first._group_kicked(-60)
        await self.first.leave(-61, "panel")
        links = {f"https://t.me/{name}" for name in ("kicked_group", "left_group", "current_group", "new_group")}
        self.assertEqual(await self.store.enqueue_channel_posts(source, links, 5), 2)
        pending = await self.store.q("SELECT link FROM join_queue WHERE status='pending'")
        self.assertEqual({row["link"] for row in pending}, {"https://t.me/kicked_group", "https://t.me/new_group"})

    async def test_old_dialog_of_a_kicked_account_does_not_revive_the_group(self):
        rights = tl_types.ChatBannedRights(until_date=None, view_messages=True)
        for number, fields in ((4, {"left": True}), (5, {"banned_rights": rights})):
            with self.subTest(fields):
                chat = supergroup(number, **fields)
                chat_id = herald.full_chat_id(chat)
                await self.store.upsert_group(chat_id, chat.title, None, 10, self.first.account_id)

                async def dialogs():
                    yield SimpleNamespace(entity=chat)

                self.first.client.iter_dialogs = dialogs
                for _ in range(2):
                    await self.first.sync_dialogs()
                    self.assertIsNotNone((await self.store.group(chat_id))["left_at"])
                await self.first._register_chat(chat, new_membership=True)
                self.assertIsNotNone((await self.store.group(chat_id))["left_at"])
                self.assertFalse(await self.store.is_vpn_approved(chat_id))
        self.assertEqual((await self.store.account_health_inputs(self.first.account_id))[1], {"kick": 2})

    async def test_group_is_closed_to_every_account_after_three_removals(self):
        third = await self.add_account("third")
        fourth = await self.add_account("fourth")
        chat = supergroup(20, username="strict_group", left=True)
        chat_id, link = herald.full_chat_id(chat), "https://t.me/strict_group"
        await self.store.add_channel_sources(["https://t.me/news"])
        source = (await self.store.channel_sources("pending"))[0]
        await self.store.activate_channel_source(source, -10050, "news", self.first.account_id)
        entered = []
        for post in range(1, 6):
            source = (await self.store.channel_sources())[0]
            if not await self.store.enqueue_channel_posts(source, {link}, post):
                break
            poster = await self.manager.pick_join_account(link)
            poster.client.get_entity.return_value = chat
            await poster._do_join(await self.store.next_join())
            entered.append(poster)
            await poster._group_kicked(chat_id)
            await poster._group_kicked(chat_id)  # Telegram repeats updates
        self.assertEqual((len(entered), len({p.account_id for p in entered})), (3, 3))
        self.assertIn("⛔️", entered[-1].notify.await_args.args[0])
        self.assertNotIn("⛔️", entered[0].notify.await_args.args[0])
        self.assertFalse(await self.store.queue_join(link))
        last = next(p for p in (self.first, self.second, third, fourth) if p not in entered)
        last.client.get_entity.return_value = chat
        await self.join(last, "@strict_group")  # another spelling of the same link
        self.assertNotIn(functions.channels.JoinChannelRequest, self.requests(last))
        self.assertIsNotNone((await self.store.group(chat_id))["left_at"])
        # A private link shows the group only after joining: it is left at once,
        # even if the update about the join was handled first.
        private = supergroup(20)

        async def answer(request):
            if isinstance(request, functions.messages.CheckChatInviteRequest):
                return invite(private.title, megagroup=True)
            await self.store.upsert_group(chat_id, private.title, None, 1, last.account_id, new_membership=True)
            return SimpleNamespace(chats=[private])

        last.client.side_effect = answer
        last.client.get_entity.return_value = private
        await self.join(last, "https://t.me/+OtherLink")
        last.client.delete_dialog.assert_awaited_once_with(chat_id)
        self.assertIsNotNone((await self.store.group(chat_id))["left_at"])

    async def test_mute_exits_count_but_our_own_exits_do_not(self):
        for number in range(6):
            await self.store.upsert_group(-80, "group", None, 1, self.first.account_id, new_membership=True)
            await self.store.mark_left(-80, "reason", blocked=number % 2 == 0)
            self.assertEqual(bool(await self.second._join_conflict(-80)), number >= 4)
        self.assertEqual(await self.store.group_removals(-80), {self.first.account_id: 3})

    async def test_closed_group_is_not_revived_by_dialogs_or_updates(self):
        chat = supergroup(21)
        chat_id = herald.full_chat_id(chat)
        for _ in range(3):
            await self.store.upsert_group(chat_id, chat.title, None, 1, self.first.account_id, new_membership=True)
            await self.store.record_group_kick(chat_id, self.first.account_id, "kick")

        async def dialogs():
            yield SimpleNamespace(entity=chat)

        for poster in (self.second, self.first):
            poster.client.iter_dialogs = dialogs
            await poster.sync_dialogs()
            await poster._register_chat(chat, new_membership=True)
            group = await self.store.group(chat_id)
            self.assertEqual((bool(group["left_at"]), group["blocked"], group["enabled"]), (True, 1, 0))
            self.assertNotIn(chat_id, poster._watched)
            self.assertTrue(await poster.group_send_guard(chat_id))

    # -- numbers of an account survive a change of owner ------------------

    async def test_join_still_counts_after_its_link_is_queued_again(self):
        chat, link = supergroup(22, username="counted_group", left=True), "https://t.me/counted_group"
        joins = []
        await self.store.queue_join(link)
        for poster in (self.first, self.second):
            poster.client.get_entity.return_value = chat
            await poster._do_join(await self.store.next_join())
            await poster._group_kicked(herald.full_chat_id(chat))
            self.assertTrue(await self.store.queue_join(link))
            joins.append([await self.store.joins_today(p.account_id) for p in (self.first, self.second)])
        self.assertEqual(joins, [[1, 0], [1, 1]])
        self.assertEqual(await self.store.joins_today(), 2)
        overview = await self.store.account_overview()
        self.assertEqual([overview[p.account_id]["joins"] for p in (self.first, self.second)], [1, 1])

    async def test_posts_stay_with_the_account_that_sent_them(self):
        first, second = self.first.account_id, self.second.account_id
        text_id = await self.store.add_text("ad")
        await self.store.upsert_group(-90, "group", None, 1, first)
        await self.store.log_post(-90, text_id, True, account_id=first)
        await self.store.mark_left(-90, "reason")
        await self.store.upsert_group(-90, "group", None, 1, second, new_membership=True)
        report = (await self.store.day_summary(0))["accounts"]
        self.assertEqual({account: row["posts"] for account, row in report.items()}, {first: 1})
        self.assertEqual([(await self.store.account_health_inputs(a))[0] for a in (first, second)], [1, 0])
        since = datetime.now(timezone.utc) - timedelta(hours=1)
        self.assertIsNotNone(await self.store.last_account_post_since(first, since))
        self.assertIsNone(await self.store.last_account_post_since(second, since))

    # -- channels are only joined as a source -----------------------------

    async def test_channel_links_are_never_joined_from_the_queue(self):
        chat = broadcast(6, username="some_channel", left=True)
        self.first.client.get_entity.return_value = chat
        self.first.client.side_effect = [invite("channel", broadcast=True)]
        for link in ("https://t.me/some_channel", "https://t.me/+ChannelInvite"):
            with self.subTest(link):
                self.first.notify.reset_mock()
                await self.join(self.first, link)
                self.first.notify.assert_awaited_once()
        self.assertEqual(self.requests(self.first), [functions.messages.CheckChatInviteRequest])
        self.assertEqual(await self.store.all_groups(), [])
        self.assertEqual(await self.store.queue_summary(), {"ignored": 2})

    async def test_source_channel_is_still_joined(self):
        self.first.client.get_entity.return_value = broadcast(7, username="source_channel", left=True)
        await self.store.add_channel_sources(["https://t.me/source_channel"])
        await self.first._join_channel_source((await self.store.channel_sources("pending"))[0])
        self.assertEqual(self.requests(self.first), [functions.channels.JoinChannelRequest])
        self.assertEqual((await self.store.channel_sources())[0]["status"], "active")

    # -- an invite answer without the group --------------------------------

    async def test_silent_join_of_another_accounts_group_is_undone(self):
        chat = supergroup(8)
        chat.date = datetime.now(timezone.utc)
        chat_id = herald.full_chat_id(chat)
        await self.store.upsert_group(chat_id, chat.title, None, 10, self.first.account_id)
        self.second.client.side_effect = [
            invite(chat.title, megagroup=True), SimpleNamespace(chats=[]), OSError("no answer")]

        async def dialogs(limit=None):
            old = supergroup(9)
            old.title = chat.title  # same name, joined long ago
            yield SimpleNamespace(entity=old)
            yield SimpleNamespace(entity=chat)

        self.second.client.iter_dialogs = dialogs
        self.second.client.get_entity.return_value = chat
        await self.join(self.second, "https://t.me/+SilentJoin")
        self.second.client.delete_dialog.assert_awaited_once_with(chat_id)
        self.assertEqual(await self.store.queue_summary(), {"duplicate": 1})

    # -- cooperation groups -------------------------------------------------

    async def test_left_cooperation_group_stops_and_can_be_retried_by_another_account(self):
        chat = supergroup(10, username="coop_group", left=True)
        chat_id = herald.full_chat_id(chat)
        link, source_id = await self.add_cooperation_group(self.first, chat)
        until = datetime.now(timezone.utc) + timedelta(days=1)
        await self.store.record_confirmed_mute(chat_id, self.first.account_id, until, "personal")
        await self.first.leave(chat_id, "panel")
        self.assertEqual((await self.store.channel_sources(kind="cooperation"))[0]["status"], "failed")
        self.assertTrue(await self.store.retry_channel_source(source_id, kind="cooperation"))
        self.second.client.get_entity.return_value = chat
        await self.second._join_channel_source((await self.store.channel_sources("pending", kind="cooperation"))[0])
        group = await self.store.group(chat_id)
        self.assertEqual((group["account_id"], group["left_at"], group["muted_until"], group["cooperation_only"]),
                         (self.second.account_id, None, None, 1))

    async def test_kicked_cooperation_group_can_be_retried_by_another_account(self):
        chat = supergroup(11, username="coop_kicked", left=True)
        chat_id = herald.full_chat_id(chat)
        link, source_id = await self.add_cooperation_group(self.first, chat)
        await self.first._group_kicked(chat_id)
        self.assertTrue(await self.store.retry_channel_source(source_id, kind="cooperation"))
        source = (await self.store.channel_sources("pending", kind="cooperation"))[0]
        self.assertIs(await self.manager.pick_join_account(link, source=source), self.second)
        self.second.client.get_entity.return_value = chat
        await self.second._join_channel_source(source)
        self.assertEqual((await self.store.channel_sources(kind="cooperation"))[0]["status"], "active")
        self.assertIsNone((await self.store.group(chat_id))["left_at"])

    async def test_cooperation_group_gets_no_low_activity_warning(self):
        chat = supergroup(12, username="coop_quiet")
        await self.add_cooperation_group(self.first, chat)
        await self.store.upsert_group(-70, "quiet group", None, 10, self.first.account_id)
        self.first.notify.reset_mock()
        with patch.object(self.first, "_dead_reason", AsyncMock(return_value="quiet")):
            await self.first._prune_round()
        self.assertIsNone((await self.store.group(herald.full_chat_id(chat)))["prune_at"])
        self.assertIsNotNone((await self.store.group(-70))["prune_at"])
        self.first.notify.assert_awaited_once()

    # -- /cancel while a custom reply is expected ---------------------------

    async def test_commands_are_not_sent_to_the_customer(self):
        control = herald.Control(AsyncMock(), self.store, self.cfg, self.manager)
        control._deliver = AsyncMock(return_value=None)
        for text in ("/cancel", "/cancel@herald_bot", "/stats"):
            with self.subTest(text):
                control._custom[(-5, 2, 3)] = (6, 7, "g", time.monotonic() + 99)
                message = SimpleNamespace(
                    text=text, caption=None, chat=SimpleNamespace(id=-5, type="supergroup"), reply=AsyncMock(),
                    from_user=SimpleNamespace(id=3), reply_to_message=SimpleNamespace(message_id=2))
                await control.feed_message(message)
                control._deliver.assert_not_awaited()
                self.assertEqual(bool(control._custom), not text.startswith("/cancel"))


if __name__ == "__main__":
    unittest.main()
