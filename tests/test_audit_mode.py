from __future__ import annotations

import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock
import subprocess

import autosync_core as autosync
import local_drift
import repository_policy as policy
import runtime_watchdog as watchdog


class AuditModeTests(unittest.TestCase):
    def test_inactive_identities_are_exact(self):
        for remote in (
            "git@github.com:GernaliX/Codex-Roadmap.git",
            "ssh://git@github.com/gernalix/datasette5.git/",
            "https://github.com/gernalix/chrome-codex-switcher",
            "https://github.com/gernalix/chatgpt-browser-support-clean",
        ):
            self.assertTrue(policy.is_inactive_autosync_remote(remote))
        self.assertFalse(policy.is_inactive_autosync_remote("https://github.com/example/codex-roadmap"))
        self.assertFalse(policy.is_inactive_autosync_remote("https://github.com/gernalix/datasette50"))
        self.assertFalse(policy.is_inactive_autosync_remote("https://example.test/gernalix/datasette5"))

    def test_mutating_commands_exclude_inactive_discovery_and_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            inactive = [
                ("chrome-codex-switcher", "chrome-codex-switcher"),
                ("codex-roadmap", "codex-roadmap"),
                ("datasette5", "datasette5"),
                ("chatgpt-rdc-supervisor", "chatgpt-browser-support-clean"),
            ]
            rows = [
                {"slug": slug, "remote_url": f"https://github.com/gernalix/{name}",
                 "worktree": str(root / slug), "project_id": num}
                for num, (slug, name) in enumerate(inactive)
            ]
            for row in rows:
                Path(row["worktree"]).mkdir()
            (root / "chatgpt-browser-support-clean").mkdir()
            discovered = [
                {"name": name, "url": row["remote_url"], "archived": "0"}
                for row, (_, name) in zip(rows, inactive)
            ]
            # Use explicit remote identity despite the registry alias, and keep
            # one inactive row absent from GitHub to exercise the fallback audit.
            discovered[-1]["name"] = inactive[-1][0]
            discovered.pop(2)
            for command in ("run", "reconcile-all"):
                args = autosync.build_parser().parse_args([
                    "--projects-dir", tmp, "--state-dir", str(root / "state"),
                    "--megavault", str(root / "mv"), "--no-data-mirror", command])
                with (
                    mock.patch.object(autosync, "bootstrap_repo_integrator_runtime"),
                    mock.patch.object(autosync, "megavault_inventory", return_value=rows),
                    mock.patch.object(autosync, "github_repos", return_value=discovered),
                    mock.patch.object(autosync, "audit_inventory", return_value=([], 0)) as audit,
                    mock.patch.object(autosync, "sync_changed_repo") as sync,
                    mock.patch.object(autosync, "deploy_runtime_if_needed") as deploy,
                    mock.patch.object(autosync.repo_single_writer, "ensure_guard") as guard,
                    mock.patch.object(autosync, "megavault_registered_remotes", return_value=set()),
                    mock.patch.object(autosync, "register_in_megavault",
                                      return_value={"validation": "not_needed", "deferred": 0}) as register,
                    contextlib.redirect_stdout(io.StringIO()),
                ):
                    self.assertEqual(0, autosync.command_run(args))
                self.assertEqual([], audit.call_args.args[0])
                self.assertEqual([], register.call_args.args[2])
                sync.assert_not_called()
                deploy.assert_not_called()
                guard.assert_not_called()

    def test_retired_deploy_denied_even_if_a_stale_contract_is_reintroduced(self):
        key = "gernalix/chrome-codex-switcher"
        with (
            mock.patch.dict(autosync.RUNTIME_DEPLOYERS, {key: ("bash", "install.sh")}),
            mock.patch.object(autosync, "run") as run,
        ):
            self.assertEqual(("not_applicable", ""), autosync.deploy_runtime_if_needed(
                key, Path("/unused"), {}, dry_run=False))
        run.assert_not_called()

    def test_autosync_audit_modes_do_not_enter_mutating_pipeline(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            state = root / "state"
            inventory = [{"slug": "workflowy-importer", "remote_url":
                          "https://github.com/gernalix/workflowy-importer",
                          "worktree": str(root / "fixture"), "branch": "main"}]
            for command, env in (("audit", ""), ("run", "audit"), ("reconcile-all", "audit")):
                args = autosync.build_parser().parse_args(["--state-dir", str(state), command])
                with (
                    mock.patch.dict(local_drift.os.environ, {local_drift.MODE_ENV: env}),
                    mock.patch.object(autosync, "megavault_inventory", return_value=inventory),
                    mock.patch.object(local_drift, "inspect_checkout", return_value={"status": "drift"}),
                    mock.patch.object(autosync, "bootstrap_repo_integrator_runtime") as bootstrap,
                    mock.patch.object(autosync, "github_repos") as network,
                    mock.patch.object(autosync, "sync_changed_repo") as sync,
                    mock.patch.object(autosync, "deploy_runtime_if_needed") as deploy,
                    mock.patch.object(autosync, "register_in_megavault") as register,
                    mock.patch.object(autosync, "mirror_pending_activity") as mirror,
                    contextlib.redirect_stdout(io.StringIO()) as out,
                ):
                    self.assertEqual(2 if command == "reconcile-all" else 0, autosync.command_run(args))
                self.assertFalse(state.exists())
                result = json.loads(out.getvalue())
                self.assertEqual("cached-local-refs", result["freshness"])
                self.assertFalse(result["mutation"])
                for side_effect in (bootstrap, network, sync, deploy, register, mirror):
                    side_effect.assert_not_called()

    def test_audit_reports_missing_upstream_without_changing_repo_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            worktree = Path(tmp)
            def git(*args):
                subprocess.run(["/usr/bin/git", *args], cwd=worktree, check=True, capture_output=True)
            git("init", "--initial-branch=main")
            git("config", "user.name", "Fixture")
            git("config", "user.email", "fixture@example.test")
            git("commit", "--allow-empty", "--message=fixture")
            remote = "https://github.com/gernalix/github-autosync"
            git("remote", "add", "origin", remote)
            (worktree / "dirty.txt").write_text("fixture")
            def snapshot():
                return {p.relative_to(worktree): p.read_bytes() for p in worktree.rglob("*") if p.is_file()}
            before = snapshot()
            report = local_drift.inspect_checkout(worktree, remote, "main")
            self.assertEqual({"status": "unknown", "reason": "cached-origin-upstream-unavailable",
                              "dirty": True}, report)
            self.assertEqual(before, snapshot())
            git("update-ref", "refs/remotes/origin/main", "HEAD")
            git("branch", "--set-upstream-to=origin/main")
            before = snapshot()
            self.assertEqual({"status": "drift", "dirty": True, "ahead": 0, "behind": 0},
                             local_drift.inspect_checkout(worktree, remote, "main"))
            self.assertEqual(before, snapshot())
            git("config", "filter.fixture.clean", "cat")
            before = snapshot()
            self.assertEqual({"status": "unknown", "reason": "external-filter-configured"},
                             local_drift.inspect_checkout(worktree, remote, "main"))
            self.assertEqual(before, snapshot())

    def test_watchdog_audit_and_environment_never_repair(self):
        for flags, env in ((["--audit-only"], ""), (["--repair"], "audit")):
            with (
                mock.patch.dict(local_drift.os.environ, {local_drift.MODE_ENV: env}),
                mock.patch.object(local_drift, "inspect_checkout", return_value={"status": "drift"}),
                mock.patch.object(watchdog, "repair") as repair,
                mock.patch.object(watchdog, "WatchdogLock") as lock,
                mock.patch.object(watchdog, "run", side_effect=[
                    subprocess.CompletedProcess([], 1, "disabled\n"),
                    subprocess.CompletedProcess([], 3, "inactive\n"),
                ]) as systemctl,
                contextlib.redirect_stdout(io.StringIO()) as out,
            ):
                self.assertEqual(0, watchdog.main(flags))
            self.assertFalse(json.loads(out.getvalue())["mutation"])
            self.assertEqual(["is-enabled", "is-active"], [c.args[0][2] for c in systemctl.call_args_list])
            lock.assert_not_called()
            repair.assert_not_called()

    def test_invalid_mode_fails_closed(self):
        with mock.patch.dict(local_drift.os.environ, {local_drift.MODE_ENV: "audti"}):
            with self.assertRaises(ValueError):
                local_drift.audit_requested()


if __name__ == "__main__":
    unittest.main()
