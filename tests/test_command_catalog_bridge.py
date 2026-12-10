import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import command_catalog_bridge as bridge


class CommandCatalogBridgeTests(unittest.TestCase):
    def manifest(self, root: Path) -> None:
        path = root / ".megavault/commands-v1.json"
        path.parent.mkdir(parents=True)
        path.write_text('{"project_id":92}\n', encoding="utf-8")

    def result(self, code: int = 0, payload: dict | None = None):
        return mock.Mock(returncode=code, stdout=json.dumps(payload or {"status": "PASS"}), stderr="")

    def test_absent_manifest_is_not_applicable(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual("not-applicable", bridge.prepare(Path(tmp), "owner/repo", "a" * 40)["status"])

    @mock.patch("command_catalog_bridge._run")
    def test_prepare_uses_relative_manifest_and_durable_outbox(self, run):
        run.return_value = self.result()
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as state:
            root = Path(tmp); self.manifest(root)
            result = bridge.prepare(root, "owner/repo", "a" * 40, state_root=Path(state))
            self.assertEqual("ready", result["status"])
            self.assertEqual(92, result["project_id"])
            self.assertTrue(result["outbox"].endswith("owner_repo/" + "a" * 40))
            self.assertIn(".megavault/commands-v1.json", run.call_args_list[0].args)
            self.assertIn(".megavault/commands-v1.json", run.call_args_list[1].args)

    @mock.patch("command_catalog_bridge._run")
    def test_validation_failure_blocks_before_emit(self, run):
        run.return_value = self.result(2)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp); self.manifest(root)
            result = bridge.prepare(root, "owner/repo", "b" * 40)
            self.assertEqual({"status": "blocked", "reason": "manifest-validation-failed"}, result)
            self.assertEqual(1, run.call_count)

    @mock.patch("command_catalog_bridge._run_version")
    @mock.patch("command_catalog_bridge._run")
    def test_publish_ingests_reconciles_and_registers_version(self, run, run_version):
        run.side_effect = [self.result(), self.result(payload={"status": "PASS", "commands": []})]
        run_version.return_value = self.result(payload={"versione": 2})
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as out:
            root = Path(tmp); self.manifest(root)
            Path(out, "CE-one.json").write_text("{}", encoding="utf-8")
            prepared = {"status": "ready", "repo": "owner/repo", "worktree": str(root),
                        "outbox": out, "events": 1, "project_id": 92, "merge_sha": "c" * 40}
            with mock.patch.object(bridge, "_canonical_tip", return_value="c" * 40):
                result = bridge.publish(prepared)
            self.assertEqual("pass", result["status"])
            self.assertEqual("ingest", run.call_args_list[0].args[2])
            self.assertEqual("reconcile", run.call_args_list[1].args[2])
            run_version.assert_called_once()

    def test_superseded_readback_requires_integrated_history_and_current_canonical_receipt(self):
        import test_repo_single_writer as fixtures
        import repo_single_writer as writer
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);repo,remote=fixtures.SingleWriterTests().make_repo(root/'git')
            self.manifest(repo)
            fixtures.git(['add','.megavault/commands-v1.json'],repo);fixtures.git(['commit','-m','original manifest'],repo)
            old=writer._ok(repo,'rev-parse','HEAD')
            (repo/'.megavault/commands-v1.json').write_text('{"project_id":92,"revision":2}')
            fixtures.git(['commit','-am','new manifest'],repo);fixtures.git(['push','origin','main'],repo)
            tip=writer._ok(repo,'rev-parse','HEAD')
            prepared={'repo':'owner/repo','worktree':str(repo),'project_id':92,'merge_sha':old}
            def reconcile(cli,worktree,*args):
                self.assertEqual(json.loads(Path(args[-1]).read_text())['revision'],2)
                return self.result(payload={'status':'PASS','project_id':92})
            with mock.patch.object(writer,'_repo_slug',return_value='owner/repo'),mock.patch.object(bridge,'_run',side_effect=reconcile):
                self.assertEqual(bridge.current_canonical_readback(prepared,Path('cli'))['canonical_sha'],tip)
                self.assertIsNone(bridge.current_canonical_readback({**prepared,'merge_sha':'b'*40},Path('cli')))
            with mock.patch.object(writer,'_repo_slug',return_value='owner/repo'),mock.patch.object(bridge,'_run',return_value=self.result(2)):
                self.assertIsNone(bridge.current_canonical_readback(prepared,Path('cli')))

    def test_advanced_canonical_manifest_is_verified_before_any_ingest(self):
        import test_repo_single_writer as fixtures
        import repo_single_writer as writer

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _ = fixtures.SingleWriterTests().make_repo(root / "git")
            self.manifest(repo)
            fixtures.git(["add", str(bridge.MANIFEST)], repo)
            fixtures.git(["commit", "-m", "original manifest"], repo)
            old = writer._ok(repo, "rev-parse", "HEAD")
            old_checkout = root / "historical"
            fixtures.git(["worktree", "add", "--detach", str(old_checkout), old], repo)
            (repo / bridge.MANIFEST).write_text('{"project_id":92,"revision":2}', encoding="utf-8")
            fixtures.git(["commit", "-am", "current manifest"], repo)
            fixtures.git(["push", "origin", "main"], repo)
            tip = writer._ok(repo, "rev-parse", "HEAD")
            prepared = {"status": "ready", "repo": "owner/repo", "worktree": str(old_checkout),
                        "outbox": str(root / "outbox"), "events": 1, "project_id": 92,
                        "merge_sha": old}

            def readback(cli, worktree, operation, flag, manifest):
                self.assertEqual((operation, flag), ("reconcile", "--manifest"))
                self.assertEqual(json.loads(Path(manifest).read_text())["revision"], 2)
                return self.result(0 if registry_current else 2, {"status": "PASS", "project_id": 92})

            for registry_current in (True, False):
                with (self.subTest(registry_current=registry_current),
                      mock.patch.object(writer, "_repo_slug", return_value="owner/repo"),
                      mock.patch.object(bridge, "_run", side_effect=readback) as run,
                      mock.patch.object(bridge, "_run_version") as version):
                    result = bridge.publish(prepared)
                    run.assert_called_once()
                    version.assert_not_called()
                if registry_current:
                    self.assertEqual(result["status"], "pass")
                    self.assertEqual(result["superseded_by"], tip)
                    self.assertEqual(result["version"], {"status": "superseded"})
                else:
                    self.assertEqual(result, {"status": "pending", "reason": "canonical-catalog-unverified",
                                              "outbox": prepared["outbox"]})

    def test_unchanged_catalog_recovers_only_with_verified_current_version_registration(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);self.manifest(root)
            prepared={'status':'ready','repo':'owner/repo','worktree':str(root),'outbox':str(root/'outbox'),
                      'events':1,'project_id':92,'merge_sha':'a'*40}
            current={'canonical_sha':'b'*40,'readback':{'status':'PASS','project_id':92},'same_manifest':True}
            for latest_ok in (True,False):
                with (self.subTest(latest_ok=latest_ok),
                      mock.patch.object(bridge, '_canonical_tip', return_value='b'*40),
                      mock.patch.object(bridge, '_run') as run,
                      mock.patch.object(bridge, 'current_canonical_readback', return_value=current),
                      mock.patch.object(bridge, '_run_version',
                                        return_value=self.result(0 if latest_ok else 2, {'versione':7})) as version):
                    result=bridge.publish(prepared)
                    run.assert_not_called()
                self.assertEqual([call.args[-1] for call in version.call_args_list],['b'*40])
                self.assertEqual(result['status'],'pass' if latest_ok else 'pending')
                if latest_ok:
                    self.assertEqual(result['version'],{'versione':7})
                    self.assertEqual(result['superseded_by'],'b'*40)

    def test_version_failure_without_current_canonical_proof_remains_pending(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);self.manifest(root)
            prepared={'status':'ready','repo':'owner/repo','worktree':str(root),'outbox':str(root/'outbox'),
                      'events':1,'project_id':92,'merge_sha':'a'*40}
            with (mock.patch.object(bridge, '_canonical_tip', return_value='a'*40),
                  mock.patch.object(bridge, '_run', side_effect=[self.result(), self.result()]),
                  mock.patch.object(bridge, 'current_canonical_readback', return_value=None),
                  mock.patch.object(bridge, '_run_version', return_value=self.result(2)) as version):
                result=bridge.publish(prepared)
            self.assertEqual(result['status'],'pending');version.assert_called_once()

    def test_unverified_canonical_ref_blocks_before_ingest(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.manifest(root)
            prepared = {"status": "ready", "repo": "owner/repo", "worktree": str(root),
                        "outbox": str(root / "outbox"), "events": 1, "project_id": 92,
                        "merge_sha": "a" * 40}
            with (mock.patch.object(bridge, "_canonical_tip", return_value=None),
                  mock.patch.object(bridge, "_run") as run,
                  mock.patch.object(bridge, "_run_version") as version):
                result = bridge.publish(prepared)
            self.assertEqual(result, {"status": "pending", "reason": "canonical-ref-unverified",
                                      "outbox": prepared["outbox"]})
            run.assert_not_called()
            version.assert_not_called()

    @mock.patch("command_catalog_bridge._run")
    def test_publish_preserves_outbox_on_ingest_failure(self, run):
        run.return_value = self.result(1)
        with tempfile.TemporaryDirectory() as tmp, tempfile.TemporaryDirectory() as out:
            root = Path(tmp); self.manifest(root)
            prepared = {"status": "ready", "repo": "owner/repo", "worktree": str(root),
                        "outbox": out, "events": 1, "project_id": 92, "merge_sha": "d" * 40}
            with mock.patch.object(bridge, "_canonical_tip", return_value="d" * 40):
                result = bridge.publish(prepared)
            self.assertEqual("pending", result["status"])
            self.assertEqual("event-ingest-failed", result["reason"])


if __name__ == "__main__":
    unittest.main()
