from __future__ import annotations

from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import json
import subprocess
import unittest
from unittest import mock

import github_autosync as autosync


ROOT = Path(__file__).resolve().parents[1]


class ReconcileRuntimeTests(unittest.TestCase):
    def test_relation_policy(self) -> None:
        for ahead, behind, expected in ((0, 0, "synced"), (1, 0, "ahead"), (0, 3, "behind"), (2, 4, "diverged")):
            with self.subTest(ahead=ahead, behind=behind):
                self.assertEqual(expected, autosync.classify_relation(ahead, behind))

    def test_human_output_is_short_and_json_flag_is_available(self) -> None:
        payload = {"managed_repos": ["one", "two"], "issues": 1, "updated": 1, "pushed": 0,
                   "auto_pushed": 0, "reconcile_issues": [{"repo": "two", "kind": "rebase_conflict"}]}
        output = StringIO()
        with redirect_stdout(output):
            autosync._print_human_summary(payload)
        lines = output.getvalue().splitlines()
        self.assertEqual(3, len(lines))
        self.assertIn("2 repo", lines[0])
        self.assertNotIn("rebase_conflict", output.getvalue())
        self.assertTrue(autosync.build_parser().parse_args(["--json", "reconcile-all"]).json)
        payload["dry_run"] = True
        output = StringIO()
        with redirect_stdout(output):
            autosync._print_human_summary(payload)
        self.assertIn("verifica di 2 repo", output.getvalue())
        self.assertNotIn("Aggiornati", output.getvalue())

    def test_repo_discovery_prefers_rest_and_filters_owner(self) -> None:
        rest_payload = [[
            {
                "name": "one",
                "html_url": "https://github.com/gernalix/one",
                "default_branch": "main",
                "pushed_at": "2026-09-20T00:00:00Z",
                "archived": False,
                "owner": {"login": "gernalix"},
            },
            {
                "name": "foreign",
                "html_url": "https://github.com/other/foreign",
                "default_branch": "main",
                "pushed_at": "2026-09-20T00:00:00Z",
                "archived": False,
                "owner": {"login": "other"},
            },
        ]]
        completed = __import__("subprocess").CompletedProcess(
            [], 0, stdout=__import__("json").dumps(rest_payload), stderr=""
        )
        with mock.patch.object(autosync, "run", return_value=completed) as runner:
            rows = autosync.github_repos("gernalix")
        self.assertEqual(["one"], [row["name"] for row in rows])
        self.assertEqual("main", rows[0]["default_branch"])
        self.assertEqual("gh", runner.call_args.args[0][0])
        self.assertEqual("api", runner.call_args.args[0][1])

    def test_repo_discovery_falls_back_to_graphql_when_rest_fails(self) -> None:
        rest_failure = subprocess.CompletedProcess([], 1, stdout="", stderr="HTTP 502")
        graphql = subprocess.CompletedProcess(
            [],
            0,
            stdout=json.dumps([
                {
                    "name": "one",
                    "url": "https://github.com/gernalix/one",
                    "defaultBranchRef": {"name": "main"},
                    "pushedAt": "2026-09-20T00:00:00Z",
                    "isArchived": False,
                }
            ]),
            stderr="",
        )
        with mock.patch.object(autosync, "run", side_effect=[rest_failure, graphql]) as runner:
            rows = autosync.github_repos("gernalix")
        self.assertEqual(["one"], [row["name"] for row in rows])
        self.assertEqual(2, runner.call_count)
        self.assertEqual("api", runner.call_args_list[0].args[0][1])
        self.assertEqual("repo", runner.call_args_list[1].args[0][1])

    def test_retry_only_reads_metadata_and_preserves_owner_filter(self):
        errors = [
            subprocess.CompletedProcess([], 1, "partial", "read: connection reset by peer"),
            subprocess.CompletedProcess([], 1, "partial", "TLS handshake timeout"),
        ]
        payload = [[{"name": name, "html_url": f"https://github.com/{owner}/{name}",
                     "owner": {"login": owner}} for name, owner in (("one", "gernalix"), ("two", "other"))]]
        with (
            mock.patch.object(autosync, "run", side_effect=[*errors, subprocess.CompletedProcess(
                [], 0, json.dumps(payload), "")]) as run,
            mock.patch.object(autosync.time, "sleep") as sleep,
        ):
            rows = autosync.github_repos("gernalix")
        self.assertEqual([item["name"] for item in rows], ["one"])
        sleep.assert_called_once_with(5)
        commands = [call.args[0] for call in run.call_args_list]
        self.assertEqual([cmd[:2] for cmd in commands], [["gh", "api"], ["gh", "repo"], ["gh", "api"]])
        self.assertEqual(commands[0], commands[2])
        self.assertEqual([call.kwargs["timeout"] for call in run.call_args_list], [120, 120, 20])

    def test_access_quota_and_malformed_output_get_no_extra_request(self):
        transient = subprocess.CompletedProcess([], 1, "", "error connecting to api.github.com")
        for message, expected in (
            ("HTTP 429: retry later", "rate_limit"), ("HTTP 403: rate limit", "rate_limit"),
            ("HTTP 401: bad credentials", "access"), ("op-credential: i/o timeout", "access"),
            ("1Password i/o timeout", "access"),
            ("TLS certificate problem", "access"), ("cancelled", "command"), ("", "invalid_response"),
        ):
            failure = subprocess.CompletedProcess([], 1 if message else 0, "not json", message)
            for order in ([failure, transient], [transient, failure]):
                with (
                    self.subTest(message=message),
                    mock.patch.object(autosync, "run", side_effect=order) as run,
                    mock.patch.object(autosync.time, "sleep") as sleep,
                    self.assertRaisesRegex(autosync.AutosyncError, "^github_repo_list_failed$") as err,
                ):
                    autosync.github_repos("gernalix")
                self.assertIn(expected, err.exception.causes)
                stop_first = order[0] is failure and expected in {"access", "rate_limit"}
                self.assertEqual(run.call_count, 1 if stop_first else 2)
                sleep.assert_not_called()

    def test_manual_listing_keeps_explicit_fallback_after_access_error(self):
        denied = subprocess.CompletedProcess([], 1, "", "HTTP 401")
        empty = subprocess.CompletedProcess([], 0, "[]", "")
        with mock.patch.object(autosync, "run", side_effect=[denied, empty]) as run:
            self.assertEqual(autosync.github_repos("gernalix", retry_transport=False), [])
            self.assertEqual(run.call_count, 2)

    def test_no_retry_when_budget_exhausted_or_manual(self):
        transient = subprocess.CompletedProcess([], 1, "", "HTTP 503")
        for manual, elapsed in ((False, 237), (True, 1)):
            with (
                self.subTest(manual=manual),
                mock.patch.object(autosync, "run", return_value=transient) as run,
                mock.patch.object(autosync.time, "monotonic", side_effect=[0, 0, 118, elapsed]),
                mock.patch.object(autosync.time, "sleep") as sleep,
                self.assertRaises(autosync.AutosyncError),
            ):
                autosync.github_repos("gernalix", retry_transport=not manual)
            self.assertEqual(run.call_count, 2)
            sleep.assert_not_called()

    def test_deadline_is_rechecked_after_backoff(self):
        transient = subprocess.CompletedProcess([], 1, "", "context deadline exceeded")
        for after, calls in ((239, 3), (242, 2)):
            with (
                self.subTest(after=after),
                mock.patch.object(autosync, "run", return_value=transient) as run,
                mock.patch.object(autosync.time, "monotonic", side_effect=[0, 0, 115, 233, after]),
                mock.patch.object(autosync.time, "sleep") as sleep,
                self.assertRaises(autosync.AutosyncError),
            ):
                autosync.github_repos("gernalix")
            sleep.assert_called_once_with(5)
            self.assertEqual(run.call_count, calls)
            if calls == 3:
                self.assertEqual(run.call_args.kwargs["timeout"], 1)

    def test_timed_out_read_can_use_graphql_but_manual_timeout_stops(self):
        timeout = subprocess.TimeoutExpired(["gh"], 120, output="private")
        with mock.patch.object(autosync, "run", side_effect=[
            timeout, subprocess.CompletedProcess([], 0, "[]", "")]) as run:
            self.assertEqual(autosync.github_repos("gernalix"), [])
            self.assertEqual(run.call_count, 2)
        with mock.patch.object(autosync, "run", side_effect=timeout) as run:
            with self.assertRaises(subprocess.TimeoutExpired):
                autosync.github_repos("gernalix", retry_transport=False)
            run.assert_called_once()

    def test_exhausted_reads_keep_failure_private_and_do_not_run_sync(self):
        import tempfile
        from contextlib import redirect_stderr

        transient = subprocess.CompletedProcess([], 1, "private partial data", "HTTP 502 private details")
        for as_json in (False, True):
            log = StringIO()
            with (
                self.subTest(as_json=as_json),
                tempfile.TemporaryDirectory() as root,
                mock.patch.dict(autosync.os.environ, {"INVOCATION_ID": "fixture"}),
                mock.patch.object(autosync, "megavault_inventory", return_value=[]),
                mock.patch.object(autosync, "sync_changed_repo") as sync,
                mock.patch.object(autosync, "audit_inventory") as audit,
                mock.patch.object(autosync, "run", return_value=transient) as run,
                mock.patch.object(autosync.time, "sleep"),
                redirect_stderr(log),
            ):
                flags = ["--json"] if as_json else []
                code = autosync.main([*flags, "--state-dir", root, "--no-telegram", "--no-data-mirror", "run"])
            self.assertEqual(code, 75)
            self.assertEqual(run.call_count, 3)
            sync.assert_not_called()
            audit.assert_not_called()
            self.assertNotIn("private", log.getvalue())
            if as_json:
                self.assertEqual(json.loads(log.getvalue()), {"error": "github_repo_list_failed", "status": "error"})
            else:
                self.assertIn("transport, transport, transport", log.getvalue())

    def test_units_run_single_calendar_scheduler(self) -> None:
        service = (ROOT / "systemd/github-autosync.service").read_text()
        timer = (ROOT / "systemd/github-autosync.timer").read_text()
        self.assertIn(
            "ExecStart=/usr/bin/python3 /home/daniele/projects/github-autosync/github_autosync.py run",
            service,
        )
        self.assertNotIn("ExecStart=/home/daniele/.local/bin/github-reconcile", service)
        self.assertIn("TimeoutStartSec=10min", service)
        self.assertEqual([x for x in timer.splitlines() if x.startswith("OnCalendar=")],
                         ["OnCalendar=*-*-* *:42:55"])
        self.assertIn("Persistent=true", timer)
        self.assertIn("AccuracySec=1s", timer)

    def test_systemd_runtime_refresh_detects_missing_or_stale_unit(self) -> None:
        import tempfile

        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp)
            self.assertTrue(autosync._systemd_runtime_needs_refresh(target))
            source = ROOT / "systemd"
            for name in autosync.SYSTEMD_RUNTIME_UNITS:
                (target / name).write_bytes((source / name).read_bytes())
            self.assertFalse(autosync._systemd_runtime_needs_refresh(target))
            (target / "github-autosync.service").write_text("stale\n", encoding="utf-8")
            self.assertTrue(autosync._systemd_runtime_needs_refresh(target))

    def test_no_automatic_destructive_git_commands(self) -> None:
        code = (ROOT / "autosync_core.py").read_text()
        for forbidden in ("reset --hard", "clean -fd", "--force-with-lease", "git push --force"):
            self.assertNotIn(forbidden, code)


if __name__ == "__main__":
    unittest.main()
