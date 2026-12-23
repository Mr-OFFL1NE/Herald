import asyncio
import gzip
import logging
import sqlite3
import tempfile
import time
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from telethon.errors import ApiIdInvalidError
from telethon.tl.types import InputPeerUser, User

import herald as h
from test_herald_lifecycle import ControlledClient


HASH = "b6" * 16
OTHER_HASH = "c7" * 16


class RoutingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.folder = Path(temp.name)
        self.store = h.Store(str(self.folder / "herald.db"))
        self.addCleanup(self.store.close)
        cfg = h.Config()
        cfg.admin_ids = [42]
        cfg.control_chat_id = 42
        st = h.Settings(self.store, cfg)
        await st.load()
        self.mgr = h.Accounts(self.store, cfg, st)
        self.client = AsyncMock()
        self.client.get_input_entity.return_value = InputPeerUser(123, 1)
        poster = h.Poster(self.client, self.store, cfg, st, 1)
        poster.online = True
        self.mgr.posters[1] = poster
        self.session = str(self.folder / "first")
        await self.store.ensure_first_account(self.session)
        await self.store.touch_dm(123, None, "Synthetic customer")
        await self.store.map_control_msg(99, 123, 1)
        self.bot = AsyncMock()
        self.control = h.Control(self.bot, self.store, cfg, self.mgr)
        self.panel = self.control.panel

    def prompt(self, kind, *, expired=False):
        self.panel._waiting[(42, 42)] = (kind, time.monotonic() + (-1 if expired else 60), 100)

    async def dispatch(self, text, *, author=42, reply=None):
        msg = h.Message(self.bot, 200, h.TgChat.of(author), h.TgUser(author), text=text, reply_to=reply)
        await self.control.feed_message(msg)

    async def test_standalone_hash_after_expiry_never_reaches_a_customer(self):
        self.prompt("accountapi:1", expired=True)
        await self.dispatch(HASH, reply=99)
        self.client.send_message.assert_not_awaited()
        self.bot.delete_message.assert_awaited_once_with(42, 200)

    async def test_labeled_multiline_credentials_after_expiry_never_reach_a_customer(self):
        self.prompt("accountapi:1", expired=True)
        await self.dispatch(f" API ID: 123\n API Hash: {HASH}  ", reply=99)
        self.client.send_message.assert_not_awaited()
        self.bot.delete_message.assert_awaited_once_with(42, 200)

    async def test_credential_pastes_never_enter_ads_panel_output_or_database_export(self):
        self.prompt("text")
        await self.dispatch(f"API ID: 123\nAPI Hash: {HASH}")
        await self.dispatch(f"/addtext مقدار معتبر برای فروش\nAPI Hash: {OTHER_HASH}")
        self.assertEqual(await self.store.texts(), [])
        self.assertFalse(any(HASH in str(call.args) or OTHER_HASH in str(call.args) for call in self.bot.send_message.await_args_list))

        h._save_api(self.session, (123, HASH))
        captured = []

        async def export(_, document, **kw):
            output = gzip.decompress(Path(document.path).read_bytes())
            captured.append(output)

        self.bot.send_document.side_effect = export
        await self.control.send_backup()
        self.assertEqual(len(captured), 1)
        self.assertNotIn(HASH.encode(), captured[0])
        self.assertNotIn(OTHER_HASH.encode(), captured[0])

    async def test_credential_like_dm_replies_are_intercepted_before_relay(self):
        for value in (f" 123 \n {HASH} ", HASH, f"API ID=123\nAPI Hash={HASH}",
                      f"12345678901:{HASH}", f"{HASH[:16]}\n{HASH[16:]}"):
            await self.dispatch(value, reply=99)
        self.client.send_message.assert_not_awaited()
        self.assertEqual(self.bot.delete_message.await_count, 5)

    async def test_sensitive_input_does_not_enter_ai_context(self):
        self.prompt("leadfacts")
        await self.dispatch(f"API_HASH = {HASH}")
        self.assertIsNone(await self.store.get("lead_ai_context"))
        self.bot.delete_message.assert_awaited_once_with(42, 200)

    async def test_cancelled_and_wrong_prompt_do_not_save_or_send(self):
        self.prompt("accountapi:1")
        await self.dispatch("/cancel")
        await self.dispatch(f"123 {HASH}", reply=100)
        self.prompt("accountapi:1")
        await self.dispatch(f"123 {HASH}", reply=99)
        self.assertFalse(h._api_file(self.session).exists())
        self.client.send_message.assert_not_awaited()
        self.assertIn((42, 42), self.panel._waiting)

    async def test_cancel_during_message_deletion_invalidates_the_pending_input(self):
        self.prompt("accountapi:1")
        delete_started, allow_delete = asyncio.Event(), asyncio.Event()

        async def delete(_chat, _message):
            delete_started.set()
            await allow_delete.wait()

        self.bot.delete_message.side_effect = delete
        pending = asyncio.create_task(self.dispatch(f"123 {HASH}", reply=100))
        try:
            await asyncio.wait_for(delete_started.wait(), 2)
            self.panel._waiting.pop((42, 42))
        finally:
            allow_delete.set()
            await pending
        self.assertFalse(h._api_file(self.session).exists())
        self.client.send_message.assert_not_awaited()

    async def test_unauthorized_user_never_enters_credential_workflow(self):
        await self.dispatch(f"123 {HASH}", author=43)
        self.assertFalse(h._api_file(self.session).exists())
        self.client.send_message.assert_not_awaited()
        self.bot.send_message.assert_not_awaited()

    async def test_delete_failure_keeps_a_credential_message_out_of_ads_and_responses(self):
        self.prompt("text")
        self.bot.delete_message.side_effect = OSError(HASH)
        await self.dispatch(f"API Hash: {HASH}")
        self.assertEqual(await self.store.texts(), [])
        self.assertFalse(any(HASH in str(call.args) for call in self.bot.send_message.await_args_list))

    async def test_ordinary_reply_and_numeric_ad_are_unchanged(self):
        await self.dispatch("برای ۳۰ روز ۲۰ گیگ می‌خوای؟", reply=99)
        self.client.send_message.assert_awaited_once_with(InputPeerUser(123, 1), "برای ۳۰ روز ۲۰ گیگ می‌خوای؟")
        self.prompt("text")
        ad = "30 GB for 30 days costs 150000 toman. Order code 123456."
        await self.dispatch(ad)
        self.assertEqual([row["body"] for row in await self.store.texts()], [ad])

    async def test_credentials_sent_to_a_managed_account_by_admin_are_not_recorded(self):
        await self.control.on_dm(SimpleNamespace(
            get_sender=AsyncMock(return_value=User(id=42)),
            message=SimpleNamespace(message=f"API Hash: {HASH}", id=201),
        ))
        self.assertFalse(await self.store.knows_user(42))
        self.bot.send_message.assert_not_awaited()


class ReplacementTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.first = str(Path(temp.name) / "first")
        self.other = str(Path(temp.name) / "other")
        for path in (self.first, self.other):
            h._session_file(path).write_bytes(b"synthetic authorized session")
        self.cfg = h.Config()
        self.cfg.api_id, self.cfg.api_hash = self.shared = (101, "a4" * 16)
        self.cfg.admin_ids = [42]
        self.cfg.control_chat_id = 42
        self.dedicated = (102, HASH)
        self.candidate = (103, OTHER_HASH)
        self.store = h.Store(":memory:")
        self.addCleanup(self.store.close)
        self.aid = await self.store.add_account(self.first, user_id=10)
        self.second = await self.store.add_account(self.other, user_id=20)
        self.st = h.Settings(self.store, self.cfg)
        await self.st.load()
        self.mgr = h.Accounts(self.store, self.cfg, self.st)
        self.addAsyncCleanup(self.mgr.stop_all)
        self.bot = AsyncMock()
        self.control = h.Control(self.bot, self.store, self.cfg, self.mgr)
        self.clients = []
        self.reject = set()
        self.wrong_user = set()
        self.unauthorized = set()
        self.hold = {}
        telegram = patch.object(h, "TelegramClient", side_effect=self.factory)
        self.addCleanup(telegram.stop)
        telegram.start()

    def factory(self, session, api_id, api_hash, **kwargs):
        # Reopening an existing SQLite session is allowed only after its old
        # client has disconnected, even if a candidate failed halfway through.
        self.assertFalse(any(old.is_connected() and name == session for name, _, old in self.clients))
        client = ControlledClient()
        client.session = SimpleNamespace(auth_key=object())
        self.clients.append((session, (api_id, api_hash), client))

        async def get_me():
            if api_id in self.hold:
                entered, release = self.hold[api_id]
                entered.set()
                await release.wait()
            if api_id in self.reject:
                raise ApiIdInvalidError(request=None)
            return User(id=99 if api_id in self.wrong_user else 10 if session == self.first else 20)
        client.get_me = get_me
        client.is_user_authorized = AsyncMock(return_value=api_id not in self.unauthorized)
        return client

    async def start(self, previous=None):
        if previous is not None:
            h._save_api(self.first, previous)
        for account in (self.aid, self.second):
            self.assertTrue(await self.mgr.start(await self.store.account(account)))
        self.other_client = self.mgr.poster(self.second).client

    async def apply(self, pair):
        if pair is None:
            callback = h.CallbackQuery("h:ashared:1:yes", h.TgUser(42),
                                       h.Message(self.bot, 100, h.TgChat.of(42)))
            return await self.control.panel.r_api_shared(callback, [str(self.aid), "yes"])
        message = h.Message(self.bot, 200, h.TgChat.of(42), h.TgUser(42), text=f"{pair[0]} {pair[1]}")
        view, done = await self.control.panel._take_account_api(message, str(self.aid))
        self.assertTrue(done)
        return view

    async def assert_restored(self, previous):
        self.assertEqual(h.account_api(self.cfg, self.first), previous or self.shared)
        self.assertEqual(h._api_file(self.first).exists(), previous is not None)
        self.assertTrue(self.mgr.poster(self.aid).online)
        self.assertEqual((await self.store.account(self.aid))["user_id"], 10)
        self.assertIs(self.mgr.poster(self.second).client, self.other_client)
        self.other_client.disconnect.assert_not_awaited()
        for path in (self.first, self.other):
            self.assertEqual(h._session_file(path).read_bytes(), b"synthetic authorized session")

    async def test_rejected_update_restores_shared_configuration(self):
        await self.start()
        self.reject.add(self.candidate[0])
        await self.apply(self.candidate)
        await self.assert_restored(None)

    async def test_rejected_update_preserves_exact_dedicated_file(self):
        await self.start(self.dedicated)
        sidecar = h._api_file(self.first)
        original = (f"  {self.dedicated[0]}\n{self.dedicated[1].upper()}  \n").encode()
        sidecar.write_bytes(original)
        self.reject.add(self.candidate[0])
        await self.apply(self.candidate)
        self.assertEqual(sidecar.read_bytes(), original)
        await self.assert_restored(self.dedicated)

    async def test_failed_reset_restores_dedicated_and_unauthorized_trial_never_relogs(self):
        await self.start(self.dedicated)
        self.unauthorized.add(self.shared[0])
        await self.apply(None)
        await self.assert_restored(self.dedicated)
        for _, _, client in self.clients:
            client.log_out.assert_not_awaited()

    async def test_trial_rejects_an_authorized_session_of_the_wrong_user(self):
        await self.start(self.dedicated)
        self.wrong_user.add(self.candidate[0])
        await self.apply(self.candidate)
        await self.assert_restored(self.dedicated)

    async def test_successful_update_is_private_and_survives_restart(self):
        await self.start()
        await self.apply(self.candidate)
        await self.assert_restored(self.candidate)
        self.assertEqual(h._api_file(self.first).stat().st_mode & 0o777, 0o600)
        await self.mgr.stop(self.aid)
        restarted = h.Accounts(self.store, self.cfg, self.st)
        self.addAsyncCleanup(restarted.stop_all)
        self.assertTrue(await restarted.start(await self.store.account(self.aid)))
        self.assertEqual(self.clients[-1][1], self.candidate)

    async def test_concurrent_updates_are_serialized_on_the_selected_account(self):
        await self.start()
        entered, release = asyncio.Event(), asyncio.Event()
        self.hold[self.dedicated[0]] = (entered, release)
        first = asyncio.create_task(self.apply(self.dedicated))
        self.addCleanup(first.cancel)
        await asyncio.wait_for(entered.wait(), 2)
        second = asyncio.create_task(self.apply(self.candidate))
        self.addCleanup(second.cancel)
        await asyncio.sleep(0)
        self.assertFalse(second.done())
        self.assertEqual(h.account_api(self.cfg, self.first), self.shared)
        release.set()
        await asyncio.wait_for(asyncio.gather(first, second), 3)
        await self.assert_restored(self.candidate)

    async def test_cancelled_update_restores_previous_credential_and_connection(self):
        await self.start()
        entered, release = asyncio.Event(), asyncio.Event()
        self.hold[self.candidate[0]] = (entered, release)
        task = asyncio.create_task(self.apply(self.candidate))
        self.addCleanup(task.cancel)
        await asyncio.wait_for(entered.wait(), 2)
        self.assertEqual(h.account_api(self.cfg, self.first), self.shared)
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(task, 3)
        await self.assert_restored(None)

    async def test_trial_timeout_restores_previous_connection_without_replacing_keys(self):
        await self.start(self.dedicated)
        self.mgr.API_RECONNECT_TIMEOUT = 0.1
        entered, release = asyncio.Event(), asyncio.Event()
        self.hold[self.candidate[0]] = (entered, release)
        await asyncio.wait_for(self.apply(self.candidate), 3)
        self.assertTrue(entered.is_set())
        await self.assert_restored(self.dedicated)

    async def test_service_shutdown_never_commits_credentials_while_trial_is_pending(self):
        await self.start(self.dedicated)
        entered, release = asyncio.Event(), asyncio.Event()
        self.hold[self.candidate[0]] = (entered, release)
        task = asyncio.create_task(self.apply(self.candidate))
        self.addCleanup(task.cancel)
        await asyncio.wait_for(entered.wait(), 2)
        await asyncio.wait_for(self.mgr.stop_all(), 3)
        await asyncio.wait_for(task, 3)
        self.assertEqual(h.account_api(self.cfg, self.first), self.dedicated)
        self.assertFalse(self.mgr.posters)

    async def test_credential_loader_rejects_public_files_and_symlinks(self):
        sidecar = h._api_file(self.first)
        h._save_api(self.first, self.dedicated)
        sidecar.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "Unsafe account API credential file"):
            h.account_api(self.cfg, self.first)
        moved = sidecar.with_name("synthetic-moving-target")
        sidecar.replace(moved)
        moved.chmod(0o600)
        sidecar.symlink_to(moved)
        with self.assertRaises(OSError):
            h.account_api(self.cfg, self.first)

    async def test_file_error_and_sensitive_transport_exception_do_not_leak(self):
        await self.start(self.dedicated)
        with patch.object(h, "_save_api", side_effect=OSError(OTHER_HASH)):
            with self.assertLogs("herald", level=logging.WARNING) as written:
                view = await self.apply(self.candidate)
        self.assertNotIn(OTHER_HASH, "\n".join(written.output))
        self.assertNotIn(OTHER_HASH, view.text)
        await self.assert_restored(self.dedicated)

        self.reject.add(self.candidate[0])
        with patch.object(ApiIdInvalidError, "__str__", return_value=OTHER_HASH):
            with self.assertLogs("herald", level=logging.WARNING) as written:
                view = await self.apply(self.candidate)
        self.assertNotIn(OTHER_HASH, "\n".join(written.output))
        self.assertNotIn(OTHER_HASH, view.text)
        self.assertNotIn(OTHER_HASH, str(self.bot.send_message.await_args_list))
        await self.assert_restored(self.dedicated)

    async def test_invalid_api_values_and_failed_message_deletion_never_connect(self):
        await self.start()
        for body in (f"0 {HASH}", f"2147483648 {HASH}", "103 invalid"):
            m = h.Message(self.bot, 200, h.TgChat.of(42), h.TgUser(42), text=body)
            _, done = await self.control.panel._take_account_api(m, str(self.aid))
            self.assertFalse(done)
        self.bot.delete_message.side_effect = OSError(HASH)
        await self.apply(self.candidate)
        self.assertEqual(len(self.clients), 2)
        await self.assert_restored(None)


if __name__ == "__main__":
    unittest.main()
