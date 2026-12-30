"""Acceptance tests for the proxy of each account. Nothing here leaves this machine."""
import asyncio
import json
import os
import socket
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock, patch

from telethon.network.connection.connection import Connection
from telethon.tl.types import User

import herald as h
from test_herald_lifecycle import ControlledClient
from test_herald_spec import ADMIN, SpecCase, run_loop

SECRET = "p@ss-word"


def key(n):
    return f"socks5://127.0.0.1:{n}"


class ProxyCase(SpecCase):
    env = {"PROXY_ENABLED": "1"}

    async def asyncSetUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        await super().asyncSetUp()
        os.environ.pop("PROXY_SHARE_MAX", None)
        self.cfg.proxy_share_max = h.Config().proxy_share_max
        self.cfg.proxy_pool_file = str(self.folder / "proxies.json")
        self.cfg.api_id, self.cfg.api_hash = 10, "a" * 32
        self.mgr.posters.clear()  # these tests connect accounts themselves
        self.dead, self.bad_routes, self.clients = set(), set(), []
        self.addAsyncCleanup(self.mgr.stop_all)
        for patcher in (
            patch.object(h, "TelegramClient", side_effect=self.connect),
            patch.object(h, "check_proxy", self.check),
            # the fake clients list no dialogs, and a sync at start would drop the group
            patch.object(h.Poster, "dialog_sync_loop", lambda poster: asyncio.Event().wait()),
            patch.object(h, "proxy_exit_ip", AsyncMock(return_value="203.0.113.7")),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.users = {}
        self.mgr._new_session = Mock(side_effect=lambda: str(self.folder / f"new{len(self.clients)}"))
        self.aid = await self.account("one", 10)
        await self.store.ex("UPDATE accounts SET removed_at='x' WHERE id=?", (self.account_id,))
        await self.store.ex("UPDATE groups SET account_id=?", (self.aid,))

    async def account(self, name, user_id):
        session = str(self.folder / name)
        h._session_file(session).touch()
        self.users[session] = user_id
        return await self.store.add_account(session, user_id=user_id, warm_start=None)

    def pool(self, *ports):
        Path(self.cfg.proxy_pool_file).write_text(
            json.dumps([f"socks5://user:p%40ss-word@127.0.0.1:{port}" for port in ports]))

    async def check(self, entry):
        return entry.port not in self.dead

    def connect(self, session, api_id, api_hash, *, proxy=None, **kwargs):
        self.assertFalse(any(c.connected and c.name == session for c in self.clients), "two clients on one session")
        client = ControlledClient()
        client.name, client.proxy, client.session = session, proxy, NS(auth_key=object())
        port = proxy["port"] if proxy else None
        client.get_me = AsyncMock(return_value=User(id=99 if port in self.bad_routes else self.users.get(session)))
        client.send_message = AsyncMock(return_value=NS(id=900))
        client.connect = AsyncMock()
        self.clients.append(client)
        return client

    async def start(self, account_id=None):
        return await self.mgr.start(await self.store.account(account_id or self.aid))

    def route(self, account_id=None):
        client = self.mgr.poster(account_id or self.aid).client
        return client.proxy["port"] if client.proxy else None

    async def row(self, account_id=None):
        return await self.store.account_proxy(account_id or self.aid)

    async def proxy_fails(self, *, first_failure_age=None):
        if first_failure_age is not None:
            await self.store.set_proxy_info(self.aid, failing_since=time.time() - first_failure_age)
        self.assertFalse(await self.mgr.check_account_proxy(self.aid))


class AssignmentTests(ProxyCase):
    async def test_each_account_connects_through_its_own_proxy(self):
        self.cfg.proxy_share_max = 1
        second = await self.account("two", 20)
        self.pool(1001, 1002)
        self.assertTrue(await self.start())
        self.assertTrue(await self.start(second))
        self.assertEqual([self.route(), self.route(second)], [1001, 1002])
        self.assertEqual(self.clients[0].proxy, {
            "proxy_type": "socks5", "addr": "127.0.0.1", "port": 1001, "rdns": True,
            "username": "user", "password": SECRET})
        self.assertEqual(Connection._parse_proxy(**self.clients[0].proxy)[1:],
                         ("127.0.0.1", 1001, "user", SECRET, True))
        row = await self.row()
        self.assertEqual((row["proxy_url"], row["enabled"], row["state"]), (key(1001), 1, "ok"))
        await self.mgr.reconnect(self.aid)
        self.assertEqual(self.route(), 1001)

    async def test_a_dead_proxy_is_not_assigned(self):
        self.pool(1001, 1002)
        self.dead = {1001}
        await self.start()
        self.assertEqual(self.route(), 1002)

    async def test_no_ads_without_a_proxy_while_one_is_free(self):
        self.pool(1001)
        self.dead = {1001}
        await self.start()
        poster = self.mgr.poster(self.aid)
        self.assertIsNone(self.route())
        ok, reason = await poster.post_once(await self.group(), await self.ad())
        self.assertFalse(ok)
        self.assertIn("هنوز پروکسی ندارد", reason)
        poster.client.send_message.assert_not_awaited()
        self.assertEqual(poster.reply_guard(), "")  # answers go on
        self.dead.clear()
        await self.mgr.proxy_round()
        self.assertEqual(self.route(), 1001)
        poster = self.mgr.poster(self.aid)
        self.assertEqual(await poster.post_once(await self.group(), await self.ad()), (True, ""))

    async def test_missing_or_empty_pool_stops_ads_and_is_reported(self):
        h.log.disabled = False
        for content in (None, "[]", "{", '{"a": 1}', '["http://x:1", 5, "socks5://user:p@ss-word"]'):
            with self.subTest(content):
                if content is not None:
                    Path(self.cfg.proxy_pool_file).write_text(content)
                self.mgr._pool_problem = ""
                with self.assertLogs("herald", "WARNING") as logs:
                    await self.start()
                    await self.mgr.refresh_proxy_blocks()
                self.assertEqual(len(logs.output), 1)
                self.assertNotIn("ss-word", logs.output[0])
                self.assertEqual(self.mgr.poster(self.aid).advertise_guard(), h.PROXY_POOL_EMPTY)
                for view in (await self.panel.v_home(), await self.panel.v_accounts(),
                             await self.panel.v_account(self.aid)):
                    self.assertIn(h.PROXY_POOL_EMPTY, view.text)

    async def test_more_accounts_than_proxies(self):
        self.cfg.proxy_share_max = 1
        second = await self.account("two", 20)
        self.pool(1001)
        await self.start()
        await self.start(second)
        self.assertIsNone(self.route(second))
        self.assertIn("هنوز پروکسی ندارد", self.mgr.poster(second).advertise_guard())  # never direct for ads
        await self.mgr.remove(self.aid)
        self.assertIn("هنوز پروکسی ندارد", self.mgr.poster(second).advertise_guard())
        await self.mgr.proxy_round()
        self.assertEqual(self.route(second), 1001)

    async def test_disabled_layer(self):
        self.cfg.proxy_enabled = False
        self.pool(1001)
        await self.start()
        self.assertIsNone(self.route())
        self.assertIsNone(await self.row())
        self.assertEqual(self.mgr.poster(self.aid).advertise_guard(), "")
        self.assertEqual(await self.mgr.change_account_proxy(self.aid, "new"), "unavailable")
        await asyncio.wait_for(self.mgr.proxy_loop(), 1)

    async def test_proxy_that_left_the_pool_is_replaced(self):
        self.pool(1001)
        await self.start()
        self.pool(1002)
        await self.mgr.proxy_round()
        self.assertEqual((self.route(), (await self.row())["proxy_url"]), (1002, key(1002)))

    async def test_new_login_keeps_the_proxy_it_used(self):
        self.pool(1001, 1002)
        await self.start()
        flow = await self.mgr._open_login(ADMIN, "+12025550123")
        self.assertEqual(flow.client.proxy["port"], 1001)
        self.assertEqual([entry.port for entry in await self.mgr._free_proxies()], [1002])
        self.assertNotEqual(flow.fingerprint["device_model"], (await self.store.account(self.aid))["device_model"])
        flow.client.get_me = AsyncMock(return_value=User(id=30))
        new = await self.mgr._login_finish(ADMIN)
        self.assertEqual((await self.row(new))["proxy_url"], key(1001))
        self.assertEqual((self.route(new), self.mgr.poster(new).proxy_block), (1001, ""))
        self.assertEqual(await self.store.ensure_fingerprint(new), flow.fingerprint)
        self.assertEqual(self.mgr._proxy_reserved, {})

    async def test_two_accounts_share_a_proxy_and_exit_ip_but_a_third_cannot(self):
        self.assertEqual(self.cfg.proxy_share_max, 2)
        second = await self.account("two", 20)
        third = await self.account("three", 30)
        self.pool(1001)
        for account_id in (self.aid, second):
            self.assertTrue(await self.start(account_id))
            self.assertEqual(self.route(account_id), 1001)
            self.assertTrue(await self.mgr.check_account_proxy(account_id))
            self.assertEqual((await self.store.proxy_info(account_id))["ip"], "203.0.113.7")
        self.assertIsNone(await self.mgr._reserve_proxy())
        self.pool(1001, 1002)
        self.assertTrue(await self.start(third))
        self.assertEqual(self.route(third), 1002)
        self.assertFalse(await self.mgr.check_account_proxy(third))
        self.assertEqual((await self.row(third))["fail_count"], 1)
        self.assertEqual((await self.store.proxy_info(third))["ip"], "")
        self.assertTrue(await self.mgr.check_account_proxy(second))
        await self.store.disable_account(second, removed_at=h.utcnow())
        self.assertTrue(await self.mgr.check_account_proxy(third))

    async def test_share_max_three_allows_three_accounts_on_one_proxy_and_ip(self):
        self.cfg.proxy_share_max = 3
        self.pool(1001)
        for account_id in (self.aid, await self.account("two", 20), await self.account("three", 30)):
            self.assertTrue(await self.start(account_id))
            self.assertEqual(self.route(account_id), 1001)
            self.assertTrue(await self.mgr.check_account_proxy(account_id))
        self.assertIsNone(await self.mgr._reserve_proxy())

    async def test_concurrent_reservations_release_only_their_own_slots(self):
        self.pool(1001)
        second_started = asyncio.Event()
        release = asyncio.Event()

        async def check(entry):
            if self.mgr._proxy_reserved[entry.key] == 1:
                await second_started.wait()
                return False
            second_started.set()
            await release.wait()
            return True

        with patch.object(h, "check_proxy", check):
            first = asyncio.create_task(self.mgr._reserve_proxy())
            second = asyncio.create_task(self.mgr._reserve_proxy())
            try:
                await asyncio.wait_for(second_started.wait(), 1)
                self.assertIsNone(await first)
                self.assertEqual(self.mgr._proxy_reserved, {key(1001): 1})
            finally:
                release.set()
                entry = await second
        self.assertEqual(self.mgr._proxy_reserved, {key(1001): 1})
        self.mgr._unreserve(entry)
        self.assertEqual(self.mgr._proxy_reserved, {})

    async def test_cancelled_login_frees_the_proxy(self):
        self.pool(1001)
        await self.mgr._open_login(ADMIN, "+12025550123")
        await self.mgr.login_cancel(ADMIN)
        self.assertEqual([e.port for e in await self.mgr._free_proxies()], [1001])

    async def test_posting_loop_waits_for_the_proxy(self):
        poster = h.Poster(self.client, self.store, self.cfg, self.st, self.aid)
        poster.proxy_block = h.PROXY_POOL_EMPTY
        poster.post_once = AsyncMock()
        await self.ad()
        with patch.object(self.st, "in_quiet_hours", return_value=False):
            self.assertEqual(await run_loop(poster.posting_loop(), 2), [60, 60])
        poster.post_once.assert_not_awaited()


class LoginDeadlineTests(ProxyCase):
    async def test_an_expired_login_returns_its_proxy(self):
        self.pool(1001)
        flow = await self.mgr._open_login(ADMIN, "+12025550123")
        self.assertEqual(self.mgr._proxy_reserved, {key(1001): 1})
        self.panel._waiting[(ADMIN, ADMIN)] = ("acc_code", time.monotonic() + 0.1, 100)
        self.panel._watch_login((ADMIN, ADMIN))
        await asyncio.sleep(0.02)
        # an answer in time moves the deadline
        self.panel._waiting[(ADMIN, ADMIN)] = ("acc_pass", time.monotonic() + 0.2, 100)
        await asyncio.sleep(0.12)
        self.assertIs(self.mgr.logins.get(ADMIN), flow)
        await asyncio.wait_for(flow.expiry, 5)
        self.assertEqual((self.mgr.logins, self.mgr._proxy_reserved, self.panel._waiting), ({}, {}, {}))

    async def test_the_code_prompt_starts_the_deadline(self):
        self.pool(1001)
        self.prompt("acc_phone")

        async def take(m):
            await self.mgr._open_login(ADMIN, "+12025550123")
            return h.View("code"), "acc_code"
        message = NS(chat=NS(id=ADMIN), from_user=NS(id=ADMIN), answer=AsyncMock(return_value=NS(message_id=101)))
        with patch.object(self.panel, "_take_phone", take), patch.object(self.panel, "INPUT_TTL", 0.1):
            await self.panel.on_input(message)
            await asyncio.wait_for(self.mgr.logins[ADMIN].expiry, 5)
        self.assertEqual(self.mgr._proxy_reserved, {})


class HealthTests(ProxyCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.pool(1001, 1002)
        await self.start()
        self.dead = {1001}

    async def test_three_failures_ban_and_switch(self):
        for count in (1, 2):
            await self.proxy_fails()
            self.assertEqual(((await self.row())["state"], (await self.row())["fail_count"]), ("ok", count))
        await self.proxy_fails()
        row = await self.row()
        self.assertEqual((row["proxy_url"], row["state"]), (key(1002), "ok"))
        self.assertEqual(self.route(), 1002)
        self.assertIn(key(1001), await self.store.proxy_bans())
        switches = await self.store.proxy_switches(self.aid)
        self.assertEqual((switches[0]["old_proxy"], switches[0]["new_proxy"], switches[0]["reason"]),
                         (key(1001), key(1002), "failover"))
        poster = self.mgr.poster(self.aid)
        self.assertEqual((poster.proxy_block, poster.advertise_guard()), ("", ""))
        self.mgr.notify.assert_awaited_once()

    async def test_a_success_starts_the_count_again(self):
        await self.proxy_fails()
        await self.proxy_fails()
        self.dead.clear()
        self.assertTrue(await self.mgr.check_account_proxy(self.aid))
        self.dead = {1001}
        await self.proxy_fails()
        await self.proxy_fails()
        row = await self.row()
        self.assertEqual((row["state"], row["fail_count"], row["ok_count"]), ("ok", 2, 0))

    async def test_same_exit_ip_is_not_accepted(self):
        self.cfg.proxy_share_max = 1
        self.dead.clear()
        second = await self.account("two", 20)
        await self.store.assign_account_proxy(second, key(1002))
        await self.store.set_proxy_info(second, ip="203.0.113.7")
        await self.mgr.check_account_proxy(self.aid)
        self.assertEqual((await self.row())["fail_count"], 1)

    async def test_an_unknown_exit_ip_is_no_failure(self):
        self.dead.clear()
        await self.store.set_proxy_info(self.aid, ip="203.0.113.1")
        with patch.object(h, "proxy_exit_ip", AsyncMock(return_value="")):
            for _ in range(self.cfg.proxy_fail_threshold + 1):
                self.assertTrue(await self.mgr.check_account_proxy(self.aid))
        row = await self.row()
        self.assertEqual((row["proxy_url"], row["state"], row["fail_count"]), (key(1001), "ok", 0))
        self.assertEqual((await self.store.proxy_info(self.aid))["ip"], "203.0.113.1")
        self.assertEqual((await self.store.proxy_bans(), len(self.clients)), ({}, 1))

    async def test_a_missing_pool_file_is_no_result(self):
        self.mgr._replace_port_from_source = AsyncMock(return_value=False)
        for content in (None, "{"):
            path = Path(self.cfg.proxy_pool_file)
            path.unlink() if content is None else path.write_text(content)
            for _ in range(self.cfg.proxy_fail_threshold + 1):
                self.assertIsNone(await self.mgr.check_account_proxy(self.aid))
        row = await self.row()
        self.assertEqual((row["proxy_url"], row["fail_count"], row["last_fail"]), (key(1001), 0, None))
        self.assertEqual((await self.store.proxy_bans(), len(self.clients)), ({}, 1))
        self.mgr._replace_port_from_source.assert_not_awaited()
        self.assertIn(h.PROXY_POOL_EMPTY, (await self.panel.r_acc_proxy(None, [str(self.aid), "test"])).toast)

    async def test_the_first_owner_of_an_exit_ip_stays_valid(self):
        self.cfg.proxy_share_max = 1
        self.dead.clear()
        second = await self.account("two", 20)
        await self.start(second)
        self.assertTrue(await self.mgr.check_account_proxy(self.aid))
        self.assertFalse(await self.mgr.check_account_proxy(second))
        self.assertEqual((await self.store.proxy_info(second))["ip"], "")
        self.assertTrue(await self.mgr.check_account_proxy(self.aid))
        self.assertEqual([(await self.row(a))["fail_count"] for a in (self.aid, second)], [0, 1])

    async def test_a_shared_ip_saved_earlier_gets_one_owner(self):
        self.cfg.proxy_share_max = 1
        self.dead.clear()
        second = await self.account("two", 20)
        await self.start(second)
        for account_id in (self.aid, second):
            await self.store.set_proxy_info(account_id, ip="203.0.113.7")
        self.assertFalse(await self.mgr.check_account_proxy(second))
        self.assertTrue(await self.mgr.check_account_proxy(self.aid))

    async def test_a_manual_test_changes_no_state(self):
        await self.proxy_fails()
        await self.proxy_fails()
        for _ in range(4):
            self.assertFalse(await self.mgr.check_account_proxy(self.aid, manual=True))
        row = await self.row()
        self.assertEqual((row["proxy_url"], row["state"], row["fail_count"], row["ok_count"]), (key(1001), "ok", 2, 0))
        self.assertEqual((await self.store.proxy_bans(), len(self.clients)), ({}, 1))
        self.dead.clear()
        self.assertTrue(await self.mgr.check_account_proxy(self.aid, manual=True))
        row = await self.row()
        self.assertEqual((row["fail_count"], row["ok_count"]), (2, 0))
        self.assertTrue(row["last_ok"])
        self.assertEqual((await self.store.proxy_info(self.aid))["ip"], "203.0.113.7")

    async def test_a_direct_account_does_not_return_through_a_manual_test(self):
        await self.make_direct()
        self.dead.clear()
        for _ in range(3):
            self.assertTrue(await self.mgr.check_account_proxy(self.aid, manual=True))
        self.assertEqual((self.route(), (await self.row())["state"]), (None, "degraded"))

    async def test_a_direct_account_moves_to_a_proxy_that_became_free(self):
        await self.make_direct()
        await self.mgr.proxy_round()
        self.assertIsNone(self.route())
        self.pool(1001, 1002)
        await self.mgr.proxy_round()
        self.assertEqual((self.route(), (await self.row())["proxy_url"]), (1002, key(1002)))
        info = await self.store.proxy_info(self.aid)
        self.assertEqual((info["direct"], info["ip"]), (False, "203.0.113.7"))
        switch = (await self.store.proxy_switches(self.aid))[0]
        self.assertEqual((switch["old_proxy"], switch["new_proxy"], switch["reason"]),
                         (key(1001), key(1002), "failover"))

    async def test_a_direct_account_refuses_a_shared_ip_and_keeps_its_deadline(self):
        self.cfg.proxy_share_max = 1
        await self.make_direct()
        second = await self.account("two", 20)
        await self.store.set_proxy_info(second, ip="203.0.113.7")
        await self.store.set_proxy_info(self.aid, direct_since=12345.0)
        self.pool(1001, 1002)
        await self.mgr.proxy_round()
        info = await self.store.proxy_info(self.aid)
        self.assertEqual((self.route(), info["direct"], info["direct_since"]), (None, True, 12345.0))
        self.assertIn(key(1002), await self.store.proxy_bans())
        self.assertEqual(await self.store.proxy_switches(self.aid), [])

    async def test_failover_skips_candidates_that_cannot_connect(self):
        self.pool(1001, 1002, 1003, 1004)
        self.bad_routes = {1002, 1003}
        for _ in range(3):
            await self.proxy_fails()
        self.assertEqual((self.route(), (await self.row())["proxy_url"]), (1004, key(1004)))
        self.assertEqual(set(await self.store.proxy_bans()), {key(1001), key(1002), key(1003)})

    async def test_failover_stops_after_three_candidates(self):
        self.pool(*range(1001, 1007))
        self.bad_routes = set(range(1002, 1007))
        self.assertFalse(await self.mgr._failover_to_next_proxy(self.aid, key(1001), ""))
        self.assertEqual(set(await self.store.proxy_bans()), {key(1002), key(1003), key(1004)})

    async def test_failover_stops_when_no_change_is_possible(self):
        for result in ("busy", "none_free", "unavailable"):
            with self.subTest(result), patch.object(
                    self.mgr, "change_account_proxy", AsyncMock(return_value=result)) as change:
                self.assertFalse(await self.mgr._failover_to_next_proxy(self.aid, key(1001), ""))
                change.assert_awaited_once()
        self.assertEqual(await self.store.proxy_bans(), {})

    async def test_failover_keeps_a_working_proxy_with_an_unknown_ip(self):
        self.pool(1001, 1002, 1003)
        with patch.object(h, "proxy_exit_ip", AsyncMock(side_effect=["", "203.0.113.9"])):
            self.assertTrue(await self.mgr._failover_to_next_proxy(self.aid, key(1001), ""))
        self.assertEqual((self.route(), await self.store.proxy_bans()), (1002, {}))

    async def test_failover_uses_a_proxy_with_one_occupant(self):
        second = await self.account("two", 20)
        self.assertTrue(await self.start(second))
        self.assertEqual(self.route(second), 1002)
        self.assertTrue(await self.mgr.check_account_proxy(second))
        self.assertTrue(await self.mgr._failover_to_next_proxy(self.aid, key(1001), "203.0.113.1"))
        self.assertEqual(self.route(), 1002)
        self.assertEqual((await self.store.proxy_info(self.aid))["ip"], "203.0.113.7")
        self.assertEqual(await self.store.proxy_bans(), {})

    async def test_the_second_attempt_uses_the_saved_row(self):
        self.cfg.proxy_share_max = 1
        second = await self.account("two", 20)
        await self.store.set_proxy_info(second, ip="203.0.113.7")  # so 1002 is refused
        self.cfg.proxy_subscription_url = "https://sub.example/x"
        self.mgr.source_round = AsyncMock()
        self.mgr._replace_port_from_source = AsyncMock(return_value=False)
        for _ in range(3):
            await self.proxy_fails()
        self.assertEqual([c.args[1]["proxy_url"] for c in self.mgr._replace_port_from_source.await_args_list],
                         [key(1001), key(1002)])
        self.assertIsNone(self.route())

    async def make_direct(self):
        self.pool(1001, 1009)  # 1009 answers, so the host is up, but it is taken: nothing free to switch to
        self.mgr._proxy_reserved[key(1009)] = self.cfg.proxy_share_max
        self.dead = {1001}
        for _ in range(3):
            await self.proxy_fails()
        self.assertIsNone(self.route())

    async def test_direct_only_when_no_proxy_is_free(self):
        await self.make_direct()
        row = await self.row()
        self.assertEqual((row["state"], self.route()), ("degraded", None))
        self.assertIn(key(1001), await self.store.proxy_bans())
        text = (await self.panel.v_account(self.aid)).text
        self.assertIn("🟠 قطع؛ اتصال موقتاً مستقیم", text)
        self.assertIn("🌐 پروکسی قطع", (await self.panel.v_home()).text)
        poster = self.mgr.poster(self.aid)
        self.assertEqual(poster.proxy_block, "")
        cap = self.st.get("posts_per_account")
        self.assertEqual(await poster.proxy_daily_cap(), max(1, (cap + 1) // 2))
        await self.store.set_proxy_info(self.aid, direct_since=time.time() - self.cfg.proxy_direct_max - 1)
        await self.mgr.refresh_proxy_blocks()
        self.assertIn("اتصال مستقیم موقت تمام شد", poster.advertise_guard())

    async def test_two_successes_return_to_the_proxy(self):
        await self.make_direct()
        self.dead.clear()
        await self.mgr.check_account_proxy(self.aid)
        self.assertEqual((self.route(), (await self.row())["state"]), (None, "degraded"))
        await self.mgr.check_account_proxy(self.aid)
        self.assertEqual((self.route(), (await self.row())["state"]), (1001, "ok"))
        self.assertEqual(self.mgr.poster(self.aid).advertise_guard(), "")

    async def test_recovery_before_threshold_keeps_the_connection(self):
        await self.proxy_fails()
        await self.proxy_fails()
        self.dead.clear()
        await self.mgr.check_account_proxy(self.aid)
        self.assertEqual(((await self.row())["state"], len(self.clients)), ("ok", 1))
        self.assertEqual(self.mgr.poster(self.aid).advertise_guard(), "")

    async def test_pool_file_that_was_missing_at_start(self):
        self.dead.clear()
        Path(self.cfg.proxy_pool_file).unlink()
        await self.mgr.reconnect(self.aid)
        self.assertIsNone(self.route())
        self.assertTrue(self.mgr.poster(self.aid).proxy_block)
        self.pool(1001)
        await self.mgr.proxy_round()
        self.assertEqual((self.route(), self.mgr.poster(self.aid).proxy_block), (1001, ""))


class ChangeTests(ProxyCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.pool(1001, 1002)
        await self.start()

    async def press(self, action):
        answer = AsyncMock()
        message = h.Message(self.bot, 200, h.TgChat.of(ADMIN), h.TgUser(ADMIN), text="")
        await self.panel.on_callback(
            h.CallbackQuery(f"h:aproxy:{self.aid}:{action}", h.TgUser(ADMIN), message, answer))
        return answer.await_args.args[0], self.bot.edit_message_text.await_args

    async def test_panel_section_and_buttons(self):
        toast, shown = await self.press("test")
        self.assertIn("✅", toast)
        for part in ("🟢 سالم", "<code>1001</code>", "203.0.113.7", "آخرین چک: ✅"):
            self.assertIn(part, shown.args[0])
        self.assertNotIn(SECRET, str(shown))
        self.assertNotIn("user", str(shown.args[0]))
        buttons = str(shown.kwargs["reply_markup"].inline_keyboard)
        for action in ("test", "new", "off"):
            self.assertIn(f"h:aproxy:{self.aid}:{action}", buttons)

        await self.press("new")
        self.assertEqual((self.route(), (await self.row())["proxy_url"]), (1002, key(1002)))
        _, shown = await self.press("off")
        self.assertIsNone(self.route())
        self.assertEqual(((await self.row())["state"], (await self.row())["enabled"]), ("off", 0))
        self.assertIn("خاموش", self.mgr.poster(self.aid).advertise_guard())
        self.assertIsNone(await self.mgr.check_account_proxy(self.aid))
        await self.press("on")
        self.assertEqual((self.route(), self.mgr.poster(self.aid).advertise_guard()), (1002, ""))

    async def test_rejected_proxy_is_not_saved(self):
        self.bad_routes = {1002}  # get_me answers with another user
        toast, _ = await self.press("new")
        self.assertIn("ثبت نشد", toast)
        self.assertEqual((self.route(), (await self.row())["proxy_url"]), (1001, key(1001)))
        self.assertTrue(self.mgr.poster(self.aid).online)
        self.assertEqual((self.mgr._proxy_reserved, self.mgr._api_changes), ({}, set()))

    async def test_nothing_free(self):
        self.pool(1001)
        self.assertEqual(await self.mgr.change_account_proxy(self.aid, "new"), "none_free")
        self.assertEqual(len(self.clients), 1)

    async def test_account_that_cannot_return_is_retried(self):
        self.bad_routes = {1001, 1002}
        self.assertEqual(await self.mgr.change_account_proxy(self.aid, "new"), "offline")
        self.assertIn(self.aid, self.mgr._tasks)

    async def test_change_waits_for_the_ad_being_sent(self):
        await self.blocked_change(lambda poster, ad, group: poster.post_once(group, ad))

    async def test_change_waits_for_the_answer_being_sent(self):
        self.lead["account_id"] = self.aid
        await self.blocked_change(lambda poster, ad, group: self.mgr.send_reply(self.lead, "سلام", "g"))

    async def blocked_change(self, send):
        entered, release = asyncio.Event(), asyncio.Event()

        async def slow(*args, **kwargs):
            entered.set()
            await release.wait()
            return NS(id=901)

        poster = self.mgr.poster(self.aid)
        poster._check_later = Mock()
        poster.client.send_message = AsyncMock(side_effect=slow)
        sending = asyncio.create_task(send(poster, await self.ad(), await self.group()))
        await asyncio.wait_for(entered.wait(), 5)
        with patch.object(self.mgr, "SEND_WAIT", 0.05):
            self.assertEqual(await self.mgr.change_account_proxy(self.aid, "new"), "busy")
        self.assertEqual((self.route(), poster.switching), (1001, False))
        change = asyncio.create_task(self.mgr.change_account_proxy(self.aid, "new"))
        await asyncio.sleep(0.1)
        self.assertTrue(poster.client.connected)
        self.assertEqual(poster.reply_guard(), h.PROXY_SWITCHING)
        release.set()
        self.assertIn(await asyncio.wait_for(sending, 5), ((True, ""), None))
        self.assertEqual(await asyncio.wait_for(change, 5), "saved")
        self.assertEqual(self.route(), 1002)
        self.assertEqual(poster.advertise_guard(), h.PROXY_SWITCHING)  # the replaced one stays silent


class ReplyAfterTypingTests(ProxyCase):
    async def test_an_answer_stops_when_the_account_stops_while_typing(self):
        self.pool(1001)
        await self.start()
        self.lead["account_id"] = self.aid
        poster = self.mgr.poster(self.aid)

        def pause():
            poster.enabled = False

        def limit():
            poster.limited_until = time.monotonic() + 100

        for mode in ("g", "p"):
            for change, reason in ((pause, h.ACCOUNT_REPLY_PAUSED), (limit, h.ACCOUNT_LIMITED)):
                with self.subTest(mode=mode, reason=reason):
                    poster.enabled, poster.limited_until = True, 0.0
                    with patch.object(self.mgr, "_resolve_sender", AsyncMock(return_value=5)), \
                            patch.object(poster, "_simulate_typing", AsyncMock(side_effect=lambda *_: change())):
                        self.assertEqual(await self.mgr.send_reply(self.lead, "سلام", mode), reason)
                    poster.client.send_message.assert_not_awaited()

    async def test_an_answer_being_typed_may_finish_before_a_proxy_change(self):
        self.pool(1001)
        await self.start()
        self.lead["account_id"] = self.aid
        poster = self.mgr.poster(self.aid)

        async def typing(*_):
            poster.switching = True
        with patch.object(poster, "_simulate_typing", typing):
            self.assertIsNone(await self.mgr.send_reply(self.lead, "سلام", "g"))


class ExitIpTests(SpecCase):
    entry = h.ProxyEntry("127.0.0.1", 1001)

    async def ask(self, *answers):
        """The result, and the hosts asked, when the services answer like this in turn."""
        hosts, replies = [], list(answers)

        async def connect(entry, host, port):
            hosts.append(host)
            if isinstance(replies[0], Exception):
                raise replies.pop(0)

        async def open_connection(**_):
            reader = asyncio.StreamReader()
            for part in replies.pop(0):
                reader.feed_data(part)
                await asyncio.sleep(0)
            reader.feed_eof()
            return reader, Mock(drain=AsyncMock())
        with patch.object(h.ProxyEntry, "connect", connect), \
                patch.object(h.asyncio, "open_connection", open_connection):
            return await h.proxy_exit_ip(self.entry), hosts

    HEAD = b"HTTP/1.1 200 OK\r\nX: y\r\n\r\n"

    async def test_the_first_service_is_enough(self):
        ip, hosts = await self.ask([self.HEAD, b"203.0.113.5\n"])
        self.assertEqual((ip, len(hosts)), ("203.0.113.5", 1))

    async def test_the_next_service_is_asked_after_an_error_or_a_bad_answer(self):
        # an IPv6 answer cannot be compared with the IPv4 address of the other services
        for bad in (OSError(), [self.HEAD, b"<html>"], [self.HEAD, b"2001:db8::1"]):
            with self.subTest(str(bad)):
                ip, hosts = await self.ask(bad, OSError(), [self.HEAD, b"203.0.113.5"])
                self.assertEqual((ip, len(set(hosts))), ("203.0.113.5", 3))

    async def test_no_service_answers(self):
        ip, hosts = await self.ask(OSError(), OSError(), OSError())
        self.assertEqual((ip, len(hosts)), ("", 3))


class PoolTests(SpecCase):
    env = {"DB_PATH": "/data/bot/herald.db"}

    def test_settings(self):
        names = ("interval", "threshold", "recover")

        def values():
            cfg = h.Config()
            return dict(zip(names, (cfg.proxy_health_interval, cfg.proxy_fail_threshold,
                                    cfg.proxy_recover_threshold)))
        for name in [n for n in os.environ if n.startswith("PROXY_")]:
            del os.environ[name]
        self.assertTrue(h.Config().proxy_enabled)
        self.assertEqual(h.Config().proxy_pool_file, "/data/bot/proxies.json")
        self.assertEqual(values(), {"interval": 300, "threshold": 3, "recover": 2})
        os.environ.update(PROXY_ENABLED="0", PROXY_POOL_FILE="/x.json", PROXY_HEALTH_INTERVAL="60",
                          PROXY_FAIL_THRESHOLD="4", PROXY_RECOVER_THRESHOLD="5")
        self.assertEqual((h.Config().proxy_enabled, h.Config().proxy_pool_file), (False, "/x.json"))
        self.assertEqual(values(), {"interval": 60, "threshold": 4, "recover": 5})

    def test_entries_do_not_show_the_password(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "p.json"
            path.write_text(json.dumps(["socks5://user:p%40ss-word@127.0.0.1:1001", "socks5://127.0.0.1:1001", "x"]))
            pool, problem = h.load_proxy_pool(str(path))
        self.assertEqual((list(pool), pool[key(1001)].password), ([key(1001)], SECRET))
        self.assertIn("2 ", problem)
        self.assertNotIn("user", repr(pool))
        self.assertNotIn(SECRET, repr(pool))


class SocksTests(SpecCase):
    """The real python-socks client against a small local SOCKS5 server."""

    async def serve(self, reader, writer):
        try:
            _, count = await reader.readexactly(2)
            await reader.readexactly(count)
            writer.write(b"\x05\x02")
            _, size = await reader.readexactly(2)
            user = await reader.readexactly(size)
            password = await reader.readexactly((await reader.readexactly(1))[0])
            accepted = (user, password) == (b"user", SECRET.encode())
            writer.write(b"\x01" + (b"\x00" if accepted else b"\x01"))
            if accepted:
                request = await reader.readexactly(10)
                self.requested.append((socket.inet_ntoa(request[4:8]), int.from_bytes(request[8:], "big")))
                writer.write(b"\x05" + bytes([self.reply]) + b"\x00\x01" + bytes(6))
            await writer.drain()
            await reader.read()
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            writer.close()

    async def test_check(self):
        self.requested, self.reply = [], 0
        server = await asyncio.start_server(self.serve, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        good = h.ProxyEntry("127.0.0.1", port, "user", SECRET)
        self.assertTrue(await h.check_proxy(good))
        self.assertEqual(self.requested, [("149.154.167.51", 443)])
        self.assertFalse(await h.check_proxy(h.ProxyEntry("127.0.0.1", port, "user", "wrong")))
        self.reply, self.requested = 5, []  # the proxy works but cannot reach Telegram
        self.assertFalse(await h.check_proxy(good))
        self.assertEqual(self.requested, list(h.PROXY_CHECK_TARGETS))
        server.close()
        self.assertFalse(await h.check_proxy(good))
