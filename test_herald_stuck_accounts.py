import asyncio
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from telethon.extensions import html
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

    async def test_connection_that_closes_late_is_still_reconnected(self):
        poster = self.register()
        self.manager.RECONNECT_DELAYS = (0, 0)
        self.client.closed.set()
        idle = asyncio.Event()
        poster.posting_loop = poster.prune_loop = poster.mute_review_loop = idle.wait
        attempts = []

        async def flaky_disconnect():
            attempts.append(1)
            if len(attempts) == 1:
                raise OSError("first try fails")
            self.client.connected = False

        self.client.disconnect.side_effect = flaky_disconnect
        with patch.object(self.manager, "start", AsyncMock(return_value=True)) as start, \
                self.assertLogs("herald", level="ERROR"):
            await asyncio.wait_for(self.manager._supervise(poster), 5)
        start.assert_awaited_once()
        self.assertNotIn(self.account_id, self.manager.posters)

    async def test_hanging_telegram_calls_do_not_block_stopping(self):
        async def hang():
            await asyncio.Event().wait()

        for name in ("disconnect", "log_out"):
            with self.subTest(name), patch.object(herald, "CLOSE_TIMEOUT", 0.05, create=True):
                client = self.client = ControlledClient()
                getattr(client, name).side_effect = hang
                self.register()
                self.manager._stopping[self.account_id] = name == "log_out"
                task = asyncio.create_task(self.manager._close_account(self.manager.posters[self.account_id]))
                done, _ = await asyncio.wait({task}, timeout=2)
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
                self.assertTrue(done, f"{name} blocked the clean-up")
                self.assertEqual(client.is_connected(), name == "disconnect")
                self.manager._stopping.clear()
                self.manager.posters.clear()

    async def test_start_survives_a_cleanup_error(self):
        self.client.is_user_authorized = AsyncMock(side_effect=OSError("network"))
        with patch.object(self.manager, "_close_account", side_effect=RuntimeError("cleanup bug")), \
                self.assertLogs("herald", level="ERROR"):
            self.assertFalse(await self.manager.start(self.row, client=self.client))

    async def test_removing_an_offline_account_warns_that_its_session_is_still_open(self):
        with tempfile.TemporaryDirectory() as folder:
            session = str(Path(folder) / "account")
            herald._session_file(session).write_bytes(b"key")
            await self.store.update_account(self.account_id, session=session, status="error")
            await self.manager.remove(self.account_id)
        self.manager.notify.assert_awaited_once()

    async def boot(self, start):
        """start_all with a scripted start(); returns the retry task, if any."""
        await self.store.ex("DELETE FROM accounts WHERE id<>?", (self.account_id,))
        self.manager.RECONNECT_DELAYS = (0, 0)
        with patch.object(self.manager, "start", side_effect=start) as mocked:
            await self.manager.start_all()
            retry = self.manager._tasks.get(self.account_id)
            if retry is not None:
                await asyncio.wait_for(retry, 5)
            return mocked.await_count

    async def test_account_that_fails_at_boot_is_retried(self):
        results = iter([False, False, True])

        async def start(row, quiet=False):
            await self.store.update_account(row["id"], status="error")
            return next(results)

        self.assertEqual(await self.boot(start), 3)
        self.assertNotIn(self.account_id, self.manager._tasks)

    async def test_logged_out_account_is_not_retried_at_boot(self):
        async def start(row, quiet=False):
            await self.store.update_account(row["id"], status="needs_login")
            return False

        self.assertEqual(await self.boot(start), 1)

    async def test_stop_cancels_retries_after_a_failed_boot(self):
        self.manager.client_factory.side_effect = OSError("network")
        with self.assertLogs("herald", level="ERROR"):
            await self.manager.start_all()
        self.assertIn(self.account_id, self.manager._tasks)
        await asyncio.wait_for(self.manager.stop_all(), 5)
        self.assertEqual(self.manager._tasks, {})

    async def test_remove_cancels_retries_after_a_failed_boot(self):
        self.manager.client_factory.side_effect = OSError("network")
        with self.assertLogs("herald", level="ERROR"):
            await self.manager.start_all()
        retry = self.manager._tasks[self.account_id]
        await asyncio.wait_for(self.manager.remove(self.account_id), 5)
        self.assertTrue(retry.cancelled())
        self.assertEqual((await self.store.account(self.account_id))["status"], "removed")
        self.assertEqual(self.manager.client_factory.call_count, 1)

    # -- panel messages ---------------------------------------------------

    async def test_long_direct_message_still_reaches_the_admin(self):
        bot = AsyncMock()
        bot.send_message.return_value = Mock(message_id=5)
        control = herald.Control(bot, self.store, self.cfg, self.manager)
        sender = User(id=77, first_name="buyer")
        for number, char in enumerate("x&<😀", 1):
            with self.subTest(char):
                message = SimpleNamespace(message=char * 4096, id=number)
                event = SimpleNamespace(message=message, get_sender=AsyncMock(return_value=sender))
                await control.on_dm(event, self.account_id)
                # Telethon sends the parsed text, so "&amp;" counts as one character.
                text, _ = html.parse(bot.send_message.await_args.args[1])
                self.assertLessEqual(len(text.encode("utf-16-le")) // 2, 4096)
                self.assertNotIn("\ufffd", text)
                self.assertGreater(text.count(char), 1500)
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
