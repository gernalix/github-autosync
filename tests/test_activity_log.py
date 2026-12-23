from __future__ import annotations

import json
from pathlib import Path
import activity_archive
import tempfile
import unittest
from unittest import mock

import github_autosync as autosync


class ActivityLogTests(unittest.TestCase):
    def test_activity_log_is_append_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp)
            autosync.append_activity(
                state,
                action="clone",
                repo="gernalix/PersonalHub",
                branch="main",
                project_id=49,
                worktree="/tmp/PersonalHub",
                detail="managed repository cloned",
            )
            autosync.append_activity(
                state,
                action="pull",
                repo="gernalix/PersonalHub",
                branch="main",
                project_id=49,
                worktree="/tmp/PersonalHub",
                detail="fast-forward only",
            )
            autosync.append_activity(
                state,
                action="push",
                repo="gernalix/PersonalHub",
                branch="main",
                project_id=49,
                worktree="/tmp/PersonalHub",
                detail="clean ahead-only checkout",
            )

            rows = [
                json.loads(line)
                for line in (state / autosync.ACTIVITY_LOG_FILE).read_text(encoding="utf-8").splitlines()
            ]
            self.assertEqual(["clone", "pull", "push"], [row["action"] for row in rows])


    def test_local_versions_retain_both_days_and_replay_idempotently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state"
            state.mkdir()

            events = [
                {
                    "schema_version": 1,
                    "event_id": "event-a",
                    "timestamp": "2026-09-17T23:59:00Z",
                    "action": "pull",
                    "repo": "gernalix/PersonalHub",
                    "branch": "main",
                    "project_id": 49,
                    "worktree": "/tmp/PersonalHub",
                    "detail": "fast-forward only",
                },
                {
                    "schema_version": 1,
                    "event_id": "event-b",
                    "timestamp": "2026-09-18T00:01:00Z",
                    "action": "push",
                    "repo": "gernalix/MegaVault",
                    "branch": "main",
                    "project_id": 23,
                    "worktree": "/tmp/MegaVault",
                    "detail": "clean ahead-only checkout",
                },
            ]
            (state / autosync.ACTIVITY_LOG_FILE).write_text(
                "\n".join(json.dumps(event, sort_keys=True, separators=(",", ":")) for event in events) + "\n",
                encoding="utf-8",
            )

            (state / autosync.ACTIVITY_LOG_FILE).chmod(0o600)
            with mock.patch.object(autosync, "run", side_effect=AssertionError("unexpected Git")):
                self.assertEqual("archived:2", autosync.mirror_pending_activity(state, enabled=True))
                self.assertEqual("unchanged", autosync.mirror_pending_activity(state, enabled=True))
            with activity_archive.connect(state, readonly=True) as db:
                rows = db.execute("SELECT event_id,substr(timestamp,1,10) FROM events ORDER BY timestamp").fetchall()
                self.assertEqual(rows, [("event-a", "2026-09-17"), ("event-b", "2026-09-18")])
                self.assertEqual(activity_archive.verify(db, state), 2)
            self.assertFalse((state / autosync.ACTIVITY_DATA_STATE_FILE).exists())

    def test_both_legacy_data_repositories_are_excluded(self):
        for name in ("github-autosync-data", "fedora-context-data"):
            self.assertTrue(autosync.is_inactive_autosync_remote("https://github.com/gernalix/" + name))

    def test_legacy_activity_gets_stable_synthetic_event_id(self) -> None:
        legacy = {
            "timestamp": "2026-09-18T12:00:00Z",
            "action": "push",
            "repo": "gernalix/PersonalHub",
            "branch": "main",
            "project_id": 49,
            "worktree": "/tmp/PersonalHub",
            "detail": "legacy",
        }
        raw = json.dumps(legacy, sort_keys=True, separators=(",", ":"))
        first = autosync._normalize_activity_event(legacy, line_number=7, raw_line=raw)
        second = autosync._normalize_activity_event(legacy, line_number=7, raw_line=raw)
        self.assertEqual(first["event_id"], second["event_id"])
        self.assertTrue(str(first["event_id"]).startswith("legacy-"))
        self.assertEqual(1, first["schema_version"])




if __name__ == "__main__":
    unittest.main()
