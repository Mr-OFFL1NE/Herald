"""Tests for the behavioural layer of item 11 added after the agent's partial work."""

import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, Mock, patch

import herald as h


class BehaviorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.env = patch.dict("os.environ", {}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        patcher = patch.object(h.log, "disabled", True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.cfg = h.Config()
        self.cfg.admin_ids, self.cfg.control_chat_id, self.cfg.paused = [1], 1, False
        self.store = h.Store(":memory:")
        self.addCleanup(self.store.close)
        self.st = h.Settings(self.store, self.cfg)
        await self.st.load()
        self.account_id = await self.store.add_account("sess", warm_start=None)
        self.client = AsyncMock()
        self.poster = h.Poster(self.client, self.store, self.cfg, self.st, self.account_id)
        self.poster.online = True

    async def test_fingerprint_is_stored_and_stable(self):
        first = await self.store.ensure_fingerprint(self.account_id)
        second = await self.store.ensure_fingerprint(self.account_id)
        self.assertEqual(first, second)
        self.assertTrue(first["device_model"] and first["system_version"] and first["app_version"] and first["lang_code"])
        row = await self.store.account(self.account_id)
        for key in ("device_model", "system_version", "app_version", "lang_code"):
            self.assertEqual(row[key], first[key])

    async def test_new_fingerprints_use_different_models_while_available(self):
        second_id = await self.store.add_account("second")
        with patch.object(h, "DEVICE_MODELS", ("Google Pixel 8", "Google Pixel 9")):
            first = await self.store.ensure_fingerprint(self.account_id)
            second = await self.store.ensure_fingerprint(second_id)
            self.assertNotEqual(first["device_model"], second["device_model"])
            self.assertIn(h.new_fingerprint(avoid=h.DEVICE_MODELS)["device_model"], h.DEVICE_MODELS)
            await self.store.disable_account(self.account_id, removed_at=h.utcnow())
            third_id = await self.store.add_account("third")
            self.assertEqual((await self.store.ensure_fingerprint(third_id))["device_model"], first["device_model"])

    def test_client_gets_the_fingerprint(self):
        cfg = self.cfg
        mgr = h.Accounts(self.store, cfg, self.st)
        fp = {"device_model": "Xiaomi M2101K6G", "system_version": "SDK 33", "app_version": "11.12.1 (5432)",
              "lang_code": "fa"}
        with patch.object(h, "TelegramClient") as client_cls:
            mgr._account_client("sess", (1, "hash"), None, fp)
        kwargs = client_cls.call_args.kwargs
        for key, value in fp.items():
            self.assertEqual(kwargs[key], value)

    async def test_schedule_offsets_are_stored_and_stable(self):
        first = await self.store.ensure_account_schedule(self.account_id)
        second = await self.store.ensure_account_schedule(self.account_id)
        self.assertEqual(first, second)
        self.assertGreaterEqual(first["quiet_shift_min"], -30)
        self.assertLessEqual(first["quiet_shift_min"], 30)
        self.assertGreaterEqual(first["start_shift_sec"], 0)
        self.assertLessEqual(first["start_shift_sec"], 600)

    def test_quiet_hours_can_be_shifted(self):
        with patch.object(self.st, "get", side_effect=lambda k: {"quiet_start": 23, "quiet_end": 7}[k]):
            fixed = datetime(2026, 1, 1, 18, 40, tzinfo=timezone.utc)  # local 22:10 with tz 3.5
            with patch.object(h, "datetime") as dt:
                dt.now.return_value = fixed
                self.assertFalse(self.st.in_quiet_hours())
                self.assertTrue(self.st.in_quiet_hours(shift_min=60))

    async def test_typing_waits_for_text_length(self):
        self.assertAlmostEqual(self.poster.typing_delay("کوتاه"), 0.4)
        self.assertAlmostEqual(self.poster.typing_delay("x" * 90), 5.0)
        self.assertAlmostEqual(self.poster.typing_delay("x" * 10000), 15.0)
        slept = []

        async def nap(delay):
            slept.append(delay)

        self.poster.typing_sleep = nap
        await self.poster._simulate_typing(123, "x" * 36)
        self.client.get_input_entity.assert_awaited_once_with(123)
        request = self.client.await_args.args[0]
        self.assertIsInstance(request, h.functions.messages.SetTypingRequest)
        self.assertIs(request.peer, self.client.get_input_entity.return_value)
        self.assertIsInstance(request.action, h.tl_types.SendMessageTypingAction)
        self.assertEqual(slept, [2.0])

    async def test_typing_uses_a_ready_peer(self):
        self.poster.typing_sleep = AsyncMock()
        peer = h.tl_types.InputPeerUser(5, 6)
        await self.poster._simulate_typing(peer, "سلام")
        self.client.get_input_entity.assert_not_awaited()
        self.assertIs(self.client.await_args.args[0].peer, peer)

    async def test_failed_typing_status_does_not_stop_the_message(self):
        self.client.side_effect = ConnectionError
        slept = []

        async def nap(delay):
            slept.append(delay)

        self.poster.typing_sleep = nap
        await self.poster._simulate_typing(123, "سلام")
        self.assertEqual(slept, [0.4])

    def test_varied_body_keeps_text_and_is_deterministic(self):
        body = "قیمت ویژه امروز برای اعضای کانال ما با تخفیف"
        seed = h.ad_variation_seed(1, -100, 7)
        varied = h.vary_ad_body(body, seed)
        self.assertEqual(varied.replace("\u00a0", " "), body)
        self.assertEqual(h.vary_ad_body(body, seed), varied)
        self.assertNotEqual(varied, body)

    def test_at_least_thirty_device_models_are_unique(self):
        self.assertGreaterEqual(len(h.DEVICE_MODELS), 30)
        self.assertEqual(len(set(h.DEVICE_MODELS)), len(h.DEVICE_MODELS))
        fp = h.new_fingerprint()
        self.assertIn(fp["device_model"], h.DEVICE_MODELS)

    def test_short_body_or_at_sign_spaces_stay_unchanged(self):
        self.assertEqual(h.vary_ad_body("کوتاه", 1), "کوتاه")
        body = "سلام @user عزیز، این متن برای تست کافی است"
        for seed in range(50):
            varied = h.vary_ad_body(body, seed)
            self.assertIn("@user", varied)
            self.assertEqual(varied.replace("\u00a0", " "), body)


if __name__ == "__main__":
    unittest.main()
