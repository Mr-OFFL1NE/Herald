import asyncio
import time
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from telethon import utils
from telethon.errors import FloodWaitError, PeerFloodError, SlowModeWaitError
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
        await self.store.upsert_group(self.chat_id, "Ads", None, 200, self.account_id)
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

    async def test_slow_mode_only_defers_the_affected_group(self):
        self.client.send_message.side_effect = SlowModeWaitError(request=None, capture=60)
        self.assertFalse((await self.poster.post_once(self.stale_group, self.text))[0])
        self.assertTrue(await self.poster.group_send_guard(self.chat_id))
        self.assertFalse(self.poster.account_send_guard())
        self.assertEqual((await self.store.account_health_inputs(self.account_id))[1], {})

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
        self.client.run_until_disconnected = AsyncMock(side_effect=asyncio.CancelledError)
        self.assertTrue(await self.manager.start(row, client=self.client))
        restarted = self.manager.poster(self.account_id)
        self.assertTrue(restarted.account_send_guard())
        self.assertFalse((await restarted.post_once(self.stale_group, self.text))[0])
        self.assertEqual(self.client.send_message.await_count, 1)
        await asyncio.gather(*self.manager._tasks.values(), return_exceptions=True)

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
        self.assertEqual(self.poster.client.await_count, 2)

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
        await self.store.upsert_group(other_group_id, "Other ads", None, 200, self.account_id)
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


if __name__ == "__main__":
    unittest.main()
