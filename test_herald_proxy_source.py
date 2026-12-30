"""The subscription that supplies proxy configs, and the tables of the pool. Nothing here leaves this machine."""
import asyncio
import base64
import contextlib
import hashlib
import io
import json
import os
import sqlite3
import ssl
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, Mock, patch
from urllib.error import URLError

import herald as h
from test_herald_proxy import ProxyCase, key
from test_herald_spec import SpecCase, run_loop

UUID = "11111111-2222-4333-8444-555555555555"
SUB = "https://sub.example/path-secret/token"
REALITY = (f"vless://{UUID}@de.example:443?type=grpc&security=reality&encryption=none&sni=site.example&fp=chrome"
           "&pbk=PUBLIC&sid=ab12&serviceName=svc&flow=xtls-rprx-vision&headerType=none#%F0%9F%87%A9%F0%9F%87%AA%20Germany")
WS = f"vless://{UUID}@[2001:db8::1]:8443?type=ws&security=tls&path=%2Fws%3Fed%3D2048&host=cdn.example&alpn=h2%2Chttp%2F1.1#NL"


def link(host, label="x"):
    return f"vless://{UUID}@{host}:443?security=tls#{label}"


def b64(text):
    return base64.b64encode(text.encode()).decode()


class ConfigTests(unittest.TestCase):
    NAMES = ("PROXY_SUBSCRIPTION_URL", "PROXY_SOURCE_INTERVAL", "PROXY_POOL_MIN", "PROXY_SHARE_MAX")

    def test_defaults(self):
        with patch.dict(os.environ):
            for name in self.NAMES:
                os.environ.pop(name, None)
            cfg = h.Config()
        self.assertEqual((cfg.proxy_subscription_url, cfg.proxy_source_interval, cfg.proxy_pool_min), ("", 21600, 5))
        self.assertEqual(cfg.proxy_share_max, 2)

    def test_values_of_the_environment(self):
        with patch.dict(os.environ, dict(zip(self.NAMES, (f" {SUB} ", "7200", "2", "3")))):
            cfg = h.Config()
        self.assertEqual((cfg.proxy_subscription_url, cfg.proxy_source_interval, cfg.proxy_pool_min), (SUB, 7200, 2))
        self.assertEqual(cfg.proxy_share_max, 3)
        with patch.dict(os.environ, {"PROXY_SHARE_MAX": "0"}):
            self.assertEqual(h.Config().proxy_share_max, 1)


class ParseTests(unittest.TestCase):
    def test_every_field_of_a_link(self):
        config, = h.parse_subscription(json.dumps([REALITY]))
        expected = {"uuid": UUID, "host": "de.example", "port": 443, "type": "grpc", "security": "reality",
                    "encryption": "none", "sni": "site.example", "fp": "chrome", "pbk": "PUBLIC", "sid": "ab12",
                    "serviceName": "svc", "flow": "xtls-rprx-vision", "headerType": "none", "path": "", "alpn": "",
                    "location": "🇩🇪 Germany"}
        self.assertEqual({k: config[k] for k in expected}, expected)

    def test_escaped_values_ipv6_and_the_host_header(self):
        config, = h.parse_subscription(WS)
        self.assertEqual((config["host"], config["port"], config["path"], config["hostHeader"], config["alpn"]),
                         ("2001:db8::1", 8443, "/ws?ed=2048", "cdn.example", "h2,http/1.1"))

    def test_defaults_of_a_bare_link(self):
        config, = h.parse_subscription(f"vless://{UUID}@a.example:80")
        self.assertEqual((config["type"], config["security"], config["encryption"], config["location"]),
                         ("tcp", "none", "none", ""))

    def test_json_objects(self):
        configs = h.parse_subscription(json.dumps([
            {"url": REALITY},
            {"url": link("b.example", ""), "location": "France"},
            {"uuid": UUID, "host": "c.example", "port": "2053", "security": "tls", "type": "ws", "path": "/x",
             "alpn": ["h2", "http/1.1"], "fingerprint": "firefox", "sid": 12, "name": "Finland"},
        ]))
        self.assertEqual([(c["host"], c["port"], c["location"]) for c in configs],
                         [("de.example", 443, "🇩🇪 Germany"), ("b.example", 443, "France"), ("c.example", 2053, "Finland")])
        self.assertEqual({k: configs[2][k] for k in ("alpn", "fp", "path", "sid")},
                         {"alpn": "h2,http/1.1", "fp": "firefox", "path": "/x", "sid": "12"})

    def test_base64_in_every_usual_form(self):
        text = f"{REALITY}\r\nvmess://other\n\n{WS}\n"
        standard = b64(text)
        for body in (standard, standard.rstrip("="), standard.replace("+", "-").replace("/", "_"),
                     "\n".join(standard[i:i + 76] for i in range(0, len(standard), 76)), text):
            with self.subTest(body=body[:12]):
                self.assertEqual([c["host"] for c in h.parse_subscription(body)], ["de.example", "2001:db8::1"])

    def test_invalid_entries_are_skipped_and_never_logged(self):
        bad = [f"vless://{UUID}@no-port.example", f"vless://{UUID}@a.example:0", f"vless://{UUID}@a.example:70000",
               "vless://not-a-uuid@a.example:443", f"vless://{UUID}@:443", f"vless://{UUID}@[bad:443",
               f"vless://{UUID}@a b.example:443", "trojan://x@a.example:443", 5, None, [], {}, {"url": 5},
               {"uuid": UUID, "host": "a.example"}, {"uuid": UUID, "host": "a.example", "port": True},
               {"uuid": UUID, "host": ["a"], "port": 443}]
        with self.assertLogs(h.log, "INFO") as logs:
            self.assertEqual([c["host"] for c in h.parse_subscription(json.dumps(bad + [link("good.example")]))],
                             ["good.example"])
        self.assertIn(str(len(bad)), "".join(logs.output))
        for secret in (UUID, "a.example", "not-a-uuid"):
            self.assertNotIn(secret, "".join(logs.output))

    def test_text_without_configs(self):
        for text in ("", "null", "{}", "[]", "5", "<html>no</html>", "سلام", "%%%", b64("hello")):
            with self.subTest(text=text):
                self.assertEqual(h.parse_subscription(text), [])

    def test_the_same_server_under_two_labels_counts_once(self):
        self.assertEqual(len(h.parse_subscription(f"{link('a.example', 'one')}\n{link('a.example', 'two')}")), 1)


class FetchTests(unittest.TestCase):
    def fetch(self, *answers, url=SUB):
        """The configs, and the calls of urlopen, for these answers in turn."""
        replies = [a if isinstance(a, Exception) else io.BytesIO(a.encode()) for a in answers]
        with patch.object(h, "urlopen", side_effect=replies) as opened:
            return h.fetch_subscription(url), opened.call_args_list

    def test_json_is_asked_for_first(self):
        for url, asked in ((SUB, SUB + "?format=json"), (SUB + "?a=1", SUB + "?a=1&format=json"),
                           (SUB + "#part", SUB + "?format=json")):
            with self.subTest(url=url):
                configs, calls = self.fetch(json.dumps([REALITY]), url=url)
                self.assertEqual([c["host"] for c in configs], ["de.example"])
                self.assertEqual([c.args[0] for c in calls], [asked])

    def test_only_these_requests_skip_the_certificate_check(self):
        before = ssl._create_default_https_context
        _, calls = self.fetch("no", b64(REALITY))
        for call in calls:
            context = call.kwargs["context"]
            self.assertEqual((context.verify_mode, context.check_hostname), (ssl.CERT_NONE, False))
            self.assertEqual(call.kwargs["timeout"], 20)
        self.assertIs(ssl._create_default_https_context, before)
        self.assertEqual(ssl.create_default_context().verify_mode, ssl.CERT_REQUIRED)

    def test_the_plain_address_is_the_fallback(self):
        for first in ("<html>", "[]", '{"error": 1}', URLError("no"), TimeoutError()):
            with self.subTest(first=str(first)):
                configs, calls = self.fetch(first, b64(REALITY))
                self.assertEqual([c["host"] for c in configs], ["de.example"])
                self.assertEqual([c.args[0] for c in calls], [SUB + "?format=json", SUB])

    def test_a_failure_gives_nothing_and_logs_only_its_type(self):
        with self.assertLogs(h.log, "INFO") as logs:
            configs, _ = self.fetch(URLError(f"cannot open {SUB}"), ValueError(SUB))
        self.assertEqual(configs, [])
        self.assertIn("URLError", "".join(logs.output))
        self.assertIn("ValueError", "".join(logs.output))
        self.assertNotIn("secret", "".join(logs.output))

    def test_only_web_addresses_are_opened(self):
        for url in ("", "file:///etc/hostname", "ftp://a.example/x"):
            with self.subTest(url=url):
                self.assertEqual(self.fetch(url=url), ([], []))


class StoreTests(SpecCase):
    async def save(self, *links):
        return await self.store.save_proxy_configs(h.parse_subscription(json.dumps(links)))

    async def hosts(self):
        return [row["host"] for row in await self.store.live_proxy_configs()]

    async def test_a_new_host_is_added_and_a_known_one_is_seen_again(self):
        self.assertEqual(await self.save(link("a.example", "Old")), 1)
        await self.store.ex("UPDATE proxy_configs SET added_at='2020', last_seen='2020'")
        self.assertEqual(await self.save(link("a.example", "New"), link("b.example")), 1)
        first, second = await self.store.live_proxy_configs()
        self.assertEqual((first["host"], first["port"], first["location"], first["added_at"]),
                         ("a.example", 443, "New", "2020"))
        self.assertGreater(first["last_seen"], "2020")
        self.assertEqual(json.loads(first["config_json"])["uuid"], UUID)
        self.assertEqual(second["host"], "b.example")

    async def test_a_host_that_left_the_subscription_is_dead_until_it_returns(self):
        await self.save(link("a.example"), link("b.example"))
        await self.save(link("b.example"))
        self.assertEqual(await self.hosts(), ["b.example"])
        self.assertEqual((await self.store.q("SELECT dead FROM proxy_configs WHERE host='a.example'"))[0]["dead"], 1)
        await self.save(link("a.example"), link("b.example"))
        self.assertEqual(await self.hosts(), ["a.example", "b.example"])

    async def test_bans(self):
        now = time.time()
        await self.store.ban_proxy(key(1), now + 100)
        await self.store.ban_proxy(key(1), now + 200)
        await self.store.ban_proxy(key(2), now + 100)
        await self.store.ban_proxy(key(3), now - 1)
        self.assertEqual(await self.store.proxy_bans(), {key(1): now + 200, key(2): now + 100})
        await self.store.unban_proxy(key(1))
        self.assertEqual(await self.store.proxy_bans(), {key(2): now + 100})

    async def test_switch_history(self):
        await self.store.log_proxy_switch(1, None, key(1), "new")
        await self.store.log_proxy_switch(2, key(5), key(6), "other")
        await self.store.log_proxy_switch(1, key(1), key(2), "ban")
        rows = await self.store.proxy_switches(1)
        self.assertEqual([(r["old_proxy"], r["new_proxy"], r["reason"]) for r in rows],
                         [(key(1), key(2), "ban"), (None, key(1), "new")])
        self.assertTrue(rows[0]["at"])
        self.assertEqual([r["account_id"] for r in await self.store.proxy_switches()], [1, 2, 1])
        self.assertEqual(len(await self.store.proxy_switches(limit=2)), 2)

    async def test_a_backup_holds_no_config(self):
        await self.save(REALITY, WS)
        await self.store.record_port_config(1001, REALITY)
        await self.store.ban_proxy_config(WS, time.time() + 100)
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "copy.db"
            self.store.snapshot(str(path))
            data = path.read_bytes()
            for secret in (UUID.encode(), b"vless://", b"de.example"):
                self.assertNotIn(secret, data)
            copy = h.Store(str(path))
            self.addCleanup(copy.close)
            self.assertEqual(len(await copy.accounts()), 1)
            for table in ("proxy_configs", "proxy_port_configs"):
                self.assertEqual(await copy.q(f"SELECT * FROM {table}"), [])
        self.assertEqual(len(await self.hosts()), 2)
        self.assertEqual(len(await self.store.port_config_urls()), 1)

    async def test_a_backup_holds_no_remains_of_deleted_rows(self):
        await self.save(REALITY)
        await self.store.ex("DELETE FROM proxy_configs")
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "copy.db"
            self.store.snapshot(str(path))
            self.assertNotIn(UUID.encode(), path.read_bytes())

    async def test_only_the_hash_of_a_port_config_is_saved(self):
        await self.store.record_port_config(1001, link("a.example"))
        digest = hashlib.sha256(link("a.example").encode()).hexdigest()
        self.assertEqual(await self.store.port_config_urls(), {digest})

    async def test_links_saved_by_an_older_version_are_hashed(self):
        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "old.db")
            h.Store(path).close()
            with contextlib.closing(sqlite3.connect(path)) as con, con:
                con.execute("INSERT INTO proxy_port_configs VALUES(1001,?,'2026')", (link("a.example"),))
            for _ in range(2):  # a second start changes nothing
                store = h.Store(path)
                self.assertEqual(await store.port_config_urls(),
                                 {hashlib.sha256(link("a.example").encode()).hexdigest()})
                store.close()

    async def test_config_bans(self):
        now = time.time()
        await self.store.ban_proxy_config(link("a.example"), now + 100)
        await self.store.ban_proxy_config(link("b.example"), now - 1)
        self.assertEqual(await self.store.proxy_config_bans(),
                         {hashlib.sha256(link("a.example").encode()).hexdigest()})

    async def test_configs_of_another_source_can_keep_the_rest(self):
        await self.save(link("a.example"))
        await self.store.save_proxy_configs(h.parse_subscription(link("b.example")), keep_others=True)
        self.assertEqual(await self.hosts(), ["a.example", "b.example"])


class BannedProxyTests(ProxyCase):
    async def free(self):
        return [entry.port for entry in await self.mgr._free_proxies()]

    async def test_a_banned_proxy_is_not_free_until_its_time_is_up(self):
        self.pool(1001, 1002)
        await self.store.ban_proxy(key(1001), time.time() + 100)
        self.assertEqual(await self.free(), [1002])
        await self.start()
        self.assertEqual(self.route(), 1002)
        await self.store.ban_proxy(key(1001), time.time() - 1)
        self.assertEqual(await self.free(), [1001, 1002])

    async def test_free_listing_counts_assignments_and_pending_reservations(self):
        self.pool(1001, 1002)
        await self.store.assign_account_proxy(self.aid, key(1001))
        self.assertEqual(await self.free(), [1001, 1002])
        first = await self.mgr._reserve_proxy()
        self.assertEqual(first.port, 1001)
        self.assertEqual(await self.free(), [1002])
        second = await self.mgr._reserve_proxy()
        third = await self.mgr._reserve_proxy()
        self.assertEqual((second.port, third.port), (1002, 1002))
        self.assertEqual(await self.free(), [])
        self.mgr._unreserve(second)
        self.assertEqual(await self.free(), [1002])
        self.mgr._unreserve(first)
        self.mgr._unreserve(third)
        self.assertEqual(await self.free(), [1001, 1002])

    async def test_an_unbanned_proxy_is_free_again(self):
        self.pool(1001)
        await self.store.ban_proxy(key(1001), time.time() + 100)
        self.assertEqual(await self.free(), [])
        await self.store.unban_proxy(key(1001))
        self.assertEqual(await self.free(), [1001])


class SourceLoopTests(ProxyCase):
    async def asyncSetUp(self):
        await super().asyncSetUp()
        self.cfg.proxy_subscription_url = SUB
        self.cfg.proxy_jarvis_db = ""  # a second source existing on the host must not leak into these tests
        self.clock = 1000.0
        self.answer = [link("a.example")]
        source = patch.object(h, "fetch_subscription", side_effect=self.fetch)
        self.fetched = source.start()
        self.addCleanup(source.stop)
        # only for herald: the event loop of the test needs the real clock
        clock = patch.object(h, "time", Mock(wraps=time, monotonic=lambda: self.clock))
        clock.start()
        self.addCleanup(clock.stop)

    def fetch(self, url):
        self.assertEqual(url, SUB)
        if isinstance(self.answer, Exception):
            raise self.answer
        return h.parse_subscription(json.dumps(self.answer))

    async def fetches_after(self, seconds):
        self.clock += seconds
        before = self.fetched.call_count
        await self.mgr.source_round()
        return self.fetched.call_count - before

    async def test_a_full_pool_is_refreshed_every_interval(self):
        self.pool(*range(1001, 1006))  # five free proxies are enough
        self.assertEqual(await self.fetches_after(0), 1)
        self.assertEqual([r["host"] for r in await self.store.live_proxy_configs()], ["a.example"])
        self.assertEqual(await self.fetches_after(21599), 0)
        self.assertEqual(await self.fetches_after(1), 1)

    async def test_fewer_than_five_free_proxies_ask_again_early(self):
        self.pool(*range(1001, 1006))
        await self.fetches_after(0)
        self.assertEqual(await self.fetches_after(h.PROXY_SOURCE_RETRY), 0)
        await self.store.ban_proxy(key(1001), time.time() + 1000)
        self.assertEqual(await self.fetches_after(0), 1)
        # a pool that stays small must not hammer the subscription
        self.assertEqual(await self.fetches_after(h.PROXY_SOURCE_RETRY - 1), 0)
        self.assertEqual(await self.fetches_after(1), 1)

    async def test_assigned_and_reserved_proxies_do_not_count(self):
        self.cfg.proxy_share_max = 1
        self.pool(*range(1001, 1007))
        await self.fetches_after(0)
        await self.store.assign_account_proxy(self.aid, key(1001))
        self.assertEqual(await self.fetches_after(h.PROXY_SOURCE_RETRY), 0)
        self.mgr._proxy_reserved[key(1002)] = 1
        self.assertEqual(await self.fetches_after(0), 1)

    async def test_an_empty_answer_kills_nothing_and_is_retried_soon(self):
        self.pool(*range(1001, 1006))
        await self.fetches_after(0)
        self.answer = []
        self.assertEqual(await self.fetches_after(21600), 1)
        self.assertEqual(len(await self.store.live_proxy_configs()), 1)
        self.assertEqual(await self.fetches_after(h.PROXY_SOURCE_RETRY), 1)

    async def test_the_loop_survives_errors_and_logs_only_their_type(self):
        self.pool(1001)
        self.answer = RuntimeError(SUB)
        with patch.object(h.log, "disabled", False), self.assertLogs(h.log, "ERROR") as logs:
            self.assertEqual(await run_loop(self.mgr.source_loop(), 3), [h.PROXY_SOURCE_TICK] * 3)
        self.assertIn("RuntimeError", "".join(logs.output))
        self.assertNotIn("secret", "".join(logs.output))

    async def test_nothing_happens_without_an_address_or_with_proxies_off(self):
        with patch.object(self.cfg, "proxy_subscription_url", ""):
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self.mgr.source_loop(), 0.2)
        with patch.object(self.cfg, "proxy_enabled", False):
            await asyncio.wait_for(self.mgr.source_loop(), 1)
        self.fetched.assert_not_called()

    async def test_the_service_starts_the_loop(self):
        started = asyncio.Event()

        async def loop():
            started.set()

        async def done(*_):
            return None

        others = ("join_loop", "source_scan_loop", "speed_loop", "proxy_loop", "photo_loop", "spambot_loop",
                  "retry_pending_leads_loop", "start_all")
        with patch.object(self.mgr, "source_loop", loop), patch.object(h, "memory_loop", done), \
                patch.object(h, "maintenance_loop", done), patch.object(h, "_watch_control_bot", done), \
                patch.object(h, "Control", return_value=AsyncMock()), patch.object(h, "Bot"), \
                patch.object(h, "TelegramClient", return_value=AsyncMock(add_event_handler=Mock())), \
                patch.multiple(self.mgr, **{name: done for name in others}):
            await asyncio.wait_for(h._serve(self.cfg, self.store, self.st, self.mgr), 5)
        self.assertTrue(started.is_set())


class JarvisAndRefillTests(ProxyCase):
    def jarvis_db(self, rows):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "jarvis.db"
            con = sqlite3.connect(path)
            con.execute("CREATE TABLE vpn_configs(protocol TEXT, config TEXT, speed_mbps REAL, "
                        "is_working INTEGER, last_working TEXT, last_seen TEXT)")
            con.executemany("INSERT INTO vpn_configs VALUES(?,?,?,?,?,?)", rows)
            con.commit(); con.close()
            return h.fetch_jarvis_configs(str(path))

    def test_jarvis_vless_configs_sorted_by_speed(self):
        links = self.jarvis_db([
            ("vless", link("slow.example", "slow"), 2.0, 1, "2026-01-01", "2026-01-01"),
            ("vmess", "vmess://x", 99.0, 1, "2026-01-01", "2026-01-01"),
            ("vless", link("fast.example", "fast"), 15.0, 1, "2026-01-01", "2026-01-01"),
            ("vless", link("dead.example", "dead"), 20.0, 0, "2026-01-01", "2026-01-01"),
        ])
        self.assertEqual(len(links), 2)
        self.assertIn("fast.example", links[0])

    async def test_source_round_uses_jarvis_when_subscription_is_empty(self):
        self.pool(1001)
        self.cfg.proxy_subscription_url = "https://sub.example/x"
        self.cfg.proxy_source_interval = 60
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "jarvis.db"
            con = sqlite3.connect(db)
            con.execute("CREATE TABLE vpn_configs(protocol TEXT, config TEXT, speed_mbps REAL, "
                        "is_working INTEGER, last_working TEXT, last_seen TEXT)")
            con.execute("INSERT INTO vpn_configs VALUES('vless',?,10.0,1,'2026-01-01','2026-01-01')",
                        (link("jarvis.example", "j"),))
            con.commit(); con.close()
            self.cfg.proxy_jarvis_db = str(db)
            with patch.object(h, "fetch_subscription", return_value=[]):
                await self.mgr.source_round()
        self.assertGreaterEqual(len(await self.store.live_proxy_configs()), 1)

    async def test_replace_port_from_source_updates_outbound_and_keeps_account(self):
        self.pool(1001)
        await self.start()
        await self.store.save_proxy_configs(h.parse_subscription(link("fresh.example", "fresh")))
        await self.store.set_proxy_info(self.aid, ip="198.51.100.1")
        cfg = self.cfg
        cfg.proxy_apply_key = __file__  # any existing file
        row = await self.row()
        with patch.object(h, "apply_proxy_outbound", return_value=True) as applied, \
             patch.object(h, "proxy_exit_ip", AsyncMock(return_value="198.51.100.2")):
            self.assertTrue(await self.mgr._replace_port_from_source(self.aid, row, "198.51.100.1"))
        applied.assert_called_once()
        self.assertEqual(applied.call_args.args[0], 1001)
        now = await self.row()
        self.assertEqual((now["proxy_url"], now["state"]), (key(1001), "ok"))
        self.assertEqual((await self.store.proxy_info(self.aid))["ip"], "198.51.100.2")
        switches = await self.store.proxy_switches(self.aid)
        self.assertEqual(switches[0]["reason"], "source-refill")
        self.assertTrue(await self.store.port_config_urls())

    async def refill(self, *ips, hosts=("a", "b", "c", "d", "e")):
        """Run one refill while the port answers with these exit IPs; the hosts that were applied."""
        await self.store.save_proxy_configs(h.parse_subscription("\n".join(link(f"{x}.example") for x in hosts)))
        with patch.object(h, "apply_proxy_outbound", return_value=True) as applied, \
                patch.object(h, "proxy_exit_ip", AsyncMock(side_effect=ips)):
            result = await self.mgr._replace_port_from_source(self.aid, await self.row(), "198.51.100.1")
        return result, [c.args[1].partition("@")[2][0] for c in applied.call_args_list]

    async def test_failed_configs_are_put_aside_so_the_next_ones_get_a_turn(self):
        self.cfg.proxy_share_max = 1
        self.pool(1001)
        await self.start()
        second = await self.account("two", 20)
        await self.store.set_proxy_info(second, ip="198.51.100.9")
        # shared with another account and the old one are rejected and set aside
        self.assertEqual(await self.refill("198.51.100.9", "198.51.100.1", "198.51.100.2"),
                         (True, ["a", "b", "c"]))
        self.assertEqual(len(await self.store.proxy_config_bans()), 2)
        ends = [r["banned_until"] for r in await self.store.q("SELECT banned_until FROM proxy_config_bans")]
        self.assertAlmostEqual(min(ends), time.time() + self.cfg.proxy_ban_hours * 3600, delta=30)
        self.assertEqual(await self.refill("198.51.100.3"), (True, ["d"]))
        self.assertEqual(len(await self.store.proxy_config_bans()), 2)

    async def test_unknown_exit_ip_keeps_the_working_config(self):
        self.pool(1001)
        await self.start()
        self.assertEqual(await self.refill(""), (True, ["a"]))
        self.assertEqual(len(await self.store.proxy_config_bans()), 0)

    async def test_no_config_is_applied_without_the_pool_entry(self):
        self.pool(1001)
        await self.start()
        Path(self.cfg.proxy_pool_file).unlink()
        self.assertEqual(await self.refill(), (False, []))

    async def test_jarvis_configs_neither_replace_the_subscription_nor_count_as_its_answer(self):
        self.pool(*range(1001, 1006))  # enough free proxies: only the interval matters
        self.cfg.proxy_subscription_url = SUB
        self.cfg.proxy_jarvis_db = __file__  # any existing file
        await self.store.save_proxy_configs(h.parse_subscription(link("sub.example")))
        with patch.object(h, "fetch_subscription", return_value=[]) as fetched, \
                patch.object(h, "fetch_jarvis_configs", return_value=[link("jarvis.example")]):
            await self.mgr.source_round()
            self.assertEqual([r["host"] for r in await self.store.live_proxy_configs()],
                             ["sub.example", "jarvis.example"])
            self.mgr._source_tried -= h.PROXY_SOURCE_RETRY
            await self.mgr.source_round()
            self.assertEqual(fetched.call_count, 2)


if __name__ == "__main__":
    unittest.main()
