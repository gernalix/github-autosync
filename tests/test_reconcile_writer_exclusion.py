"""Contention with local writers never turns into a second checkout writer."""
from contextlib import redirect_stdout
import fcntl
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest import mock

import autosync_core as core
import repo_single_writer as writer


class WriterExclusionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.state = self.root / "state"
        self.enterContext(mock.patch.object(core, "bootstrap_repo_integrator_runtime"))
        self.mv_lock = self.root / "canonical-update.lock"
        self.enterContext(mock.patch.object(core, "CANONICAL_UPDATE_LOCK", self.mv_lock))
        self.enterContext(mock.patch.object(writer, "STATE_ROOT", self.root / "writers"))
        self.repos = [dict(name=name, url=f"https://github.com/gernalix/{name}",
                           default_branch=branch, archived="0", pushed_at="new")
                      for name, branch in (("MegaVault", "master"), ("workflowy-importer", "main"))]
        self.inventory = [dict(slug=r["name"], worktree=str(self.root/r["name"]), remote_url=r["url"],
                               branch=r["default_branch"]) for r in self.repos]
        for r in self.repos:
            (self.root/r["name"]).mkdir()
        self.enterContext(mock.patch.object(core, "megavault_inventory", return_value=self.inventory))
        self.enterContext(mock.patch.object(core, "github_repos", return_value=self.repos))
        self.enterContext(mock.patch.object(core, "git_repo_matches_remote", return_value=True))
        self.enterContext(mock.patch.object(core, "megavault_registered_remotes", return_value=set()))
        self.register = self.enterContext(mock.patch.object(core, "register_in_megavault",
                                                            return_value={"validation": "not_needed"}))
        self.sync = self.enterContext(mock.patch.object(core, "sync_changed_repo", return_value=("up_to_date", None)))
        self.deploy = self.enterContext(mock.patch.object(core, "deploy_runtime_if_needed",
                                                          return_value=("not_applicable", "")))
        self.audit = self.enterContext(mock.patch.object(core, "audit_worktree", return_value=([], False)))
        self.guard = self.enterContext(mock.patch.object(writer, "ensure_guard"))
        self.enterContext(mock.patch.object(core, "run", side_effect=AssertionError("unexpected Git or network")))

    def reconcile(self, manual=False):
        args = core.build_parser().parse_args([
            "--projects-dir", str(self.root), "--state-dir", str(self.state),
            "--megavault", str(self.root / "MegaVault"), "--no-data-mirror", "--json",
            "reconcile-all" if manual else "run",
        ])
        out = io.StringIO()
        with redirect_stdout(out):
            code = core.command_run(args)
        self.assertEqual(code, 2 if manual else 0)
        return json.loads(out.getvalue())

    def test_updater_busy_skips_only_megavault_and_preserves_retry(self):
        core.save_repo_state(self.state, {"MegaVault": "old"})
        with self.mv_lock.open("a") as updater:
            fcntl.flock(updater, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.reconcile()
            self.assertEqual(result["status"], "deferred")
            self.assertEqual(result["reconcile_issues"][0]["kind"], "writer_busy")
            self.assertEqual([x.args[0]["name"] for x in self.sync.call_args_list], ["workflowy-importer"])
            self.assertEqual(self.register.call_args.args[2], [])
            self.assertEqual(core.load_repo_state(self.state)["MegaVault"], "old")
        self.repos.pop()
        self.inventory.pop()
        self.assertEqual(self.reconcile()["status"], "ok")
        self.assertEqual(self.sync.call_args.args[0]["name"], "MegaVault")
        self.assertEqual(core.load_repo_state(self.state)["MegaVault"], core.repo_fingerprint(self.repos[0]))

    def test_task_lock_covers_audit_deploy_and_hook_repair(self):
        core.save_repo_state(self.state, {"workflowy-importer": core.repo_fingerprint(self.repos[1])})
        with writer.RepoLock("gernalix/workflowy-importer"):
            result = self.reconcile(manual=True)
            self.assertEqual(result["deferred"], 1)
            self.assertEqual(self.sync.call_count, 1)
            self.guard.assert_called_once()
            self.assertEqual(self.guard.call_args.args[0], self.root / "MegaVault")
            self.assertEqual([x.args[0] for x in self.deploy.call_args_list], ["gernalix/MegaVault"])
            self.repos.pop()
            self.assertEqual(self.reconcile(manual=True)["status"], "deferred")
            self.audit.assert_not_called()

    def test_matching_fingerprint_cannot_bypass_busy_writer(self):
        self.repos.pop()
        self.inventory.pop()
        core.save_repo_state(self.state, {"MegaVault": core.repo_fingerprint(self.repos[0])})
        with writer.RepoLock("gernalix/megavault"):
            self.assertEqual(self.reconcile()["deferred"], 1)
            self.sync.assert_not_called()
            self.deploy.assert_not_called()
            self.audit.assert_not_called()

    def test_inventory_fallback_respects_external_lock(self):
        self.repos.pop(0)
        with self.mv_lock.open("a") as updater:
            fcntl.flock(updater, fcntl.LOCK_EX | fcntl.LOCK_NB)
            result = self.reconcile()
            self.assertEqual(result["status"], "deferred")
            self.assertEqual(result["reconcile_issues"][0]["kind"], "writer_busy")
            self.audit.assert_not_called()
            self.assertEqual(self.register.call_args.args[2], [])
            self.assertEqual(self.sync.call_args.args[0]["name"], "workflowy-importer")

    def test_release_on_exception(self):
        self.sync.side_effect = RuntimeError("interrupted")
        with self.assertRaises(core.AutosyncError):
            self.reconcile()
        for path in (self.mv_lock, writer.RepoLock("gernalix/MegaVault").path):
            with path.open("a") as other:
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def test_held_through_deploy_and_released_before_registration(self):
        def verify(path, busy):
            with path.open("a") as other:
                try:
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    acquired = True
                except BlockingIOError:
                    acquired = False
                self.assertEqual(not acquired, busy)

        def deployment(repository, *args, **kwargs):
            self.assertIn(repository, {"gernalix/MegaVault", "gernalix/workflowy-importer"})
            verify(writer.RepoLock(repository).path, True)
            verify(self.mv_lock, repository == "gernalix/MegaVault")
            return "not_applicable", ""

        def registration(*args, **kwargs):
            for r in self.repos:
                verify(writer.RepoLock("gernalix/" + r["name"]).path, False)
            verify(self.mv_lock, False)
            return {"validation": "not_needed"}

        self.deploy.side_effect = deployment
        self.register.side_effect = registration
        self.assertEqual(self.reconcile()["status"], "ok")
        self.assertEqual(self.deploy.call_count, 2)
