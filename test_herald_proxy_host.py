"""The scripts of the proxy host (deploy/proxy-host). Nothing here leaves this machine."""
import contextlib
import importlib.util
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import herald as h

FOLDER = Path(__file__).parent / "deploy" / "proxy-host"
SECRET = "p@ss/word"


def load():
    spec = importlib.util.spec_from_file_location("build_proxies", FOLDER / "build_proxies.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def inbound(port, **changes):
    return {"listen": "127.0.0.1", "port": port, "protocol": "socks",
            "settings": {"auth": "password", "accounts": [{"user": f"u{port}", "pass": SECRET}]}} | changes


class BuildTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        self.build = load()
        self.inbounds = [inbound(p) for p in reversed(range(20001, 20013))]

    def run_script(self, *args):
        config = self.folder / "config.json"
        config.write_text(json.dumps({"inbounds": self.inbounds}))
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = self.build.main(["--config", str(config), *args])
        self.assertNotIn(SECRET, out.getvalue())
        self.assertNotIn("p%40ss", out.getvalue())
        return code

    def test_the_pool_is_in_port_order_private_and_readable_by_herald(self):
        self.inbounds += [inbound(20013), inbound(1080), {"port": "1-5", "protocol": "http"}]
        target = self.folder / "proxies.json"
        target.write_text("old")
        target.chmod(0o644)
        self.assertEqual(self.run_script("--output", str(target)), 0)
        self.assertEqual(target.stat().st_mode & 0o777, 0o600)
        pool, problem = h.load_proxy_pool(str(target))
        self.assertEqual(([e.port for e in pool.values()], problem), (list(range(20001, 20013)), ""))
        first = next(iter(pool.values()))
        self.assertEqual((first.host, first.username, first.password), ("127.0.0.1", "u20001", SECRET))

    def test_an_incomplete_config_changes_nothing(self):
        target = self.folder / "proxies.json"
        target.write_text("old")
        for bad in (inbound(20005, listen="0.0.0.0"), inbound(20005, settings={"auth": "noauth"}),
                    inbound(20005, protocol="http")):
            with self.subTest(bad=bad["protocol"]):
                self.inbounds = [bad if i["port"] == 20005 else i for i in self.inbounds]
                self.assertEqual(self.run_script("--output", str(target)), 1)
                self.assertEqual(target.read_text(), "old")

    def test_install_copies_beside_the_target_and_then_replaces_it(self):
        modes = []

        def run(command, **kwargs):
            if command[0] == "scp":
                modes.append(os.stat(command[-2]).st_mode & 0o777)
        with patch.object(self.build.subprocess, "run", side_effect=run) as ran:
            self.assertEqual(self.run_script("--install", "root@server.example:/srv/a b/proxies.json"), 0)
        scp, ssh = (c.args[0] for c in ran.call_args_list)
        self.assertEqual((scp[0], scp[-1], modes), ("scp", "root@server.example:/srv/a b/proxies.json.new", [0o600]))
        self.assertEqual(ssh, ["ssh", "root@server.example", "chmod 600 '/srv/a b/proxies.json.new' && "
                               "mv -f '/srv/a b/proxies.json.new' '/srv/a b/proxies.json'"])
        self.assertFalse(Path(scp[-2]).exists())  # no copy of the passwords is left behind

    def test_the_helper_is_executable_python(self):
        helper = FOLDER / "herald-proxy-apply"
        self.assertTrue(os.access(helper, os.X_OK))
        compile(helper.read_text(encoding="utf-8"), str(helper), "exec")


if __name__ == "__main__":
    unittest.main()
