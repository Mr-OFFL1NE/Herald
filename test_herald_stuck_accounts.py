import asyncio
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from telethon.tl.types import User

import herald
from test_herald_lifecycle import ControlledClient


class StuckAccountTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = herald.Store(":memory:")
        self.addCleanup(self.store.close)
        self.cfg = herald.Config()
        self.settings = herald.Settings(self.store, self.cfg)
        await self.settings.load()
        self.account_id = await self.store.add_account("stuck-test-session", warm_start=None)
        self.row = await self.store.account(self.account_id)
        self.manager = herald.Accounts(self.store, self.cfg, self.settings, client_factory=Mock())
        self.manager.notify = AsyncMock()
        self.client = ControlledClient()
        self.client.remove_event_handler = Mock()

    def register(self):
        poster = herald.Poster(self.client, self.store, self.cfg, self.settings, self.account_id)
        self.manager.posters[self.account_id] = poster
        return poster

    async def test_remove_finishes_when_the_connection_cannot_be_closed(self):
        self.register()
        await self.store.upsert_group(-10080, "group", None, 10, self.account_id)
        self.client.log_out.side_effect = OSError("no logout")
        self.client.disconnect.side_effect = OSError("no disconnect")
        with self.assertLogs("herald", level="WARNING"):
            released = await self.manager.remove(self.account_id)
        self.assertEqual(released, 1)
        self.assertIsNotNone((await self.store.account(self.account_id))["removed_at"])
        self.assertNotIn(self.account_id, self.manager.posters)
        self.client.remove_event_handler.assert_called_once()

    async def test_reconnect_reports_a_connection_that_cannot_be_closed(self):
        self.register()
        self.client.disconnect.side_effect = OSError("no disconnect")
        with self.assertLogs("herald", level="ERROR"):
            self.assertFalse(await self.manager.reconnect(self.account_id))
        self.manager.client_factory.assert_not_called()
        row = await self.store.account(self.account_id)
        self.assertEqual(row["status"], "error")
        self.assertTrue(row["status_note"])

    async def test_cleanup_error_still_reaches_reconnect(self):
        poster = self.register()
        self.manager.RECONNECT_DELAYS = (0,)
        self.client.closed.set()
        idle = asyncio.Event()
        poster.posting_loop = poster.prune_loop = poster.mute_review_loop = idle.wait

        async def broken_close(*_):
            self.client.connected = False
            raise RuntimeError("cleanup bug")

        with patch.object(self.manager, "_close_account", side_effect=broken_close), \
                patch.object(self.manager, "start", AsyncMock(return_value=True)) as start, \
                self.assertLogs("herald", level="ERROR"):
            await asyncio.wait_for(asyncio.gather(self.manager._supervise(poster), return_exceptions=True), 5)
        start.assert_awaited_once()

    async def begin_slow_start(self):
        syncing = asyncio.Event()

        async def dialogs():
            syncing.set()
            await asyncio.Event().wait()
            yield

        self.client.iter_dialogs = dialogs
        start = asyncio.create_task(self.manager.start(self.row, client=self.client))
        await asyncio.wait_for(syncing.wait(), 5)
        return start

    async def test_stop_interrupts_a_slow_dialog_sync(self):
        start = await self.begin_slow_start()
        stop = asyncio.create_task(self.manager.stop(self.account_id))
        done, _ = await asyncio.wait({stop}, timeout=1)
        if not done:
            start.cancel()
            await asyncio.gather(start, stop, return_exceptions=True)
        self.assertTrue(done, "stop waited for the whole dialog sync")
        self.assertFalse(await asyncio.wait_for(start, 5))
        self.assertFalse(self.client.is_connected())
        self.assertNotIn(self.account_id, self.manager.posters)

    async def test_cancelling_the_caller_of_start_still_propagates(self):
        start = await self.begin_slow_start()
        start.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(start, 5)
        self.assertFalse(self.client.is_connected())
        self.assertNotIn(self.account_id, self.manager.posters)

    # -- panel messages ---------------------------------------------------

    async def test_long_direct_message_still_reaches_the_admin(self):
        bot = AsyncMock()
        bot.send_message.return_value = Mock(message_id=5)
        control = herald.Control(bot, self.store, self.cfg, self.manager)
        sender = User(id=77, first_name="buyer")
        event = SimpleNamespace(message=SimpleNamespace(message="x" * 4096, id=1), get_sender=AsyncMock(return_value=sender))
        await control.on_dm(event, self.account_id)
        text = bot.send_message.await_args.args[1]
        self.assertLessEqual(len(text), 4096)
        self.assertEqual(await self.store.user_for_control_msg(5), (77, self.account_id))

    async def test_added_account_is_not_called_connected_when_it_is_offline(self):
        control = herald.Control(AsyncMock(), self.store, self.cfg, self.manager)
        offline = (await control.panel._account_added(self.account_id)).text
        self.register().online = True
        online = (await control.panel._account_added(self.account_id)).text
        self.assertNotIn("اضافه و وصل شد", offline)
        self.assertIn("اضافه و وصل شد", online)


if __name__ == "__main__":
    unittest.main()
