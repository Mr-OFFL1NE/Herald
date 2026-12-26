"""Adding source channels in the panel: which links are taken, and what a refusal says."""

import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

from telethon import utils as tg_utils
from telethon.errors import (
    ChannelPrivateError, InviteHashExpiredError, InviteHashInvalidError, UsernameInvalidError,
)
from telethon.tl import functions
from telethon.tl import types as tl_types

import herald
from test_herald_join_rules import broadcast, invite
from test_herald_reliability import supergroup

GROUP_ID = 1234567890
RLM, LRM, ZWNJ, FSI, PDI = "\u200f", "\u200e", "\u200c", "\u2068", "\u2069"


def incoming(text="", *, caption=None, urls=(), buttons=()):
    return SimpleNamespace(
        text=text, caption=caption, entities=[SimpleNamespace(url=url) for url in urls], caption_entities=[],
        reply_markup=SimpleNamespace(inline_keyboard=[[SimpleNamespace(url=url)] for url in buttons]),
    )


class SourceCase(unittest.IsolatedAsyncioTestCase):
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
        self.panel = herald.Panel(SimpleNamespace(
            store=self.store, cfg=self.cfg, st=self.settings, mgr=self.manager, bot=None))

    async def add_account(self, session):
        account_id = await self.store.add_account(session, warm_start=None)
        poster = herald.Poster(AsyncMock(), self.store, self.cfg, self.settings, account_id)
        poster.client.session = Mock()
        poster.online = True
        poster.notify = AsyncMock(return_value=True)
        self.manager.posters[account_id] = poster
        return poster

    async def send(self, text="", *, kind="channel", **extra):
        """What the panel answers, whether it is done, and every address saved so far."""
        view, done = await self.panel._take_sources(incoming(text, **extra), kind=kind)
        return view.text, done, {row["link"] for row in await self.store.channel_sources(kind=kind)}

    async def add(self, link):
        await self.store.add_channel_sources([link])
        return (await self.store.channel_sources())[-1]

    async def join(self, link, poster=None):
        source = await self.add(link)
        await (poster or self.first)._join_channel_source(source)
        return (await self.store.channel_sources())[-1]

    def requests(self, poster):
        return [type(call.args[0]) for call in poster.client.await_args_list]


class SourceLinkFormatTests(SourceCase):
    async def test_every_common_form_of_a_link_is_accepted(self):
        name, code, number = "https://t.me/linkdoni_sib", "https://t.me/+AbC-d_12", "https://t.me/c/1516311679"
        for text, link in (
            ("https://t.me/linkdoni_sib", name), ("t.me/linkdoni_sib", name), ("HTTP://T.ME/Linkdoni_Sib/", name),
            ("@linkdoni_sib", name), ("linkdoni_sib", name),
            ("https://t.me/linkdoni_sib/123", name), ("https://t.me/linkdoni_sib/12/345?single", name),
            ("https://t.me/s/linkdoni_sib/55", name), ("https://linkdoni_sib.t.me", name),
            ("https://telegram.me/linkdoni_sib", name), ("https://telegram.dog/linkdoni_sib", name),
            ("https://www.t.me/linkdoni_sib", name), ("www.t.me/linkdoni_sib", name),
            ("www.telegram.me/linkdoni_sib", name),
            ("tg://resolve?domain=linkdoni_sib", name),
            ("https://t.me/+AbC-d_12", code), ("https://t.me/joinchat/AbC-d_12", code), ("tg://join?invite=AbC-d_12", code),
            ("https://t.me/c/1516311679/123", number), ("https://t.me/c/1516311679", number),
            ("tg://privatepost?channel=1516311679&post=123", number),
            ("-1001516311679", number), ("1516311679", number),
        ):
            with self.subTest(text):
                self.assertEqual((await self.send(text))[1:], (True, {link}))
                await self.store.ex("DELETE FROM channel_sources")

    async def test_invisible_direction_marks_do_not_break_a_link(self):
        # Copying from a right-to-left message brings these along.
        for text, link in (
            (f"{RLM}https://t.me/linkdoni_sib{RLM}", "https://t.me/linkdoni_sib"),
            (f"https://t.me/linkdoni_sib{ZWNJ}", "https://t.me/linkdoni_sib"),
            (f"{FSI}https://t.me/+AbCdEf{PDI}", "https://t.me/+AbCdEf"),
            (f"{LRM}@linkdoni_sib{LRM}", "https://t.me/linkdoni_sib"),
            (f"{LRM}-1001516311679{RLM}", "https://t.me/c/1516311679"),
            ("\ufeffhttps://t.me/c/1516311679/5\u200b", "https://t.me/c/1516311679"),
        ):
            with self.subTest(ascii(text)):
                self.assertEqual((await self.send(text))[1:], (True, {link}))
                await self.store.ex("DELETE FROM channel_sources")
        self.assertEqual(herald.telegram_channel_links(f"گروه {RLM}https://t.me/some_group{RLM} بیا"),
                         {"https://t.me/some_group"})

    async def test_several_links_in_one_message(self):
        links = {"https://t.me/aaaa_1", "https://t.me/bbbb_2", "https://t.me/+CcCc"}
        for text in (
            "https://t.me/aaaa_1\n@bbbb_2\nhttps://t.me/+CcCc",
            "https://t.me/aaaa_1 t.me/bbbb_2/77 t.me/joinchat/CcCc",
            "https://t.me/aaaa_1\u00a0t.me/bbbb_2/77\u00a0t.me/joinchat/CcCc",
            "https://t.me/aaaa_1,https://t.me/bbbb_2،https://t.me/+CcCc",
            "https://t.me/aaaa_1https://t.me/bbbb_2https://t.me/+CcCc",
            "1. @aaaa_1\n2.@bbbb_2\n3-t.me/+CcCc",
            "۱) @aaaa_1\n۲.@bbbb_2\n۳- t.me/+CcCc",
            "سلام این لینکدونی‌ها رو اضافه کن: https://t.me/aaaa_1\r\n\r\nو @bbbb_2 و (https://t.me/+CcCc)",
        ):
            with self.subTest(text):
                answer, done, saved = await self.send(text)
                self.assertEqual((done, saved), (True, links))
                self.assertIn("۳ منبع به صف عضویت رفت", answer)
                await self.store.ex("DELETE FROM channel_sources")
        self.assertEqual((await self.send("aaaa_1 bbbb_2"))[2], {"https://t.me/aaaa_1", "https://t.me/bbbb_2"})

    async def test_links_hidden_behind_text_buttons_and_captions(self):
        _, done, saved = await self.send(
            "لینک", caption="@aaaa_1", urls=["https://t.me/bbbb_2"], buttons=["https://t.me/+CcCc"])
        self.assertEqual((done, saved), (True, {"https://t.me/aaaa_1", "https://t.me/bbbb_2", "https://t.me/+CcCc"}))

    async def test_plain_words_beside_a_link_are_not_taken_for_ids(self):
        for text in ("Linkdoni VIP https://t.me/xxxx_1", "Join now\n@xxxx_1", "https://t.me/xxxx_1 best links"):
            with self.subTest(text):
                self.assertEqual((await self.send(text))[2], {"https://t.me/xxxx_1"})
                await self.store.ex("DELETE FROM channel_sources")
        answer, _, saved = await self.send("https://t.me/xxxx_1\nother_channel\n-1001516311679")
        self.assertEqual(saved, {"https://t.me/xxxx_1", "https://t.me/c/1516311679"})
        self.assertIn("other_channel", answer)  # an id without @ is not dropped silently

    async def test_other_sites_and_injected_text_are_refused(self):
        for text in (
            "https://evil.example/t.me/abcde", "https://t.me@evil.example/abcde", "https://t.me.evil.example/abcde",
            "https://evil.example/@abcde", "https://evil.example/?u=https://t.me/abcde", "https://instagram.com/abcde",
            "https://evil.example/?u=a,https://t.me/abcde", "https://evil.example/ahttps://t.me/abcde",
            "https://t.me/abcd%2F..%2Fx", "https://t.me:8080/abcde", "javascript://t.me/abcde", "me@gmail.com",
            "https://t.me/share/url?url=https://t.me/abcde", "https://t.me/some_bot?start=1",
            "'; DROP TABLE channel_sources;--",
            "https://www.t.me.evil.example/abcde", "https://www.t.me",
            "@abcde-invalid",
        ):
            with self.subTest(text):
                self.assertEqual((await self.send(text))[1:], (False, set()))
                await self.store.ex("DELETE FROM channel_sources")

    async def test_a_refusal_says_what_is_wrong(self):
        for text, reason in (
            ("سلام", "آدرس کانال یا گروه پیدا نشد"),
            ("https://instagram.com/abcde", "لینک تلگرام نیست"),
            ("https://t.me/+", "لینک دعوت ناقص یا نادرست است"),
            ("https://t.me/addlist/AbCdE", "لینک پوشه"),
            ("https://t.me/some_bot?start=1", "لینک ربات"),
            ("https://t.me/share/url?url=x", "لینک کانال یا گروه نیست"),
        ):
            with self.subTest(text):
                answer, done, _ = await self.send(text)
                self.assertFalse(done)
                self.assertIn(reason, answer)
                self.assertIn("t.me/+", answer)  # shows a correct example
        answer, _, _ = await self.send("https://evil.example/<b>x&")
        self.assertNotIn("<b>x", answer)

    async def test_good_links_are_saved_and_the_bad_one_is_named(self):
        answer, done, saved = await self.send("https://t.me/aaaa_1\nhttps://t.me/addlist/AbCdE")
        self.assertEqual((done, saved), (True, {"https://t.me/aaaa_1"}))
        self.assertIn("addlist/AbCdE", answer)

    async def test_sending_a_stopped_source_again_queues_it_again(self):
        source = await self.add("https://t.me/linkdoni_sib")
        await self.store.channel_source_status(source, "failed", self.first.account_id, "خطا")
        answer, done, _ = await self.send("https://t.me/linkdoni_sib")
        self.assertTrue(done)
        self.assertIn("۱ آدرس متوقف‌شده دوباره به صف رفت", answer)
        self.assertNotIn("✅", answer)
        row, = await self.store.channel_sources()
        self.assertEqual((row["status"], row["error"]), ("pending", None))
        answer, _, _ = await self.send("https://t.me/linkdoni_sib")
        self.assertIn("۱ آدرس از قبل در فهرست است", answer)

    async def test_an_address_of_the_other_list_is_named(self):
        await self.store.add_channel_sources(["https://t.me/coop_group"], kind="cooperation")
        answer, _, saved = await self.send("@coop_group")
        self.assertEqual(saved, set())
        self.assertIn("گروه‌های همکاری", answer)


class SourceJoinTests(SourceCase):
    async def test_link_list_that_is_a_group_becomes_a_source(self):
        # The report: a public link list group was refused as "not the wanted destination".
        chat = supergroup(GROUP_ID, username="linkdoni_sib", left=True)
        self.first.client.get_entity.return_value = chat
        _, done, _ = await self.send("https://t.me/s/linkdoni_sib/123")
        self.assertTrue(done)
        queued, = await self.store.channel_sources()
        await self.first._join_channel_source(queued)
        source, = await self.store.channel_sources()
        self.assertEqual((source["status"], source["error"]), ("active", None))
        self.assertEqual(source["chat_id"], herald.full_chat_id(chat))
        self.first.client.get_entity.assert_awaited_once_with("https://t.me/linkdoni_sib")
        self.assertEqual(self.requests(self.first), [functions.channels.JoinChannelRequest])
        self.assertEqual(await self.store.joins_today(self.first.account_id), 1)

    async def test_private_group_source_is_joined_with_its_invite(self):
        chat = supergroup(GROUP_ID)
        self.first.client.side_effect = [invite("Links", megagroup=True), SimpleNamespace(chats=[chat])]
        source = await self.join("https://t.me/+PrivateLinks")
        self.assertEqual((source["status"], source["chat_id"]), ("active", herald.full_chat_id(chat)))
        self.assertEqual((await self.store.group(source["chat_id"]))["source_only"], 1)

    async def group_source(self):
        chat = supergroup(GROUP_ID, username="linkdoni_sib", left=True)
        self.first.client.get_entity.return_value = chat
        return chat, await self.join("https://t.me/linkdoni_sib")

    async def test_a_source_group_gets_no_ads(self):
        chat, source = await self.group_source()
        chat_id = source["chat_id"]
        await self.store.ex("UPDATE groups SET joined_at=? WHERE chat_id=?", ("2000-01-01T00:00:00+00:00", chat_id))
        # Telegram's own update about the join registers the group once more.
        await self.first._register_chat(chat, new_membership=True)
        self.assertIsNone(await herald.pick_group(self.store, self.cfg, self.settings, self.first.account_id))
        self.assertEqual(await self.first.group_send_guard(chat_id, advertisement=True), herald.GROUP_SOURCE_ONLY)

    async def test_a_source_group_is_not_left_for_being_closed_or_quiet(self):
        _, source = await self.group_source()
        chat_id, old = source["chat_id"], (datetime.now(timezone.utc) - timedelta(days=30)).isoformat(timespec="seconds")
        await self.store.record_confirmed_mute(chat_id, self.first.account_id, herald.PERMANENT_MUTE, "everyone")
        await self.store.ex("UPDATE groups SET confirmed_mute_started_at=? WHERE chat_id=?", (old, chat_id))
        await self.store.set_group_fields(chat_id, prune_at=old, prune_reason="quiet")
        self.assertEqual(await self.store.groups_for_mute_review(self.first.account_id, timedelta(days=2)), [])
        self.assertEqual(await self.store.prune_list(), [])

    async def test_a_kick_or_leaving_stops_the_source_with_the_reason(self):
        chat = supergroup(987654321, username="linkdoni_sib")
        self.first.client.get_entity.return_value = chat
        source = await self.join("https://t.me/linkdoni_sib")
        self.assertEqual(source["chat_id"], tg_utils.get_peer_id(chat))
        self.assertEqual(source["group_id"], herald.full_chat_id(chat))
        update = tl_types.UpdateChannel(chat.id)
        update._entities = {source["chat_id"]: tl_types.ChannelForbidden(chat.id, 0, chat.title, megagroup=True)}
        await self.first.on_raw(update)
        row, = await self.store.channel_sources()
        self.assertEqual((row["status"], row["error"]), ("failed", "اخراج از گروه"))
        await self.store.retry_channel_source(source["id"])
        await self.first._join_channel_source((await self.store.channel_sources())[0])
        await self.first.leave(source["group_id"], "دستی از پنل")
        self.first.client.delete_dialog.assert_awaited_once_with(source["chat_id"])
        row, = await self.store.channel_sources()
        self.assertEqual((row["status"], row["error"]), ("failed", "دستی از پنل"))

    async def test_removing_the_source_gives_back_only_a_former_ad_group(self):
        for posts, source_only in ((0, 1), (3, 0)):
            with self.subTest(posts=posts):
                _, source = await self.group_source()
                if posts:
                    text_id = await self.store.add_text("Former ad")
                    for _ in range(posts):
                        await self.store.log_post(source["group_id"], text_id, True)
                self.assertTrue(await self.store.remove_channel_source(source["id"]))
                self.assertEqual((await self.store.group(source["chat_id"]))["source_only"], source_only)

    async def test_the_account_already_in_the_group_reads_it(self):
        chat = supergroup(GROUP_ID, username="linkdoni_nasa")
        await self.store.upsert_group(herald.full_chat_id(chat), chat.title, chat.username, 10, self.second.account_id)
        source = await self.add("https://t.me/linkdoni_nasa")
        self.assertIs(await self.manager.pick_join_account(source["link"], source=source), self.second)
        self.second.client.get_entity.return_value = chat
        await self.second._join_channel_source(source)
        self.assertEqual(self.requests(self.second), [])
        self.assertEqual((await self.store.channel_sources())[0]["account_id"], self.second.account_id)

    async def test_private_group_of_another_account_names_the_address_to_use(self):
        chat = supergroup(GROUP_ID)
        await self.store.upsert_group(herald.full_chat_id(chat), chat.title, None, 10, self.second.account_id)
        self.first.client.side_effect = [invite("Links", megagroup=True), SimpleNamespace(chats=[chat])]
        source = await self.join("https://t.me/+PrivateLinks")
        self.assertEqual(source["status"], "failed")
        self.assertIn(f"t.me/c/{GROUP_ID}", source["error"])
        self.first.client.delete_dialog.assert_awaited_once_with(chat)
        numeric = await self.add(f"https://t.me/c/{GROUP_ID}")
        self.assertIs(await self.manager.pick_join_account(numeric["link"], source=numeric), self.second)

    async def test_errors_are_explained_in_persian(self):
        person = tl_types.User(5, first_name="Ali")
        robot = tl_types.User(6, first_name="Bot", bot=True)
        cases = (
            ("https://t.me/some_person", {"return_value": person}, "مال یک شخص است"),
            ("https://t.me/some_robot", {"return_value": robot}, "مال یک ربات است"),
            ("https://t.me/nobody_here", {"side_effect": ValueError('No user has "nobody_here" as username')},
             "کانال یا گروهی با این آیدی پیدا نشد"),
            ("https://t.me/bad_name", {"side_effect": UsernameInvalidError(None)}, "کانال یا گروهی با این آیدی پیدا نشد"),
            ("https://t.me/closed_one", {"side_effect": ChannelPrivateError(None)}, "خصوصی است"),
            ("https://t.me/c/1516311679", {"side_effect": ValueError("Could not find the input entity")},
             "عضو آنجا باشد"),
        )
        for link, result, reason in cases:
            with self.subTest(link):
                self.first.client.get_entity = AsyncMock(**result)
                source = await self.join(link)
                self.assertEqual(source["status"], "failed")
                self.assertIn(reason, source["error"])
                self.assertNotRegex(source["error"], r"No user|input entity|caused by")
                self.assertIn(source["error"], (await self.panel.v_sources()).text)
                await self.store.ex("DELETE FROM channel_sources")
        self.assertEqual(self.requests(self.first), [])

    async def test_invite_errors_are_explained_in_persian(self):
        paid = invite("Paid", broadcast=True)
        paid.subscription_pricing = tl_types.StarsSubscriptionPricing(2592000, 100)
        for error, reason in (
            (InviteHashExpiredError(None), "منقضی یا باطل شده"), (InviteHashInvalidError(None), "درست نیست"),
            (paid, "پولی است"),
        ):
            with self.subTest(reason):
                self.first.client.side_effect = [error]
                source = await self.join("https://t.me/+SomeInvite")
                self.assertEqual(source["status"], "failed")
                self.assertIn(reason, source["error"])
                await self.store.ex("DELETE FROM channel_sources")

    async def test_cooperation_still_refuses_a_channel_and_says_where_it_belongs(self):
        self.first.client.get_entity.return_value = broadcast(GROUP_ID, username="news", left=True)
        await self.store.add_channel_sources(["https://t.me/news"], kind="cooperation")
        await self.first._join_channel_source((await self.store.channel_sources(kind="cooperation"))[0])
        row, = await self.store.channel_sources(kind="cooperation")
        self.assertEqual(row["status"], "failed")
        self.assertIn("کانال‌های منبع", row["error"])
        self.assertEqual(self.requests(self.first), [])

    async def test_links_in_a_source_group_are_queued_but_not_mentions_of_people(self):
        _, source = await self.group_source()
        member, channel = tl_types.PeerUser(5), tl_types.PeerChannel(GROUP_ID)

        async def messages(*args, **kw):
            yield tl_types.Message(7, channel, message="@some_member https://t.me/first_group", from_id=member)
            yield tl_types.Message(8, channel, message="@second_group https://t.me/linkdoni_sib")

        self.first.client.iter_messages = MagicMock(side_effect=messages)
        await self.manager.scan_channel_sources()
        rows = await self.store.q("SELECT link,groups_only FROM join_queue ORDER BY link")
        self.assertEqual([tuple(row) for row in rows],
                         [("https://t.me/first_group", 1), ("https://t.me/second_group", 1)])
        self.assertEqual((await self.store.channel_sources())[0]["last_post_id"], 8)


if __name__ == "__main__":
    unittest.main()
