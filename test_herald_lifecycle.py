import asyncio
import unittest
from unittest.mock import AsyncMock, Mock, patch

from telethon.tl.types import User

import herald


class ControlledClient:
    def __init__(self):
        self.connected = True
        self.watching = asyncio.Event()
        self.closed = asyncio.Event()
        self.disconnect_started = asyncio.Event()
        self.allow_disconnect = asyncio.Event()
        self.allow_disconnect.set()
        self.disconnect = AsyncMock(side_effect=self._disconnect)
        self.log_out = AsyncMock(side_effect=self._log_out)
        self.add_event_handler = Mock()
        self.watcher = None

    def is_connected(self):
        return self.connected

    async def is_user_authorized(self):
        return True

    async def get_me(self):
        return User(id=10)

    async def iter_dialogs(self):
        for dialog in ():
            yield dialog

    async def run_until_disconnected(self):
        self.watcher = asyncio.current_task()
        self.watching.set()
        await self.closed.wait()

    async def _disconnect(self):
        self.disconnect_started.set()
        await self.allow_disconnect.wait()
        self.connected = False
        self.closed.set()

    async def _log_out(self):
        if not self.connected:
            raise AssertionError("logout must run while the client is connected")
        await self.disconnect()
        return True


class AccountLifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.store = herald.Store(":memory:")
        self.addCleanup(self.store.close)
        self.cfg = herald.Config()
        self.settings = herald.Settings(self.store, self.cfg)
        await self.settings.load()
        self.account_id = await self.store.add_account("test-session", warm_start=None)
        self.row = await self.store.account(self.account_id)
        self.factory = Mock(side_effect=AssertionError("unexpected reconnect"))
        self.manager = herald.Accounts(self.store, self.cfg, self.settings, client_factory=self.factory)
        self.manager.RECONNECT_DELAYS = (0,)
        self.manager.notify = AsyncMock()
        self.client = ControlledClient()
        self.poster = herald.Poster(self.client, self.store, self.cfg, self.settings, self.account_id)
        self.poster.online = True
        self.manager.posters[self.account_id] = self.poster
        self.crash = asyncio.Event()
        self.cleanup_entered = asyncio.Event()
        self.release_cleanup = asyncio.Event()
        self.release_cleanup.set()
        self.workers = {}
        self.started = {name: asyncio.Event() for name in ("posting", "pruning", "mute-review", "check")}
        self.poster.posting_loop = self._posting
        self.poster.prune_loop = self._pruning
        self.poster.mute_review_loop = self._mute_review
        check = asyncio.create_task(self._park("check"))
        self.poster._checks.add(check)
        check.add_done_callback(self.poster._checks.discard)
        self.supervisor = asyncio.create_task(self.manager._supervise(self.poster))
        self.manager._tasks[self.account_id] = self.supervisor
        self.addAsyncCleanup(self._finish_test)
        await self._event(self.client.watching)
        for started in self.started.values():
            await self._event(started)

    async def _event(self, event):
        await asyncio.wait_for(event.wait(), 2)

    async def _posting(self):
        self.workers["posting"] = asyncio.current_task()
        self.started["posting"].set()
        await self.crash.wait()
        raise TypeError("posting regression test")

    async def _pruning(self):
        try:
            await self._park("pruning")
        finally:
            self.cleanup_entered.set()
            await self.release_cleanup.wait()

    async def _mute_review(self):
        await self._park("mute-review")

    async def _park(self, name):
        self.workers[name] = asyncio.current_task()
        self.started[name].set()
        await asyncio.Event().wait()

    async def _request_stop(self, *, logout=False):
        entered = asyncio.Event()

        async def run():
            entered.set()
            await self.manager.stop(self.account_id, logout=logout)

        task = asyncio.create_task(run())
        self.addAsyncCleanup(self._drain, task)
        await self._event(entered)
        return task

    async def _drain(self, task):
        self.release_cleanup.set()
        self.client.allow_disconnect.set()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 2)

    async def _finish_test(self):
        self.release_cleanup.set()
        self.client.allow_disconnect.set()
        await asyncio.wait_for(self.manager.stop(self.account_id), 2)

    async def _assert_cancelled(self, task):
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), 2)
        self.assertTrue(task.cancelled())

    async def _cancel_at_barrier(self, task):
        task.cancel()
        barrier = asyncio.Event()
        asyncio.get_running_loop().call_soon(barrier.set)
        await self._event(barrier)

    def _assert_closed(self):
        self.assertFalse(self.client.is_connected())
        self.client.disconnect.assert_awaited_once()
        self.factory.assert_not_called()
        self.assertTrue(self.supervisor.done())
        for name, worker in {**self.workers, "telegram": self.client.watcher}.items():
            with self.subTest(worker=name):
                self.assertTrue(worker.done())
        self.assertFalse(self.poster._checks)
        self.assertNotIn(self.account_id, self.manager.posters)
        self.assertNotIn(self.account_id, self.manager._tasks)
        self.assertNotIn(self.account_id, self.manager._stopping)
        self.assertNotIn(self.account_id, self.manager._stop_tasks)

    async def test_supervisor_cancellation_drains_workers_and_disconnects(self):
        self.supervisor.cancel()
        await self._assert_cancelled(self.supervisor)
        self._assert_closed()

    async def test_supervisor_survives_repeated_cancellation_during_cleanup(self):
        self.release_cleanup.clear()
        self.client.allow_disconnect.clear()
        self.supervisor.cancel()
        await self._event(self.cleanup_entered)
        await self._cancel_at_barrier(self.supervisor)
        self.release_cleanup.set()
        await self._event(self.client.disconnect_started)
        await self._cancel_at_barrier(self.supervisor)
        self.assertFalse(self.supervisor.done())
        self.assertFalse(await self.manager.start(self.row))
        self.client.allow_disconnect.set()
        await self._assert_cancelled(self.supervisor)
        self._assert_closed()

    async def test_stop_joins_supervisor_cleanup_already_in_progress(self):
        self.release_cleanup.clear()
        self.supervisor.cancel()
        await self._event(self.cleanup_entered)
        stop = await self._request_stop()
        self.assertIn(self.account_id, self.manager._stopping)
        self.assertFalse(stop.done())
        self.release_cleanup.set()
        await asyncio.wait_for(stop, 2)
        self._assert_closed()

    async def test_worker_failure_racing_with_stop_does_not_reconnect(self):
        self.release_cleanup.clear()
        with patch.object(herald.log, "error") as report:
            self.crash.set()
            stop = await self._request_stop()
            await self._event(self.cleanup_entered)
            self.assertFalse(stop.done())
            self.release_cleanup.set()
            await asyncio.wait_for(stop, 2)
        self.assertLessEqual(report.call_count, 1)
        self._assert_closed()

    async def test_stop_cancellation_during_disconnect_does_not_clear_stopping_early(self):
        self.client.allow_disconnect.clear()
        stop = await self._request_stop()
        await self._event(self.client.disconnect_started)
        await self._cancel_at_barrier(stop)
        self.assertIn(self.account_id, self.manager._stopping)
        self.assertFalse(stop.done())
        self.assertFalse(await self.manager.start(self.row))
        self.client.allow_disconnect.set()
        await self._assert_cancelled(stop)
        self._assert_closed()

    async def test_concurrent_stops_share_cleanup_and_keep_the_flag_until_done(self):
        self.client.allow_disconnect.clear()
        first = await self._request_stop()
        await self._event(self.client.disconnect_started)
        second = await self._request_stop()
        await self._cancel_at_barrier(first)
        self.assertFalse(first.done())
        self.assertFalse(second.done())
        self.assertIn(self.account_id, self.manager._stopping)
        self.client.allow_disconnect.set()
        await self._assert_cancelled(first)
        await asyncio.wait_for(second, 2)
        await self.manager.stop(self.account_id)
        self._assert_closed()

    async def test_restart_succeeds_after_interrupted_shutdown(self):
        self.client.allow_disconnect.clear()
        stop = await self._request_stop()
        await self._event(self.client.disconnect_started)
        stop.cancel()
        self.client.allow_disconnect.set()
        await self._assert_cancelled(stop)
        self._assert_closed()

        replacement = ControlledClient()
        idle = asyncio.Event()
        with patch.multiple(
            herald.Poster, posting_loop=AsyncMock(side_effect=idle.wait),
            prune_loop=AsyncMock(side_effect=idle.wait), mute_review_loop=AsyncMock(side_effect=idle.wait),
        ):
            self.assertTrue(await self.manager.start(self.row, client=replacement))
            await self._event(replacement.watching)
            self.assertTrue(self.manager.poster(self.account_id).online)
            self.assertFalse(self.client.is_connected())
            await asyncio.wait_for(self.manager.stop(self.account_id), 2)
        replacement.disconnect.assert_awaited_once()
        self.assertFalse(replacement.is_connected())
        self.assertNotIn(self.account_id, self.manager._stopping)

    async def test_logout_runs_before_watcher_is_disconnected(self):
        await asyncio.wait_for(self.manager.stop(self.account_id, logout=True), 2)
        self.client.log_out.assert_awaited_once()
        self._assert_closed()

    async def test_failed_disconnect_retains_ownership_until_retry(self):
        self.client.disconnect.side_effect = OSError("test disconnect failed")
        with self.assertLogs("herald", level="ERROR"):
            with self.assertRaisesRegex(RuntimeError, "could not disconnect"):
                await asyncio.wait_for(self.manager.stop(self.account_id), 2)
        self.assertTrue(self.client.is_connected())
        self.assertIs(self.manager.poster(self.account_id), self.poster)
        self.assertFalse(self.poster.online)
        self.assertNotIn(self.account_id, self.manager._stopping)
        self.assertFalse(await self.manager.start(self.row))
        self.client.disconnect.side_effect = self.client._disconnect
        self.client.disconnect.reset_mock()
        await asyncio.wait_for(self.manager.stop(self.account_id), 2)
        self._assert_closed()


if __name__ == "__main__":
    unittest.main()
