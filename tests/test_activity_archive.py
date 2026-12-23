from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import activity_archive as archive
from activity_journal import append_activity
from autosync_errors import AutosyncError


class ActivityArchiveTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        self.state = self.root / "state"
        self.event = append_activity(self.state, action="pull", repo="example/demo")
        self.log = self.state / "activity.jsonl"
        self.base = archive.storage(self.state)
        self.history = self.root / "old"
        day = "2024-01-02"
        self.raw = self.history / "activity/2024/01" / (day + ".jsonl")
        self.raw.parent.mkdir(parents=True)
        self.raw.write_bytes(self.log.read_bytes())

    def archive(self):
        return archive.archive_activity(self.state, enabled=True)

    def test_backup_matches_both_histories(self):
        original = self.log.read_bytes()
        with patch("subprocess.run", side_effect=AssertionError("unexpected Git")):
            self.assertEqual(archive.migrate(self.state, self.history), 1)
        self.assertEqual(self.raw.read_bytes(), original)
        self.assertEqual(self.log.read_bytes(), original)
        self.assertEqual(self.base.stat().st_mode & 0o777, 0o700)
        for file in (self.base / archive.DATABASE, self.base / "backups/initial.sqlite"):
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)
            with closing(sqlite3.connect(file)) as db:
                self.assertEqual(archive.verify(db, self.state, self.history), 1)
        with self.assertRaises(AutosyncError):
            archive.migrate(self.state, self.history)

    def test_noop_retry_and_legacy_id(self):
        self.event.pop("event_id")
        self.log.write_text(json.dumps(self.event) + "\n")
        self.assertEqual(self.archive(), "archived:1")
        self.assertEqual(self.archive(), "unchanged")
        append_activity(self.state, action="clone", repo="example/new")
        self.assertEqual(self.archive(), "archived:1")
        with archive.connect(self.state, readonly=True) as db:
            self.assertEqual(archive.verify(db, self.state), 2)
            self.assertTrue(db.execute("SELECT event_id FROM journal WHERE line=0").fetchone()[0].startswith("legacy-"))

    def test_conflict_rolls_back_whole_batch(self):
        self.archive()
        append_activity(self.state, action="clone", repo="example/demo")
        with self.log.open("a") as out:
            out.write(json.dumps(dict(self.event, action="changed")) + "\n")
        with self.assertRaisesRegex(AutosyncError, "conflict"):
            self.archive()
        with archive.connect(self.state, readonly=True) as db:
            for table in ("events", "journal"):
                self.assertEqual(db.execute("SELECT COUNT(*) FROM " + table).fetchone(), (1,))

    def test_truncation_and_partial_rows_preserve_previous_receipt(self):
        self.archive()
        original = self.log.read_bytes()
        for damaged in (b"", original+b"{"):
            self.log.write_bytes(damaged)
            with self.assertRaises(AutosyncError):
                self.archive()
        self.log.write_bytes(original)
        self.assertEqual(self.archive(), "unchanged")

    def test_disabled_has_no_writes_and_unsafe_paths_fail(self):
        self.assertEqual(archive.archive_activity(self.state, enabled=False), "disabled")
        self.assertFalse(self.base.exists())
        (self.state / ".git").touch()
        with self.assertRaises(AutosyncError):
            self.archive()
        with self.assertRaises(AutosyncError):
            append_activity(self.state, action="pull", repo="example/private")
        (self.state / ".git").unlink()
        self.base.symlink_to(self.history)
        with self.assertRaises(AutosyncError):
            self.archive()
        self.assertFalse((self.history / archive.DATABASE).exists())
