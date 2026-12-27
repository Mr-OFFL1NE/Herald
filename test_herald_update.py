import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
FILES = ("herald.py", "herald_ai.py", "herald_ai_service.py", "herald_ai_panel.py", "herald_ai_prompt.txt", "herald_app.py", "herald_board.py", "herald_buyers.py", "herald_sales.py", "herald_sales_playbook.json", "herald_sales_sync.py",
         "requirements.txt", "herald_update.sh")
LIMITS = Path("deploy/herald.service.d/60-limits.conf")
# A bot file holding DOES_NOT_START passes the checks but fails as a service;
# with CRASHES it is restarted by systemd. Like systemd, a manual restart zeroes the counter.
SYSTEMCTL = """#!/bin/sh
echo "$1" >> "$BOT/calls"
case "$1" in
  is-active) if grep -q DOES_NOT_START "$BOT/herald.py"; then echo failed; else echo active; fi;;
  show) cat "$BOT/counter" 2>/dev/null || echo 0;;
  reset-failed) echo 0 > "$BOT/counter";;
  restart) echo restart >> "$BOT/restarts"
    if grep -q CRASHES "$BOT/herald.py"; then echo 1 > "$BOT/counter"; else echo 0 > "$BOT/counter"; fi;;
esac
"""


@unittest.skipUnless(shutil.which("bash"), "needs bash")
class UpdateScriptTests(unittest.TestCase):
    def setUp(self):
        root = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, root)
        self.new, self.bot, tools = root / "new", root / "bot", root / "tools"
        for folder in (self.new, self.bot, tools):
            folder.mkdir()
        for name in FILES:
            shutil.copy(HERE / name, self.new / name)
        (self.new / LIMITS).parent.mkdir(parents=True)
        shutil.copy(HERE / LIMITS, self.new / LIMITS)
        self.dropin = root / "systemd" / "herald.service.d" / LIMITS.name  # never the real /etc
        for name in ("herald.py", "herald_sales.py"):
            (self.bot / name).write_text("# old\n")
        (self.bot / ".env").write_text("DB_PATH=data.db\nADMIN_IDS=1\n")
        with sqlite3.connect(self.bot / "data.db") as db:
            db.execute("CREATE TABLE mine(x)")
            db.execute("INSERT INTO mine VALUES(7)")
        db.close()
        for name, body in (("systemctl", SYSTEMCTL), ("sudo", '#!/bin/sh\nexec "$@"\n'), ("journalctl", "#!/bin/sh\n")):
            (tools / name).write_text(body)
            (tools / name).chmod(0o755)
        self.env = {**os.environ, "PATH": f"{tools}:{os.environ['PATH']}", "BOT": str(self.bot), "SERVICE": "herald",
                    "PYTHON": sys.executable, "VERIFY_SECONDS": "1", "SYSTEMD_DIR": str(root / "systemd")}
        for name in ("DB_PATH", "PROXY_ENABLED", "PROXY_POOL_FILE"):
            self.env.pop(name, None)

    def run_script(self, folder, *args):
        return subprocess.run(["bash", str(folder / "herald_update.sh"), *args], cwd=self.bot, env=self.env,
                              capture_output=True, text=True, timeout=60)

    def code(self):
        return (self.bot / "herald.py").read_text()

    def backups(self):
        return list(self.bot.glob("backups/version-*"))

    def test_install_then_rollback(self):
        database = (self.bot / "data.db").read_bytes()
        result = self.run_script(self.new, str(self.bot))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.code(), (HERE / "herald.py").read_text())
        backup, = self.backups()
        with sqlite3.connect(backup / "herald.db") as db:
            self.assertEqual(db.execute("SELECT x FROM mine").fetchone(), (7,))
        db.close()
        result = self.run_script(self.bot, "--rollback")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.code(), (self.bot / "herald_sales.py").read_text()), ("# old\n", "# old\n"))
        self.assertEqual((self.bot / "data.db").read_bytes(), database)
        self.assertEqual((self.bot / "restarts").read_text().count("restart"), 2)
        self.assertNotEqual(self.run_script(self.bot, "--rollback").returncode, 0)  # nothing older

    def test_version_that_does_not_stay_up_is_rolled_back(self):
        with (self.new / "herald.py").open("a") as file:
            file.write("# DOES_NOT_START\n")
        self.assertNotEqual(self.run_script(self.new, str(self.bot)).returncode, 0)
        self.assertEqual(self.code(), "# old\n")
        self.assertEqual((self.bot / "restarts").read_text().count("restart"), 2)

    def test_broken_version_or_missing_database_changes_nothing(self):
        (self.bot / "data.db").rename(self.bot / "moved.db")
        self.assertNotEqual(self.run_script(self.new, str(self.bot)).returncode, 0)
        (self.bot / "moved.db").rename(self.bot / "data.db")
        (self.new / "herald.py").write_text("raise SystemExit(1)\n")
        self.assertNotEqual(self.run_script(self.new, str(self.bot)).returncode, 0)
        self.assertEqual((self.code(), self.backups(), (self.bot / "restarts").exists()), ("# old\n", [], False))

    def test_restart_counter_is_read_before_the_restart(self):
        (self.bot / "counter").write_text("3\n")  # crashes of the old version
        result = self.run_script(self.new, str(self.bot))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        calls = (self.bot / "calls").read_text().split()
        self.assertEqual([c for c in calls if c in ("show", "restart")], ["show", "restart", "show"])

    def test_failed_install_and_rollback_restore_the_updater(self):
        tool = self.bot / "herald_update.sh"
        tool.write_text("# old updater\n")
        good = (self.new / "herald.py").read_text()
        (self.new / "herald.py").write_text(good + "# CRASHES\n")
        self.assertNotEqual(self.run_script(self.new, str(self.bot)).returncode, 0)
        self.assertEqual((self.code(), tool.read_text()), ("# old\n", "# old updater\n"))
        shutil.rmtree(self.bot / "backups")  # the next backup may fall in the same second

        (self.new / "herald.py").write_text(good)
        result = self.run_script(self.new, str(self.bot))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(tool.read_text(), (HERE / "herald_update.sh").read_text())
        result = self.run_script(self.bot, "--rollback")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual((self.code(), tool.read_text()), ("# old\n", "# old updater\n"))

    def test_limits_are_installed_before_the_restart(self):
        result = self.run_script(self.new, str(self.bot))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertEqual(self.dropin.read_text(), (HERE / LIMITS).read_text())
        self.assertEqual(self.dropin.stat().st_mode & 0o777, 0o644)
        calls = (self.bot / "calls").read_text().split()
        self.assertEqual([c for c in calls if c in ("daemon-reload", "restart")], ["daemon-reload", "restart"])

    def test_limits_are_only_for_the_herald_service(self):
        self.env["SERVICE"] = "other"
        result = self.run_script(self.new, str(self.bot))
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertFalse(self.dropin.exists())
        self.assertNotIn("daemon-reload", (self.bot / "calls").read_text())

    def test_failed_install_restores_the_limits(self):
        with (self.new / "herald.py").open("a") as file:
            file.write("# DOES_NOT_START\n")
        for before in (None, "[Service]\nNice=5\n"):
            with self.subTest(before):
                if before:
                    self.dropin.write_text(before)
                self.assertNotEqual(self.run_script(self.new, str(self.bot)).returncode, 0)
                self.assertEqual(self.dropin.read_text() if self.dropin.exists() else None, before)
                shutil.rmtree(self.bot / "backups")  # the next backup may fall in the same second

    def test_missing_proxy_pool_is_only_a_warning(self):
        env = "DB_PATH=data.db\nADMIN_IDS=1\n"
        for extra, pool, warned in (("", False, True), ("", True, False), ("PROXY_ENABLED=0\n", False, False)):
            with self.subTest(extra=extra, pool=pool):
                (self.bot / "herald.py").write_text("# old\n")
                (self.bot / ".env").write_text(env + extra)
                if pool:
                    (self.bot / "proxies.json").write_text("[]")
                result = self.run_script(self.new, str(self.bot))
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(str(self.bot / "proxies.json") in result.stderr, warned)
                (self.bot / "proxies.json").unlink(missing_ok=True)
                shutil.rmtree(self.bot / "backups")

    def test_verify_seconds_must_be_a_whole_number(self):
        for value in ("abc", "-1", "1.5", "1 2", "a[0]"):
            with self.subTest(value):
                self.env["VERIFY_SECONDS"] = value
                result = self.run_script(self.new, str(self.bot))
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("VERIFY_SECONDS", result.stderr)
        self.assertEqual((self.code(), self.backups(), (self.bot / "calls").exists()), ("# old\n", [], False))


if __name__ == "__main__":
    unittest.main()
