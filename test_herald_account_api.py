import os
import unittest
from unittest.mock import patch, Mock, AsyncMock

import herald as h


class AccountAPITests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        env = patch.dict(os.environ, {
            "TG_API_ID": "10", "TG_API_HASH": "a"*32,
            "TG_PRIMARY_API_ID": "20", "TG_PRIMARY_API_HASH": "b"*32,
            "TG_PHONE_49123_API_ID": "30", "TG_PHONE_49123_API_HASH": "c"*32,
        }, clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.cfg = h.Config()

    def test_primary(self):
        self.assertEqual(h.account_api(self.cfg, primary=True), (20, "b"*32))

    def test_missing_and_invalid_never_fall_back(self):
        for phone in ("", "+49888"):
            with self.assertRaises(h.LoginError):
                h.account_api(self.cfg, phone)
        os.environ["TG_PHONE_49123_API_HASH"] = "private-invalid"
        with self.assertRaises(h.LoginError) as error:
            h.account_api(self.cfg, "49123")
        self.assertNotIn("private-invalid", str(error.exception))

    def test_duplicate_credentials(self):
        for key, value in [("ID", "20"), ("HASH", "b"*32), ("ID", "10"), ("HASH", "a"*32)]:
            with patch.dict(os.environ, {"TG_PHONE_49123_API_"+key: value}):
                with self.assertRaises(h.LoginError):
                    h.account_api(self.cfg, "49123")

    async def test_login_and_restart(self):
        store = h.Store(":memory:")
        self.addCleanup(store.close)
        await store.ensure_first_account("primary")
        manager = h.Accounts(store, self.cfg, h.Settings(store, self.cfg))
        manager._new_session = Mock(return_value="secondary")
        manager._start_account = AsyncMock(return_value=True)
        with patch.object(h, "TelegramClient", return_value=AsyncMock()) as client:
            await manager._open_login(5, "+49 123")
            aid = await store.add_account("secondary", phone="49123")
            for key in (aid, 1):
                await manager.start(await store.account(key))
            self.assertEqual([x.args for x in client.call_args_list], [
                ("secondary", 30, "c"*32), ("secondary", 30, "c"*32),
                ("primary", 20, "b"*32)])
