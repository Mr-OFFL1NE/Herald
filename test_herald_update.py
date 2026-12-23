import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
FILES = ("herald.py", "herald_app.py", "herald_board.py", "herald_sales.py", "herald_sales_playbook.json", "herald_sales_sync.py",
         "requirements.txt", "herald_update.sh")
# A bot file holding DOES_NOT_START passes the checks but fails as a service.
SYSTEMCTL = """#!/bin/sh
case "$1" in
  is-active) if grep -q DOES_NOT_START "$BOT/herald.py"; then echo failed; else echo active; fi;;
  show) echo 0;;
  restart) echo restart >> "$BOT/restarts";;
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
                    "PYTHON": sys.executable, "VERIFY_SECONDS": "1"}
        self.env.pop("DB_PATH", None)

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


if __name__ == "__main__":
    unittest.main()
