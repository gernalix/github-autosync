"""Use local Git objects and intercept every attempted runtime deployment."""
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

import autosync_core as core


KEY = "gernalix/workflowy-importer"
SOURCE = "src/workflowy_importer/bridge.py"
PROJECT = '[project]\nname = "owner"\nversion = "1"\ndependencies = ["httpx"]\n'


class RuntimeDeployFilterTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.git("init", "-q", "-b", "main")
        self.base = self.commit({"deploy_runtime.py": "pass", SOURCE: "pass", "pyproject.toml": PROJECT})
        self.state = {KEY: self.base}
        self.attempts = 0
        self.failure = False
        real = core.run

        def guarded(cmd, cwd, **kwargs):
            self.assertEqual(self.root, cwd)
            if cmd == ["python3", "deploy_runtime.py"]:
                self.attempts += 1
                return subprocess.CompletedProcess(cmd, int(self.failure), "", "")
            if cmd != ["git", "rev-parse", "--verify", "HEAD"]:
                self.assertEqual(cmd[:2], ["git", "--no-lazy-fetch"])
                self.assertIn(cmd[2], ("diff", "cat-file", "ls-tree"))
            return real(cmd, cwd, **kwargs)

        self.enterContext(mock.patch.object(core, "run", side_effect=guarded))

    def git(self, *args):
        return subprocess.check_output(
            ["git", "-c", "user.email=local@example.invalid", "-c", "user.name=fixture",
             "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", *args],
            cwd=self.root, text=True,
        ).strip()

    def commit(self, files):
        for path, content in files.items():
            target = self.root / path
            if content is None:
                target.unlink()
            else:
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-qm", "change")
        return self.git("rev-parse", "HEAD")

    def check(self, dry=False):
        return core.deploy_runtime_if_needed(KEY, self.root, self.state, dry_run=dry)[0]

    def test_metadata_keeps_actual_receipt_then_deploys_new_runtime_once(self):
        self.commit({"docs/manual.md": "v2", "tests/test_bridge.py": "pass",
                     "project-capsule.yaml": "v2", "deploy/systemd/test.conf.example": "sample"})
        self.assertEqual(self.check(), "runtime_unchanged")
        self.commit({"pyproject.toml": PROJECT.replace('"1"', '"2"')})
        self.assertEqual(self.check(), "runtime_unchanged")
        self.assertEqual(self.state[KEY], self.base)
        head = self.commit({SOURCE: "print(2)"})
        self.assertEqual(self.check(dry=True), "would_deploy")
        self.assertEqual(self.attempts, 0)
        self.assertEqual(self.check(), "deployed")
        self.assertEqual(self.check(), "up_to_date")
        self.assertEqual(self.attempts, 1)
        self.assertEqual(self.state[KEY], head)

    def test_failed_runtime_change_then_documentation_still_retries(self):
        self.commit({SOURCE: "print(2)"})
        self.failure = True
        self.assertEqual(self.check(), "failed")
        self.assertEqual(self.state[KEY], self.base)
        head = self.commit({"README.md": "instructions"})
        self.failure = False
        self.assertEqual(self.check(), "deployed")
        self.assertEqual(self.state[KEY], head)
        self.assertEqual(self.attempts, 2)

    def test_reverted_change_is_not_a_runtime_difference(self):
        self.commit({SOURCE: "print(2)"})
        self.commit({SOURCE: "pass", "README.md": "new"})
        self.assertEqual(self.check(), "runtime_unchanged")
        self.assertEqual(self.attempts, 0)

    def test_units_entrypoint_dependencies_and_removals(self):
        for path, body in (
            ("deploy/systemd/bridge.service", "service"), ("deploy/systemd/job.timer", "timer"),
            ("deploy/systemd/reload.path", "path"), ("deploy/systemd/bridge.service", None),
            ("deploy_runtime.py", "print(2)"), ("pyproject.toml", PROJECT.replace("httpx", "httpx>=1")),
            ("pyproject.toml", None), ("pyproject.toml", PROJECT), (SOURCE, None),
        ):
            with self.subTest(path=path):
                self.commit({path: body})
                self.assertEqual(self.check(), "deployed")

    def test_runtime_rename_outside_package_is_detected(self):
        self.commit({SOURCE: None, "docs/example.py": "pass"})
        self.assertEqual(self.check(), "deployed")

    def test_unavailable_evidence_blocks_without_marking_or_restarting(self):
        self.commit({"pyproject.toml": "invalid ="})
        for revision in (self.base, "--help", "0" * 40):
            self.state[KEY] = revision
            self.assertEqual(self.check(), "failed")
            self.assertEqual(self.state[KEY], revision)
        self.state[KEY] = self.base
        self.commit({"deploy_runtime.py": None})
        self.assertEqual(self.check(), "failed")
        self.assertEqual(self.attempts, 0)
