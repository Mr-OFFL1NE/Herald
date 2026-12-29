import re
import shutil
import sqlite3
import tempfile
import unittest
from contextlib import closing
from pathlib import Path

import herald


LEGACY_CORE = """
CREATE TABLE accounts (id INTEGER PRIMARY KEY, label TEXT, session TEXT NOT NULL UNIQUE,
    enabled INTEGER DEFAULT 1, status TEXT, added_at TEXT, removed_at TEXT);
CREATE TABLE groups (chat_id INTEGER PRIMARY KEY, title TEXT, joined_at TEXT, left_at TEXT,
    posts_total INTEGER DEFAULT 0);
CREATE TABLE ad_texts (id INTEGER PRIMARY KEY, body TEXT NOT NULL, times_sent INTEGER DEFAULT 0);
CREATE TABLE post_log (id INTEGER PRIMARY KEY, group_id INTEGER, text_id INTEGER,
    sent_at TEXT, ok INTEGER, error TEXT);
CREATE TABLE settings (key TEXT PRIMARY KEY, value TEXT);
"""

STAMP = "2024-02-01T10:00:00+00:00"
HISTORICAL_ROWS = {
    "accounts": {"id": 1, "label": "Legacy account", "session": "local-test-session", "status": "active"},
    "groups": {"chat_id": -10012, "title": "Legacy group", "joined_at": STAMP, "posts_total": 3},
    "ad_texts": {"id": 7, "body": "Existing advert", "times_sent": 3},
    "settings": {"key": "set:posts_per_group", "value": "3"},
    "post_log": {"id": 42, "group_id": -10012, "text_id": 7, "sent_at": STAMP, "ok": 1},
    "activity": {"group_id": -10012, "day": "2024-02-01", "hour": 10, "n": 3},
    "account_events": {"id": 12, "account_id": 1, "kind": "mute", "chat_id": -10012, "at": STAMP},
    "join_queue": {"id": 3, "link": "test-invite", "status": "joined", "done_at": STAMP},
    "channel_sources": {"id": 4, "link": "test-source", "status": "active"},
    "dm_map": {"control_msg_id": 88, "user_id": 123},
    "vpn_leads": {"group_id": -10012, "msg_id": 23, "report_text": "Existing lead"},
    "vpn_lead_candidates": {
        "group_id": -10012, "msg_id": 23, "original_text": "Existing lead",
        "normalized_text": "existing lead", "score": 90, "category": "purchase",
        "reasons": "test", "ruleset_version": "v1", "created_at": STAMP,
    },
    "vpn_lead_feedback": {
        "group_id": -10012, "msg_id": 23, "feedback": "relevant", "actor_id": 8, "created_at": STAMP,
    },
    "lead_ai_businesses": {"id": 5, "name": "Product", "matching_rules": "test", "facts": "Verified terms"},
    "ai_reply_reviews": {
        "id": 9, "kind": "lead", "account_id": 1, "peer_id": -10012, "message_id": 23, "sender_id": 123,
        "incoming": "Existing lead", "state": "sent", "draft": "Existing answer", "created_at": STAMP,
    },
}

PARTIAL_COLUMNS = {
    ("accounts", "speed_mode"): ("TEXT DEFAULT 'auto'", "manual"),
    ("groups", "cooperation_only"): ("INTEGER NOT NULL DEFAULT 0", 1),
    ("ai_reply_reviews", "purchase_priority"): ("INTEGER NOT NULL DEFAULT 0", 40),
}


class MigrationTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.directory = Path(temp.name)

    def initialize(self, path):
        store = herald.Store(str(path))
        store.close()

    def legacy_database(self, path, *, partial=False):
        with closing(sqlite3.connect(path)) as db, db:
            db.executescript(LEGACY_CORE)
            # Fill out the other historical tables before any ALTER migrations.
            db.executescript(herald.SCHEMA)
            overrides = PARTIAL_COLUMNS if partial else {}
            for table, column, _ in herald.MIGRATIONS:
                self.assertNotIn(column, {row[1] for row in db.execute(f"PRAGMA table_info({table})")})
            for (table, column), (declaration, _) in overrides.items():
                db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
            for table, original in HISTORICAL_ROWS.items():
                row = original | {column: value for (owner, column), (_, value) in overrides.items() if owner == table}
                fields = ", ".join(row)
                placeholders = ", ".join("?" for _ in row)
                db.execute(f"INSERT INTO {table} ({fields}) VALUES ({placeholders})", tuple(row.values()))

    def assert_migrations(self, db, *, existing_records=False, overrides=None):
        overrides = overrides or {}
        self.assertEqual(len({(table, column) for table, column, _ in herald.MIGRATIONS}), len(herald.MIGRATIONS))
        self.assertEqual(db.execute("PRAGMA integrity_check").fetchall(), [("ok",)])
        for table, column, declaration in herald.MIGRATIONS:
            with self.subTest(table=table, column=column):
                matches = [row for row in db.execute(f"PRAGMA table_info({table})") if row[1] == column]
                self.assertEqual(len(matches), 1)
                _, _, affinity, not_null, default_sql, _ = matches[0]
                expected_default = re.search(r"\bDEFAULT (.+)$", declaration)
                default_expression = expected_default[1] if expected_default else None
                self.assertEqual(affinity, declaration.split()[0])
                self.assertEqual(not_null, int("NOT NULL" in declaration))
                self.assertEqual(default_sql, default_expression)
                if existing_records:
                    expected = db.execute(f"SELECT {default_expression}").fetchone()[0] if expected_default else None
                    self.assertEqual(db.execute(f"SELECT {column} FROM {table}").fetchall(),
                                     [(overrides.get((table, column), expected),)])

    def assert_history(self, db):
        for table, row in HISTORICAL_ROWS.items():
            with self.subTest(table=table):
                self.assertEqual(db.execute(f"SELECT {', '.join(row)} FROM {table}").fetchall(), [tuple(row.values())])

    def test_fresh_database_initializes_schema_and_all_migrations(self):
        path = self.directory / "fresh.db"
        self.initialize(path)
        with closing(sqlite3.connect(path)) as db:
            self.assert_migrations(db)
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), ("wal",))
            for table in HISTORICAL_ROWS:
                self.assertEqual(db.execute(f"SELECT COUNT(*) FROM {table}").fetchone(), (0,))
            self.assertEqual(db.execute("SELECT COUNT(*) FROM joined_memberships").fetchone(), (0,))

    def test_legacy_and_partially_migrated_databases_preserve_data_and_defaults(self):
        for partial in (False, True):
            with self.subTest(partial=partial):
                path = self.directory / f"legacy-{partial}.db"
                self.legacy_database(path, partial=partial)
                preserved = {key: value for key, (_, value) in PARTIAL_COLUMNS.items()} if partial else {}
                for _ in range(3):
                    self.initialize(path)
                    with closing(sqlite3.connect(path)) as db:
                        self.assert_migrations(db, existing_records=True, overrides=preserved)
                        self.assert_history(db)
                        self.assertEqual(db.execute("SELECT id, rest_until, speed_pct FROM accounts").fetchone(), (1, 0, 100))
                        self.assertEqual(db.execute(
                            "SELECT reply_fail_count, reply_pause_until, reply_pause_rounds FROM accounts"
                        ).fetchone(), (0, 0.0, 0))
                        self.assertEqual(db.execute("SELECT chat_id, account_id, link_mode FROM groups").fetchone(),
                                         (-10012, 1, "auto"))

    def test_backup_of_migrated_database_restores_history_and_can_be_reopened(self):
        live = self.directory / "legacy.db"
        backup = self.directory / "backup.db"
        restored = self.directory / "restored.db"
        self.legacy_database(live)
        with closing(herald.Store(str(live))) as store:
            store.snapshot(str(backup))
            with closing(sqlite3.connect(live)) as writer, writer:
                writer.execute("UPDATE ad_texts SET body='Changed after backup'")
        with closing(sqlite3.connect(backup)) as db:
            self.assertEqual(db.execute("PRAGMA journal_mode").fetchone(), ("delete",))
            self.assert_migrations(db, existing_records=True)
            self.assert_history(db)

        shutil.copyfile(backup, restored)
        self.initialize(restored)
        with closing(sqlite3.connect(restored)) as db:
            self.assert_migrations(db, existing_records=True)
            self.assert_history(db)
        with closing(sqlite3.connect(live)) as db:
            self.assertEqual(db.execute("SELECT body FROM ad_texts").fetchone(), ("Changed after backup",))


if __name__ == "__main__":
    unittest.main()
