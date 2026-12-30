"""Applying a config on the proxy host, the time after it, and rejected candidates. Nothing here leaves this machine."""
import asyncio
import contextlib
import os
import threading
import time
import unittest
from unittest.mock import AsyncMock, Mock, patch

import herald as h
from test_herald_proxy import ProxyCase, key
from test_herald_proxy_source import link
from test_herald_spec import REAL_SLEEP, SpecCase


class SettingsTests(unittest.TestCase):
    NAMES = ("PROXY_APPLY_COOLDOWN", "PROXY_RESTART_GRACE")

    def test_defaults_and_values(self):
        with patch.dict(os.environ):
            for name in self.NAMES:
                os.environ.pop(name, None)
            cfg = h.Config()
            self.assertEqual((cfg.proxy_apply_cooldown, cfg.proxy_restart_grace), (300, 90))
            os.environ.update(dict(zip(self.NAMES, ("60", "0"))))
            cfg = h.Config()
            self.assertEqual((cfg.proxy_apply_cooldown, cfg.proxy_restart_grace), (60, 0))


class ApplyCase(ProxyCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.clock = 1000.0
        # only for herald: the event loop of the test needs the real clock
        clock = patch.object(h, "time", Mock(wraps=time, monotonic=lambda: self.clock))
        clock.start()
        self.addCleanup(clock.stop)
        self.pool(1001, 1002)
        await self.start()

    async def configs(self, *hosts):
        await self.store.save_proxy_configs(h.parse_subscription("\n".join(link(f"{x}.example") for x in hosts)))

    async def refill(self, account_id=None):
        account_id = account_id or self.aid
        return await self.mgr._replace_port_from_source(account_id, await self.row(account_id), "198.51.100.1")

    def exit_ips(self, *ips):
        return patch.object(h, "proxy_exit_ip", AsyncMock(side_effect=ips))


class LockTests(ApplyCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.running = self.most = 0
        self.ports = []
        self.entered, self.release = threading.Event(), threading.Event()
        self.addCleanup(self.release.set)

    def apply(self, port, url, cfg):
        self.running += 1
        self.most = max(self.most, self.running)
        self.ports.append(port)
        self.entered.set()
        self.release.wait(5)
        self.running -= 1
        return True

    async def test_two_switches_at_once_queue(self):
        self.cfg.proxy_share_max = 1
        second = await self.account("two", 20)
        await self.start(second)
        await self.configs("a", "b", "c")
        with patch.object(h, "apply_proxy_outbound", self.apply), self.exit_ips("198.51.100.2", "198.51.100.3"):
            both = asyncio.gather(self.refill(), self.refill(second))
            await asyncio.to_thread(self.entered.wait, 5)
            await asyncio.sleep(0.05)
            self.assertEqual(len(self.ports), 1)
            self.release.set()
            self.assertEqual(await both, [True, True])
        self.assertEqual((sorted(self.ports), self.most), ([1001, 1002], 1))

    async def test_a_cancelled_switch_keeps_the_lock_until_its_call_ends(self):
        with patch.object(h, "apply_proxy_outbound", self.apply):
            first = asyncio.create_task(self.mgr._apply_outbound(1001, "x"))
            await asyncio.to_thread(self.entered.wait, 5)
            first.cancel()
            await asyncio.gather(first, return_exceptions=True)
            second = asyncio.create_task(self.mgr._apply_outbound(1002, "y"))
            await asyncio.sleep(0.05)
            self.assertEqual(self.ports, [1001])
            self.release.set()
            self.assertTrue(await second)
        self.assertEqual((self.ports, self.most), ([1001, 1002], 1))


class BreakerTests(ApplyCase):
    async def test_a_failed_call_stops_the_next_ones_until_the_cooldown_ends(self):
        await self.configs("a")
        with patch.object(h, "apply_proxy_outbound", return_value=False) as applied:
            for clock, calls in ((1000, 1), (1000, 1), (1299, 1), (1300, 2)):
                self.clock = clock
                self.assertFalse(await self.refill())
                self.assertEqual(applied.call_count, calls, clock)
        self.assertEqual(await self.store.port_config_urls(), set())

    async def test_a_switch_waiting_behind_a_failed_call_makes_none(self):
        await self.configs("a", "b")
        with patch.object(h, "apply_proxy_outbound", return_value=False) as applied:
            self.assertEqual(await asyncio.gather(self.refill(), self.refill()), [False, False])
        applied.assert_called_once()

    async def test_an_error_of_the_call_counts_as_a_failure(self):
        await self.configs("a")
        with patch.object(h, "apply_proxy_outbound", side_effect=OSError) as applied:
            self.assertFalse(await self.refill())
            self.assertFalse(await self.refill())
        applied.assert_called_once()


class GraceTests(ApplyCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cfg.proxy_share_max = 1
        self.second = await self.account("two", 20)
        await self.start(self.second)
        await self.configs("a")
        with patch.object(h, "apply_proxy_outbound", return_value=True), self.exit_ips("198.51.100.2"):
            self.assertTrue(await self.refill(self.second))
        self.dead = {1001}

    async def state(self):
        row = await self.row()
        return row["proxy_url"], row["state"], row["fail_count"]

    async def test_failures_count_only_after_the_window(self):
        self.pool(1001, 1002, 1003)
        self.clock += 89
        for _ in range(4):
            await self.proxy_fails()
        self.assertEqual(await self.state(), (key(1001), "ok", 0))
        self.assertEqual((await self.store.proxy_info(self.aid))["failing_since"], 0)
        self.assertEqual(await self.store.proxy_bans(), {})
        self.clock += 1
        await self.proxy_fails()
        self.assertEqual(await self.state(), (key(1001), "ok", 1))

    async def test_the_failure_handler_is_protected_too(self):
        await self.store.update_account_proxy(self.aid, fail_count=2)
        await self.mgr._proxy_failed(await self.row())
        self.assertEqual(await self.state(), (key(1001), "ok", 2))
        self.assertEqual(await self.store.proxy_bans(), {})

    async def test_a_success_inside_the_window_counts(self):
        self.dead.clear()
        await self.store.update_account_proxy(self.aid, fail_count=2)
        self.assertTrue(await self.mgr.check_account_proxy(self.aid))
        self.assertEqual(await self.state(), (key(1001), "ok", 0))

    async def test_a_failed_call_opens_no_window(self):
        self.clock += 90
        await self.configs("b")
        with patch.object(h, "apply_proxy_outbound", return_value=False):
            self.assertFalse(await self.refill(self.second))
        await self.proxy_fails()
        self.assertEqual((await self.state())[2], 1)


class HostOutageTests(ApplyCase):
    """Every port dead at once is the tunnel or the proxy host, not the proxy of an account."""

    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cfg.proxy_share_max = 1
        self.second = await self.account("two", 20)
        await self.start(self.second)
        exit_ip = patch.object(h, "proxy_exit_ip", self.exit_ip)
        exit_ip.start()
        self.addCleanup(exit_ip.stop)
        self.dead = {1001, 1002}

    async def exit_ip(self, entry):
        return f"198.51.100.{entry.port - 1000}"

    async def rounds(self, count, step=61):
        for _ in range(count):
            await self.mgr.proxy_round()
            self.clock += step

    async def loop_delays(self, naps):
        """The delays proxy_loop itself asks for; the loops of the connected accounts sleep on."""
        delays, me = [], asyncio.current_task()

        async def nap(delay):
            if asyncio.current_task() is not me:
                await REAL_SLEEP(3600)
            delays.append(delay)
            if len(delays) >= naps:
                raise asyncio.CancelledError
        with patch.object(asyncio, "sleep", nap), contextlib.suppress(asyncio.CancelledError):
            await self.mgr.proxy_loop()
        return delays

    async def assert_untouched(self):
        self.assertEqual((self.route(), self.route(self.second)), (1001, 1002))
        for account_id, port in ((self.aid, 1001), (self.second, 1002)):
            row, info = await self.row(account_id), await self.store.proxy_info(account_id)
            self.assertEqual((row["proxy_url"], row["state"], info["direct"]), (key(port), "ok", False))
            self.assertEqual(await self.store.proxy_switches(account_id), [])
        self.assertEqual(await self.store.proxy_bans(), {})
        self.assertEqual(len(self.clients), 2)  # nobody reconnected

    async def test_an_outage_moves_and_bans_nobody(self):
        await self.configs("a")
        with patch.object(h, "apply_proxy_outbound", return_value=True) as applied:
            await self.rounds(8)
        applied.assert_not_called()
        self.assertGreaterEqual((await self.row())["fail_count"], self.cfg.proxy_fail_threshold)
        await self.assert_untouched()
        self.mgr.notify.assert_not_awaited()

    async def test_failures_do_not_count_while_the_outage_is_known(self):
        await self.store.update_account_proxy(self.aid, fail_count=2)
        await self.proxy_fails()
        self.assertEqual(self.mgr._proxy_host_outage_until, self.clock + 60)
        self.clock += 59
        await self.proxy_fails()
        self.assertFalse(await self.mgr.check_account_proxy(self.second))
        self.assertEqual([(await self.row(a))["fail_count"] for a in (self.aid, self.second)], [3, 0])
        await self.assert_untouched()

    async def test_only_the_dead_proxy_is_banned_when_another_port_answers(self):
        self.pool(1001, 1002, 1003)
        self.dead = {1001}
        for _ in range(3):
            await self.proxy_fails()
        self.assertEqual((self.route(), self.route(self.second)), (1003, 1002))
        self.assertEqual(set(await self.store.proxy_bans()), {key(1001)})
        self.assertEqual(self.mgr._proxy_host_outage_until, 0)

    async def test_no_port_left_to_compare_with_counts_as_an_outage(self):
        await self.store.ban_proxy(key(1002), time.time() + 3600)
        self.dead = {1001}
        for _ in range(3):
            await self.proxy_fails()
        row = await self.row()
        self.assertEqual((row["proxy_url"], row["state"], self.route()), (key(1001), "ok", 1001))
        self.assertEqual(set(await self.store.proxy_bans()), {key(1002)})

    async def test_a_rejected_exit_ip_is_no_outage(self):
        # the port itself answers, so the host is up even with nothing to compare with
        self.pool(1001)
        self.dead = set()
        await self.store.set_proxy_info(self.second, ip="198.51.100.1")
        for _ in range(3):
            await self.proxy_fails()
        self.assertEqual((await self.row())["state"], "degraded")
        self.assertIn(key(1001), await self.store.proxy_bans())

    async def test_a_tunnel_that_returns_during_the_comparison_bans_nobody(self):
        await self.store.update_account_proxy(self.aid, fail_count=2)

        async def check(entry):
            works = entry.port not in self.dead
            self.dead = set()  # back right after the first failure
            return works
        with patch.object(h, "check_proxy", check):
            await self.proxy_fails()
        await self.assert_untouched()

    async def test_the_loop_checks_every_30_seconds_until_the_ports_return(self):
        for account_id in (self.aid, self.second):
            await self.store.update_account_proxy(account_id, fail_count=2)
        real_round, rounds = self.mgr.proxy_round, []

        async def proxy_round():
            if len(rounds) == 3:
                self.dead = set()
            await real_round()
            rounds.append(self.mgr._proxy_host_outage_until)
            self.clock += 30
        with patch.object(self.mgr, "proxy_round", proxy_round):
            self.assertEqual(await self.loop_delays(5), [30, 30, 30, 300, 300])
        self.assertEqual(rounds[3:], [0, 0])
        self.assertEqual([(await self.row(a))["fail_count"] for a in (self.aid, self.second)], [0, 0])
        await self.assert_untouched()

    async def test_a_round_longer_than_the_outage_mark_keeps_the_short_interval(self):
        await self.store.update_account_proxy(self.aid, fail_count=2)
        real_round = self.mgr.proxy_round

        async def proxy_round():
            await real_round()
            self.clock += 80  # many accounts, each waiting for its timeouts
        with patch.object(self.mgr, "proxy_round", proxy_round):
            self.assertEqual(await self.loop_delays(3), [30, 30, 30])
        await self.assert_untouched()


class RejectedCandidateTests(ApplyCase):
    OLD = "203.0.113.1"

    async def test_ads_stop_from_a_rejection_until_a_candidate_is_accepted(self):
        self.pool(1001, 1002, 1003)
        seen = []

        async def exit_ip(entry):
            seen.append((entry.port, (await self.row())["state"], bool(self.mgr.poster(self.aid).advertise_guard())))
            return self.OLD if entry.port == 1002 else "203.0.113.2"
        with patch.object(h, "proxy_exit_ip", exit_ip):
            self.assertTrue(await self.mgr._failover_to_next_proxy(self.aid, key(1001), self.OLD))
        self.assertEqual(seen, [(1002, "degraded", True), (1003, "degraded", True)])
        row = await self.row()
        self.assertEqual((row["proxy_url"], row["state"]), (key(1003), "ok"))
        self.assertEqual(self.mgr.poster(self.aid).advertise_guard(), "")

    async def test_a_rejected_last_candidate_leaves_the_account_degraded(self):
        with self.exit_ips(self.OLD):
            self.assertFalse(await self.mgr._failover_to_next_proxy(self.aid, key(1001), self.OLD))
        self.assertEqual((await self.row())["state"], "degraded")
        self.assertTrue(self.mgr.poster(self.aid).advertise_guard())

    async def test_an_unchanged_ip_stays_in_the_collision_check(self):
        self.cfg.proxy_share_max = 1
        second = await self.account("two", 20)
        with self.exit_ips(self.OLD, self.OLD):
            self.assertFalse(await self.mgr._failover_to_next_proxy(self.aid, key(1001), self.OLD))
            for _ in range(2):  # a later check of the same address must not drop it
                info = await self.store.proxy_info(self.aid)
                self.assertEqual((info["ip"], info["blocked_ip"]), (self.OLD, self.OLD))
                self.assertTrue(await self.mgr._ip_used_elsewhere(second, self.OLD))
                if _ == 0:
                    self.assertFalse(await self.mgr.check_account_proxy(self.aid))

    async def test_an_ip_of_another_account_stays_with_its_first_owner(self):
        self.cfg.proxy_share_max = 1
        second = await self.account("two", 20)
        await self.store.set_proxy_info(second, ip="203.0.113.9")
        with self.exit_ips("203.0.113.9"):
            self.assertFalse(await self.mgr._failover_to_next_proxy(self.aid, key(1001), self.OLD))
        info = await self.store.proxy_info(self.aid)
        self.assertEqual((info["ip"], info["blocked_ip"]), ("", "203.0.113.9"))
        self.assertFalse(await self.mgr._ip_used_elsewhere(second, "203.0.113.9"))


class CleanupTests(SpecCase):
    async def test_expired_bans_are_deleted(self):
        now = time.time()
        for n, until in ((1, now - 1), (2, now + 100)):
            await self.store.ban_proxy(key(n), until)
            await self.store.ban_proxy_config(link(f"{n}.example"), until)
        await self.store.cleanup()
        self.assertEqual([r["proxy_url"] for r in await self.store.q("SELECT * FROM proxy_bans")], [key(2)])
        self.assertEqual([r["config_hash"] for r in await self.store.q("SELECT * FROM proxy_config_bans")],
                         [h.config_digest(link("2.example"))])


class CheckTargetTests(unittest.IsolatedAsyncioTestCase):
    ENTRY = h.ProxyEntry("127.0.0.1", 1001)

    async def check(self, *answers):
        with patch.object(h.ProxyEntry, "connect", AsyncMock(side_effect=answers)) as connect:
            result = await h.check_proxy(self.ENTRY)
        return result, [c.args for c in connect.await_args_list]

    async def test_the_second_target_is_tried_when_the_first_fails(self):
        first, second = h.PROXY_CHECK_TARGETS
        self.assertNotEqual(first, second)
        self.assertEqual(await self.check(Mock()), (True, [first]))
        self.assertEqual(await self.check(TimeoutError(), Mock()), (True, [first, second]))
        self.assertEqual(await self.check(TimeoutError(), OSError()), (False, [first, second]))


if __name__ == "__main__":
    unittest.main()
