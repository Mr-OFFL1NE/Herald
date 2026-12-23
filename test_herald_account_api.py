import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

import herald as h


class AccountAPITests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.session = str(Path(tmp.name) / "first")
        self.other = str(Path(tmp.name) / "second")
        for session in (self.session, self.other):
            h._session_file(session).touch()
        self.cfg = h.Config()
        self.cfg.api_id, self.cfg.api_hash = self.shared = (10, "a"*32)
        self.cfg.admin_ids = {42}
        self.store = h.Store(":memory:")
        self.addCleanup(self.store.close)
        await self.store.ensure_first_account(self.session)
        await self.store.add_account(self.other)
        await self.store.update_account(1, user_id=10)
        st = h.Settings(self.store, self.cfg)
        await st.load()
        self.mgr = h.Accounts(self.store, self.cfg, st)
        self.restart = AsyncMock(return_value=True)
        self.stop = AsyncMock()
        self.mgr.stop = self.stop
        c = NS(cfg=self.cfg, store=self.store, mgr=self.mgr, st=st, bot=AsyncMock())
        c._admin_pm = lambda chat, user: h.Control._admin_pm(c, chat, user)
        c.limited_perms = lambda chat, user: h.Control.limited_perms(c, chat, user)
        self.panel = h.Panel(c)
        self.msg = NS(chat=NS(id=42, type="private"), from_user=NS(id=42),
                      message_id=100, text="20\n"+"b"*32, delete=AsyncMock(),
                      answer=AsyncMock(), reply_to_message=None)
        self.cq = NS(message=self.msg, from_user=self.msg.from_user)

    async def test_real_panel_prompt_and_revert(self):
        self.mgr.start = self.restart
        p = self.panel
        await p.r_input(self.cq, ["accountapi", "1"])
        self.assertTrue(p.is_awaited(self.msg))
        await p.on_input(self.msg)
        self.msg.delete.assert_awaited_once()
        self.assertNotIn("b"*32, str(self.msg.answer.await_args))
        self.assertIn("اختصاصی", self.msg.answer.await_args.args[0])
        self.assertEqual(h.account_api(self.cfg, self.session), (20, "b"*32))
        self.assertEqual(h._api_file(self.session).stat().st_mode & 0o777, 0o600)
        self.assertEqual(h.account_api(self.cfg, self.other), self.shared)
        self.stop.assert_awaited_once_with(1)
        self.assertEqual(self.restart.await_args.args[0]["id"], 1)
        self.restart.assert_awaited_once()
        await p.r_api_shared(self.cq, ["1"])
        self.assertTrue(h._api_file(self.session).exists())
        await p.r_api_shared(self.cq, ["1", "yes"])
        self.assertFalse(h._api_file(self.session).exists())
        self.assertEqual(h.account_api(self.cfg, self.session), self.shared)

    async def test_edit_and_invalid_input(self):
        self.mgr.start = self.restart
        for body in ["20 " + "c"*32, "21 " + "d"*32, "22", "0 "+"e"*32, "23 invalid"]:
            self.msg.text = body
            _, done = await self.panel._take_account_api(self.msg, "1")
            self.assertEqual(done, body.startswith(("20 ", "21 ")))
        self.assertEqual(h.account_api(self.cfg, self.session), (21, "d"*32))
        self.assertEqual(self.restart.await_count, 2)
        self.assertTrue(all(call.args[0]["id"] == 1 for call in self.restart.await_args_list))

    async def test_access_and_deletion_failure(self):
        self.msg.chat.type = "group"
        await self.panel._take_account_api(self.msg, "1")
        self.msg.chat.type = "private"
        self.msg.from_user.id = 43
        await self.panel._take_account_api(self.msg, "1")
        self.msg.from_user.id = 42
        self.msg.delete.side_effect = OSError()
        await self.panel._take_account_api(self.msg, "1")
        self.stop.assert_not_awaited()
        self.assertFalse(h._api_file(self.session).exists())

    async def test_client_selection_after_restart(self):
        h._save_api(self.other, (30, "f"*32))
        self.mgr._start_account = AsyncMock(return_value=True)
        with patch.object(h, "TelegramClient", return_value=AsyncMock()) as client:
            for key in (1, 2):
                await self.mgr.start(await self.store.account(key))
            self.assertEqual([x.args for x in client.call_args_list], [
                (self.session, *self.shared), (self.other, 30, "f"*32)])

    async def test_late_reply_is_never_forwarded(self):
        ctrl = h.Control(AsyncMock(), self.store, self.cfg, self.mgr)
        self.msg.reply_to_message = NS(message_id=7)
        await ctrl.feed_message(self.msg)
        self.msg.delete.assert_awaited_once()
        self.stop.assert_not_awaited()
        self.assertNotIn("b"*32, str(ctrl.bot.send_message.await_args))
