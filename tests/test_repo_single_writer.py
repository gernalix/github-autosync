from __future__ import annotations

import json
from contextlib import contextmanager
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

import repo_single_writer as writer


def git(args: list[str], cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )


def cp(code: int = 0, stdout: str = "", stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess([], code, stdout=stdout, stderr=stderr)


class SingleWriterTests(unittest.TestCase):
    @contextmanager
    def queued_prs(self, items, *, branch=None, head="abc123"):
        """Complete owned receipts for tests of queue order and check handling."""
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(writer, 'STATE_ROOT', Path(tmp)):
            infos = {}
            for item in items:
                repo, number = item['repo'], item['number']
                name = branch or f'task/{number}'
                record = writer._task_dir_for_slug(repo) / f'{number}.json'
                record.parent.mkdir(parents=True, exist_ok=True)
                record.write_text(json.dumps({'repo': repo, 'pr_number': number, 'status': 'queued',
                                              'branch': name, 'canonical_branch': 'main', 'head_sha': head,
                                              'repo_path': tmp, 'worktree': tmp}))
                infos[(repo, number)] = {'number': number, 'title': writer.PR_PREFIX + ' owned',
                    'state': 'OPEN', 'headRefName': name, 'headRefOid': head, 'baseRefName': 'main',
                    'isCrossRepository': False, 'headRepository': {'nameWithOwner': repo},
                    'headRepositoryOwner': {'login': repo.split('/')[0]}}
            with mock.patch.object(writer, '_retry_fingerprint', return_value=None), \
                 mock.patch.object(writer, '_redacted_source_policy', return_value=None):
                yield infos

    def test_pr_number_collision_prefers_unique_current_owner_and_rejects_ambiguity(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(writer,'STATE_ROOT',Path(tmp)):
            slug='gernalix/example';root=writer._task_dir_for_slug(slug);root.mkdir(parents=True)
            for task,status,repo in [('a-old','merged',slug),('b-other','active','gernalix/other'),('z-current','queued',slug)]:
                (root/(task+'.json')).write_text(json.dumps({'task_id':task,'repo':repo,'status':status,'pr_number':6}))
            selected=writer._task_by_pr(slug,6)
            self.assertEqual(selected[1]['task_id'],'z-current')
            (root/'another.json').write_text(json.dumps({'repo':slug,'status':'active','pr_number':6}))
            with self.assertRaisesRegex(RuntimeError,'ambiguous repository PR'):
                writer._task_by_pr(slug,6)
            self.assertIsNone(writer._task_by_pr(slug,7))

    def test_roadmap_code_uses_generic_allocation_and_retires_old_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            repo,_=self.make_repo(root/'git')
            hooks=repo/'.git/hooks'
            old=hooks/'reference-transaction'
            old.write_text('#!/usr/bin/env python3\n# roadmap-pull-authorization.json\nraise SystemExit(1)\n')
            old.chmod(0o755)
            with (mock.patch.object(writer,'_repo_slug',return_value=writer.ROADMAP_REPOSITORY),
                  mock.patch.object(writer,'STATE_ROOT',root/'state'),
                  mock.patch.object(writer,'WORKTREE_ROOT',root/'worktrees')):
                task=writer.start_task(repo,'code-test')
                self.assertTrue(Path(task['worktree']).is_dir())
                prior=hooks/'reference-transaction.pre-single-writer'
                self.assertTrue(prior.is_file())
                self.assertNotIn(str(prior),old.read_text())
                self.assertIn(writer.HOOK_MARKER,old.read_text())

    def test_same_task_id_requires_repository_identity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            for slug in ("gernalix_MegaVault", "gernalix_activity-watch-uploader"):
                path = state / slug / "tasks" / "620949.json"
                path.parent.mkdir(parents=True)
                path.write_text(json.dumps({
                    "task_id": "620949", "repo": slug.replace("_", "/", 1),
                    "status": "merged" if slug.endswith("MegaVault") else "active",
                    "repo_path": str(Path(tmp) / slug),
                }), encoding="utf-8")
            with mock.patch.object(writer, "STATE_ROOT", state):
                with self.assertRaisesRegex(RuntimeError, "ambiguous task id"):
                    writer.task_status_any("620949")
                with self.assertRaisesRegex(RuntimeError, "ambiguous task id"):
                    writer.finish_task_any("620949")
                selected = writer.task_status_any("620949", "gernalix/activity-watch-uploader")
                self.assertEqual("gernalix/activity-watch-uploader", selected["repo"])
                self.assertEqual("active", selected["status"])
                self.assertEqual(2, len(writer.all_task_statuses()))

    def test_retire_superseded_preserves_clean_historical_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _ = self.make_repo(root / "git")
            state, worktrees = root / "state", root / "worktrees"
            with (mock.patch.object(writer, "STATE_ROOT", state),
                  mock.patch.object(writer, "WORKTREE_ROOT", worktrees)):
                payload = writer.start_task(repo, "125435")
                task = Path(payload["worktree"])
                original_run = writer.run

                def no_pr(cmd, cwd=None, timeout=300):
                    if cmd[:3] == ["gh", "pr", "list"]:
                        return cp(stdout="[]")
                    return original_run(cmd, cwd, timeout)

                with mock.patch.object(writer, "run", side_effect=no_pr):
                    with self.assertRaisesRegex(RuntimeError, "canonical terminal evidence"):
                        writer.retire_superseded_task(repo, "125435", "")
                    (task / "local.txt").write_text("preserve\n", encoding="utf-8")
                    with self.assertRaisesRegex(RuntimeError, "worktree is dirty"):
                        writer.retire_superseded_task(repo, "125435", "prompt:125435 superseded")
                    (task / "local.txt").unlink()
                    retired = writer.retire_superseded_task(repo, "125435", "prompt:125435 superseded")
                    self.assertEqual("superseded", retired["status"])
                    self.assertTrue(task.is_dir())
                    with self.assertRaisesRegex(RuntimeError, "retired as superseded"):
                        writer.start_task(repo, "125435")

    def test_closed_pr_retirement_requires_exact_closed_and_integrated_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp);repo,_=self.make_repo(root/'git')
            with mock.patch.object(writer,'STATE_ROOT',root/'state'),mock.patch.object(writer,'WORKTREE_ROOT',root/'trees'):
                task=writer.start_task(repo,'closed-source');task.update(status='queued',pr_number=19)
                writer._atomic_json(writer._task_record(repo,'closed-source'),task)
                sha=writer._ok(repo,'rev-parse','HEAD');branch=task['branch'];original=writer.run
                response=dict(state='OPEN',headRefName=branch,headRefOid=sha,baseRefName=task['canonical_branch'],mergeCommit=None)
                def provider(args,cwd=None,timeout=300):
                    if args[:3]==['gh','pr','view']:return cp(stdout=json.dumps(response))
                    return original(args,cwd,timeout)
                options=dict(expected_head=sha,canonical_sha=sha,chat_id='01a15d5d-1567-7b20-915f-d9e72f0af83a',
                             reason='Reviewed source already integrated through replacement PR',scope_guard=lambda *args:None)
                with mock.patch.object(writer,'run',side_effect=provider):
                    with self.assertRaisesRegex(ValueError,'closed unmerged'):writer.retire_integrated_closed_task(task['repo'],branch,**options)
                    response['state']='CLOSED';response['headRefOid']='a'*40
                    with self.assertRaisesRegex(ValueError,'closed unmerged'):writer.retire_integrated_closed_task(task['repo'],branch,**options)
                    response['headRefOid']=sha
                    retired=writer.retire_integrated_closed_task(task['repo'],branch,**options)
                self.assertEqual(retired['pr_state'],'CLOSED');self.assertEqual(retired['status'],'superseded')
                self.assertTrue(Path(task['worktree']).is_dir())
                stored=json.loads(writer._task_record(repo,'closed-source').read_text())
                self.assertNotIn('merge_sha',stored);self.assertEqual(stored['status'],'superseded')

    def test_closed_source_with_two_integrated_identical_histories_preserves_true_closed_receipt(self):
        for failure in (None,'provider-not-integrated','contents-differ'):
            with self.subTest(failure=failure),tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp);repo,remote=self.make_repo(root/'git')
                with mock.patch.object(writer,'STATE_ROOT',root/'state'),mock.patch.object(writer,'WORKTREE_ROOT',root/'trees'):
                    task=writer.start_task(repo,'closed-split');tree=Path(task['worktree']);branch=task['branch']
                    (tree/'feature').write_text('tested contents');writer._ok(tree,'add','feature');writer._ok(tree,'commit','-m','original source')
                    provider_head=writer._ok(tree,'rev-parse','HEAD');writer._ok(tree,'push','origin',provider_head+':refs/heads/'+branch)
                    if failure=='contents-differ':
                        (tree/'later').write_text('different later contents');writer._ok(tree,'add','later')
                    writer._ok(tree,'commit','--amend','-m','local source history');local_head=writer._ok(tree,'rev-parse','HEAD')
                    writer._ok(tree,'push','origin',local_head+':refs/heads/fixture-local')
                    seed=root/'git/seed';writer._ok(seed,'fetch','origin')
                    if failure!='provider-not-integrated':writer._ok(seed,'merge','--no-ff','--no-edit','origin/'+branch)
                    writer._ok(seed,'merge','--no-ff','--no-edit','origin/fixture-local');writer._ok(seed,'push','origin','main')
                    canonical=writer._ok(seed,'rev-parse','HEAD')
                    task.update(status='queued',pr_number=19,head_sha=provider_head);writer._atomic_json(writer._task_record(repo,'closed-split'),task)
                    response=dict(state='CLOSED',headRefName=branch,headRefOid=provider_head,baseRefName='main',mergeCommit=None);original=writer.run
                    def provider(args,cwd=None,timeout=300):
                        if args[:3]==['gh','pr','view']:return cp(stdout=json.dumps(response))
                        return original(args,cwd,timeout)
                    options=dict(expected_head=local_head,canonical_sha=canonical,chat_id='01a15d5d-1567-7b20-915f-d9e72f0af83a',reason='Both source histories integrated by replacement PR',scope_guard=lambda *a:None)
                    with mock.patch.object(writer,'run',side_effect=provider):
                        if failure:
                            with self.assertRaises(ValueError):writer.retire_integrated_closed_task(task['repo'],branch,**options)
                        else:
                            result=writer.retire_integrated_closed_task(task['repo'],branch,**options)
                            self.assertEqual(result['source_head'],local_head);self.assertEqual(result['closed_pr_head'],provider_head)
                            self.assertEqual(result['status'],'superseded');self.assertEqual(result['pr_state'],'CLOSED')
                    stored=json.loads(writer._task_record(repo,'closed-split').read_text())
                    self.assertEqual(stored['status'],'queued' if failure else 'superseded');self.assertNotIn('merge_sha',stored)
                    self.assertEqual((tree/'feature').read_text(),'tested contents')

    def test_closed_equivalent_retirement_is_opt_in_and_checks_exact_path_bytes(self):
        for changed in (False, True):
            with self.subTest(changed=changed), tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp);repo,remote=self.make_repo(root/'git')
                with mock.patch.object(writer,'STATE_ROOT',root/'state'), mock.patch.object(writer,'WORKTREE_ROOT',root/'trees'):
                    task=writer.start_task(repo,'equivalent');tree=Path(task['worktree'])
                    (tree/'feature').write_text('first line\n')
                    writer._ok(tree,'add','feature');writer._ok(tree,'commit','-m','original')
                    head=writer._ok(tree,'rev-parse','HEAD');writer._ok(tree,'push','origin',head+':refs/heads/'+task['branch'])
                    seed=root/'git/seed';writer._ok(seed,'fetch','origin')
                    writer._ok(seed,'-c','user.name=Replacement','-c','user.email=replacement@example.invalid','cherry-pick',head)
                    if changed:
                        (seed/'feature').write_text('first  line\n')
                        writer._ok(seed,'add','feature');writer._ok(seed,'commit','-m','later whitespace change')
                    writer._ok(seed,'push','origin','main');canonical=writer._ok(seed,'rev-parse','HEAD')
                    task.update(status='queued',pr_number=19,head_sha=head);record=writer._task_record(repo,'equivalent');writer._atomic_json(record,task)
                    original=writer.run
                    def provider(args,cwd=None,timeout=300):
                        if args[:3]==['gh','pr','view']:return cp(stdout=json.dumps(dict(state='CLOSED',headRefName=task['branch'],headRefOid=head,baseRefName='main',mergeCommit=None)))
                        return original(args,cwd,timeout)
                    options=dict(expected_head=head,canonical_sha=canonical,chat_id='01a15d5d-1567-7b20-915f-d9e72f0af83a',reason='Reviewed equivalent replacement',scope_guard=lambda *a:None)
                    with mock.patch.object(writer,'run',side_effect=provider):
                        with self.assertRaises(ValueError):writer.retire_integrated_closed_task(task['repo'],task['branch'],**options)
                        if changed:
                            with self.assertRaisesRegex(ValueError,'exact affected-path'):writer.retire_integrated_closed_task(task['repo'],task['branch'],allow_patch_equivalent=True,**options)
                            self.assertEqual(json.loads(record.read_text())['status'],'queued')
                        else:
                            result=writer.retire_integrated_closed_task(task['repo'],task['branch'],allow_patch_equivalent=True,**options)
                            self.assertEqual(result['equivalence']['paths'],['feature'])
                            stored=json.loads(record.read_text());self.assertEqual(stored['status'],'superseded');self.assertNotIn('merge_sha',stored)
                    self.assertEqual((tree/'feature').read_text(),'first line\n')
                    self.assertEqual(writer._ok(remote,'rev-parse','refs/heads/'+task['branch']),head)

    def test_retire_superseded_rejects_unintegrated_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _ = self.make_repo(root / "git")
            with (mock.patch.object(writer, "STATE_ROOT", root / "state"),
                  mock.patch.object(writer, "WORKTREE_ROOT", root / "worktrees")):
                payload = writer.start_task(repo, "125435")
                task = Path(payload["worktree"])
                (task / "change.txt").write_text("unmerged\n", encoding="utf-8")
                self.assertEqual(0, git(["add", "change.txt"], task).returncode)
                self.assertEqual(0, git(["commit", "-m", "unmerged"], task).returncode)
                with self.assertRaisesRegex(RuntimeError, "unintegrated commits"):
                    writer.retire_superseded_task(repo, "125435", "prompt:125435 superseded")

    def make_repo(self, root: Path) -> tuple[Path, Path]:
        bare = root / "origin.git"
        seed = root / "seed"
        repo = root / "repo"
        self.assertEqual(0, git(["init", "--bare", str(bare)]).returncode)
        self.assertEqual(0, git(["clone", str(bare), str(seed)]).returncode)
        for path in (seed,):
            self.assertEqual(0, git(["config", "user.name", "Test"], path).returncode)
            self.assertEqual(0, git(["config", "user.email", "test@example.invalid"], path).returncode)
        (seed / "base.txt").write_text("base\n", encoding="utf-8")
        self.assertEqual(0, git(["add", "base.txt"], seed).returncode)
        self.assertEqual(0, git(["commit", "-m", "base"], seed).returncode)
        self.assertEqual(0, git(["branch", "-M", "main"], seed).returncode)
        self.assertEqual(0, git(["push", "-u", "origin", "main"], seed).returncode)
        self.assertEqual(0, git(["symbolic-ref", "HEAD", "refs/heads/main"], bare).returncode)
        self.assertEqual(0, git(["clone", str(bare), str(repo)]).returncode)
        self.assertEqual(0, git(["config", "user.name", "Test"], repo).returncode)
        self.assertEqual(0, git(["config", "user.email", "test@example.invalid"], repo).returncode)
        return repo, bare

    def test_guard_blocks_direct_main_commit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _ = self.make_repo(Path(tmp))
            writer.ensure_guard(repo, "main")
            (repo / "direct.txt").write_text("blocked\n", encoding="utf-8")
            self.assertEqual(0, git(["add", "direct.txt"], repo).returncode)
            commit = git(["commit", "-m", "direct main write"], repo)
            self.assertNotEqual(0, commit.returncode)
            self.assertIn("single-writer protected", commit.stderr)

    def test_remove_guard_restores_direct_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _ = self.make_repo(Path(tmp))
            writer.ensure_guard(repo, "main")
            removed = writer.remove_guard(repo)
            self.assertEqual("removed", removed["status"])
            (repo / "direct.txt").write_text("allowed\n", encoding="utf-8")
            self.assertEqual(0, git(["add", "direct.txt"], repo).returncode)
            commit = git(["commit", "-m", "direct writer"], repo)
            self.assertEqual(0, commit.returncode, commit.stderr)

    def test_remove_guard_restores_preexisting_reference_hook(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _ = self.make_repo(Path(tmp))
            hooks = Path(git(["rev-parse", "--git-common-dir"], repo).stdout.strip()) / "hooks"
            if not hooks.is_absolute():
                hooks = repo / hooks
            hooks.mkdir(parents=True, exist_ok=True)
            target = hooks / "reference-transaction"
            original = "#!/bin/sh\nexit 0\n"
            target.write_text(original, encoding="utf-8")
            target.chmod(0o755)
            writer.ensure_guard(repo, "main")
            removed = writer.remove_guard(repo)
            self.assertEqual("restored-prior", removed["status"])
            self.assertEqual(original, target.read_text(encoding="utf-8"))

    def test_authorized_writer_can_fast_forward_main(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo, _ = self.make_repo(Path(tmp))
            writer.ensure_guard(repo, "main")
            self.assertEqual(0, git(["checkout", "-b", "task/demo"], repo).returncode)
            (repo / "task.txt").write_text("task\n", encoding="utf-8")
            self.assertEqual(0, git(["add", "task.txt"], repo).returncode)
            self.assertEqual(0, git(["commit", "-m", "task"], repo).returncode)
            new = git(["rev-parse", "HEAD"], repo).stdout.strip()
            self.assertEqual(0, git(["checkout", "main"], repo).returncode)
            old = git(["rev-parse", "HEAD"], repo).stdout.strip()
            auth = writer.authorize_ref_update(repo, old, new, "main")
            try:
                merged = git(["merge", "--ff-only", "task/demo"], repo)
                self.assertEqual(0, merged.returncode, merged.stderr)
            finally:
                auth.unlink(missing_ok=True)
            self.assertEqual(new, git(["rev-parse", "main"], repo).stdout.strip())

    def test_guard_allows_fast_forward_to_fetched_remote_tip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, bare = self.make_repo(root)
            writer.ensure_guard(repo, "main")
            other = root / "other"
            self.assertEqual(0, git(["clone", str(bare), str(other)]).returncode)
            self.assertEqual(0, git(["config", "user.name", "Test"], other).returncode)
            self.assertEqual(0, git(["config", "user.email", "test@example.invalid"], other).returncode)
            (other / "remote.txt").write_text("remote\n", encoding="utf-8")
            self.assertEqual(0, git(["add", "remote.txt"], other).returncode)
            self.assertEqual(0, git(["commit", "-m", "remote"], other).returncode)
            self.assertEqual(0, git(["push", "origin", "main"], other).returncode)
            self.assertEqual(0, git(["fetch", "origin"], repo).returncode)
            merged = git(["merge", "--ff-only", "origin/main"], repo)
            self.assertEqual(0, merged.returncode, merged.stderr)

    def test_start_task_creates_isolated_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, remote = self.make_repo(root / "git")
            state = root / "state"
            worktrees = root / "worktrees"
            with (
                mock.patch.object(writer, "STATE_ROOT", state),
                mock.patch.object(writer, "WORKTREE_ROOT", worktrees),
            ):
                payload = writer.start_task(repo, "123456", "codex")
                task_path = Path(payload["worktree"])
                self.assertTrue(task_path.is_dir())
                self.assertEqual("task/123456", git(["branch", "--show-current"], task_path).stdout.strip())
                self.assertEqual("main", git(["branch", "--show-current"], repo).stdout.strip())
                again = writer.start_task(repo, "123456", "codex")
                self.assertEqual(payload["worktree"], again["worktree"])

    def test_start_task_does_not_reinstall_guard_for_independent_writer_repositories(self) -> None:
        for slug in sorted(writer.INDEPENDENT_CANONICAL_WRITER_REPOSITORIES):
            with self.subTest(repo=slug), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                repo_root = root / "git"
                repo_root.mkdir()
                repo, _ = self.make_repo(repo_root)
                hooks = writer._effective_hooks_dir(repo)
                hook = hooks / "reference-transaction"
                self.assertFalse(hook.exists())
                with (
                    mock.patch.object(writer, "_repo_slug", return_value=slug),
                    mock.patch.object(writer, "STATE_ROOT", root / "state"),
                    mock.patch.object(writer, "WORKTREE_ROOT", root / "worktrees"),
                ):
                    payload = writer.start_task(repo, f"task-{repo.name}", "codex")
                self.assertTrue(Path(payload["worktree"]).is_dir())
                self.assertEqual("task-" + repo.name, payload["task_id"])
                self.assertFalse(hook.exists())

    def test_task_coordination_does_not_use_a_repository_lease(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _ = self.make_repo(root / "git")
            state = root / "state"
            worktrees = root / "worktrees"
            with (
                mock.patch.object(writer, "STATE_ROOT", state),
                mock.patch.object(writer, "WORKTREE_ROOT", worktrees),
            ):
                payload = writer.start_task(repo, "lease-demo", "codex")
                self.assertEqual("active", payload["status"])
                self.assertEqual("isolated-branch", payload["coordination"])
                self.assertTrue(payload["heartbeat_at"])
                self.assertIsNone(payload["lease_expires_at"])
                renewed = writer.heartbeat_task(repo, "lease-demo")
                self.assertEqual("active", renewed["status"])
                self.assertIsNone(renewed["lease_expires_at"])
                self.assertTrue(Path(renewed["worktree"]).exists())

    def test_cleanup_after_merge_preserves_safety_and_removes_clean_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _ = self.make_repo(root / "git")
            state = root / "state"
            worktrees = root / "worktrees"
            with (
                mock.patch.object(writer, "STATE_ROOT", state),
                mock.patch.object(writer, "WORKTREE_ROOT", worktrees),
            ):
                payload = writer.start_task(repo, "cleanup-demo", "codex")
                task = Path(payload["worktree"])
                (task / "feature.txt").write_text("feature\n", encoding="utf-8")
                self.assertEqual(0, git(["add", "feature.txt"], task).returncode)
                self.assertEqual(0, git(["commit", "-m", "feature"], task).returncode)
                head = git(["rev-parse", "HEAD"], task).stdout.strip()
                self.assertEqual(0, git(["push", "-u", "origin", payload["branch"]], task).returncode)
                self.assertEqual(0, git(["push", "origin", "HEAD:main"], task).returncode)
                self.assertEqual(0, git(["fetch", "origin", "main"], repo).returncode)
                self.assertEqual(0, git(["merge", "--ff-only", "origin/main"], repo).returncode)
                result = writer.cleanup_task_after_merge(
                    payload["repo"],
                    payload["branch"],
                    expected_head=head,
                    merge_sha=head,
                )
                self.assertEqual("merged", result["status"])
                self.assertFalse(task.exists())
                record = json.loads(writer._task_record(repo, "cleanup-demo").read_text(encoding="utf-8"))
                self.assertEqual("merged", record["status"])
                self.assertIsNone(record["lease_expires_at"])

    def test_start_roadmap_task_resolves_canonical_repo_and_creates_worktree(self) -> None:
        with mock.patch.object(writer, "resolve_repo_path", side_effect=AssertionError("C3 preparation entered")):
            with self.assertRaisesRegex(RuntimeError, "C3 is retired"):
                writer.start_roadmap_task("gernalix/example", "1", "654321")

    def test_actor_only_legacy_task_is_not_a_roadmap_completion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state"
            task_dir = state / "example" / "tasks"
            task_dir.mkdir(parents=True)
            (task_dir / "879838.json").write_text(
                json.dumps(
                    {
                        "task_id": "879838",
                        "actor": "codex",
                        "status": "merged",
                        "repo": "gernalix/example",
                    }
                ),
                encoding="utf-8",
            )
            with mock.patch.object(writer, "STATE_ROOT", state):
                self.assertEqual([], writer.pending_roadmap_completions())
                with self.assertRaisesRegex(RuntimeError, "not roadmap-backed"):
                    writer.defer_roadmap_completion("879838")

    def test_wait_any_is_noop_for_non_git_roadmap_task(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(writer, "STATE_ROOT", Path(tmp) / "state"):
                payload = writer.wait_task_any("654321", timeout=0.1)
                self.assertEqual("no-task-record", payload["status"])

    def test_validation_only_task_finishes_without_empty_pr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _ = self.make_repo(root / "git")
            state = root / "state"
            worktrees = root / "worktrees"
            with (
                mock.patch.object(writer, "STATE_ROOT", state),
                mock.patch.object(writer, "WORKTREE_ROOT", worktrees),
            ):
                payload = writer.start_task(repo, "noop-demo", "codex")
                task = Path(payload["worktree"])
                result = writer.finish_task(repo, "noop-demo")
                self.assertEqual("merged", result["status"])
                self.assertEqual("no-op", result["integration"])
                self.assertFalse(task.exists())
                waited = writer.wait_task_any("noop-demo", timeout=0.1)
                self.assertEqual("merged", waited["status"])
                self.assertTrue(waited["no_op"])

    def test_finish_integrates_on_fedora_without_pr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, bare = self.make_repo(root / "git")
            with (mock.patch.object(writer, "STATE_ROOT", root / "state"),
                  mock.patch.object(writer, "WORKTREE_ROOT", root / "worktrees")):
                payload = writer.start_task(repo, "local")
                (Path(payload["worktree"]) / "feature.txt").write_text("feature\n")
                original_run = writer.run

                def no_provider(cmd, cwd=None, timeout=300):
                    if cmd and cmd[0] == "gh":
                        raise AssertionError("GitHub PR/check command forbidden")
                    return original_run(cmd, cwd, timeout)

                with mock.patch.object(writer, "run", side_effect=no_provider):
                    result = writer.finish_task(
                        repo, "local", test_commands=[["git", "diff", "--check"]])
                self.assertEqual("merged", result["status"])
                self.assertEqual("local-fast-forward", result["integration"])
                self.assertEqual("feature\n", git(["show", "main:feature.txt"], bare).stdout)
                self.assertEqual(result["merge_sha"], git(["rev-parse", "main"], bare).stdout.strip())
                self.assertEqual(0, result["local_tests"][0]["exit_code"])
                self.assertNotIn("pr_number", result)

    def test_finish_requires_real_local_tests_and_preserves_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, bare = self.make_repo(root / "git")
            base = git(["rev-parse", "main"], bare).stdout.strip()
            with (mock.patch.object(writer, "STATE_ROOT", root / "state"),
                  mock.patch.object(writer, "WORKTREE_ROOT", root / "worktrees")):
                payload = writer.start_task(repo, "untested")
                (Path(payload["worktree"]) / "feature.txt").write_text("unverified\n")
                result = writer.finish_task(repo, "untested")
                self.assertEqual("blocked", result["status"])
                self.assertEqual("local-test-command-required", result["integration_reason"])
                self.assertEqual(base, git(["rev-parse", "main"], bare).stdout.strip())
                self.assertEqual(
                    result["head_sha"],
                    git(["rev-parse", "refs/heads/task/untested"], bare).stdout.strip())

    def test_dirty_canonical_blocks_integration_not_checkpoint_or_resume(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, bare = self.make_repo(root / "git")
            base = git(["rev-parse", "main"], bare).stdout.strip()
            with (mock.patch.object(writer, "STATE_ROOT", root / "state"),
                  mock.patch.object(writer, "WORKTREE_ROOT", root / "worktrees")):
                payload = writer.start_task(repo, "dirty-finish", "chatgpt-web")
                task = Path(payload["worktree"])
                (task / "feature.txt").write_text("feature\n")
                (repo / "unrelated-local.txt").write_text("preserve\n")
                result = writer.finish_task(repo, "dirty-finish",
                                            test_commands=[["git", "diff", "--check"]])
                self.assertEqual("blocked", result["status"])
                self.assertEqual("canonical-checkout-dirty", result["integration_reason"])
                self.assertEqual(base, git(["rev-parse", "main"], bare).stdout.strip())
                self.assertEqual(result["head_sha"], git(
                    ["rev-parse", "refs/heads/task/dirty-finish"], bare).stdout.strip())
                self.assertEqual("feature\n", git(
                    ["show", "refs/heads/task/dirty-finish:feature.txt"], bare).stdout)
                self.assertEqual("preserve\n", (repo / "unrelated-local.txt").read_text())
                self.assertEqual("", git(["status", "--porcelain"], task).stdout)
                resumed = writer.start_task(repo, "dirty-finish", "chatgpt-web")
                self.assertEqual(result, resumed)
                (repo / "unrelated-local.txt").unlink()
                done = writer.finish_task(repo, "dirty-finish",
                                          test_commands=[["git", "diff", "--check"]])
                self.assertEqual("merged", done["status"])
                self.assertEqual(result["head_sha"], done["merge_sha"])

    def test_independent_task_finishes_without_touching_peer_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, bare = self.make_repo(root / "git")
            with (mock.patch.object(writer, "STATE_ROOT", root / "state"),
                  mock.patch.object(writer, "WORKTREE_ROOT", root / "worktrees")):
                a = writer.start_task(repo, "independent-a")
                b = writer.start_task(repo, "independent-b")
                pa, pb = Path(a["worktree"]), Path(b["worktree"])
                (pa / "a.txt").write_text("first\n")
                (pb / "b.txt").write_text("peer\n")
                status = git(["status", "--porcelain"], pb).stdout
                first = writer.finish_task(repo, "independent-a",
                                           test_commands=[["git", "diff", "--check"]])
                self.assertEqual("merged", first["status"])
                self.assertEqual("peer\n", (pb / "b.txt").read_text())
                self.assertEqual(status, git(["status", "--porcelain"], pb).stdout)
                second = writer.finish_task(repo, "independent-b",
                                            test_commands=[["git", "diff", "--check"]])
                self.assertEqual("merged", second["status"])
                self.assertEqual("first\n", git(["show", "main:a.txt"], bare).stdout)
                self.assertEqual("peer\n", git(["show", "main:b.txt"], bare).stdout)

    def test_failing_local_test_preserves_branch_not_canonical(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, bare = self.make_repo(root / "git")
            before = git(["rev-parse", "main"], bare).stdout.strip()
            with (mock.patch.object(writer, "STATE_ROOT", root / "state"),
                  mock.patch.object(writer, "WORKTREE_ROOT", root / "worktrees")):
                payload = writer.start_task(repo, "fail")
                (Path(payload["worktree"]) / "feature.txt").write_text("failed\n")
                result = writer.finish_task(
                    repo, "fail", test_commands=[["python3", "-c", "import sys;sys.exit(7)"]])
                self.assertEqual("blocked", result["status"])
                self.assertEqual("local-test-failed", result["integration_reason"])
                self.assertEqual(7, result["local_tests"][0]["exit_code"])
                self.assertEqual(before, git(["rev-parse", "main"], bare).stdout.strip())
                self.assertTrue(git(["rev-parse", "refs/heads/task/fail"], bare).returncode == 0)

    def test_divergent_task_is_merged_and_tested_against_latest_base(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, bare = self.make_repo(root / "git")
            with (mock.patch.object(writer, "STATE_ROOT", root / "state"),
                  mock.patch.object(writer, "WORKTREE_ROOT", root / "worktrees")):
                payload = writer.start_task(repo, "diverged")
                (Path(payload["worktree"]) / "feature.txt").write_text("task\n")
                advance = root / "advance"
                self.assertEqual(0, git(["clone", str(bare), str(advance)]).returncode)
                self.assertEqual(0, git(["config", "user.name", "Test"], advance).returncode)
                self.assertEqual(0, git(["config", "user.email", "test@example.invalid"], advance).returncode)
                (advance / "upstream.txt").write_text("base\n")
                self.assertEqual(0, git(["add", "."], advance).returncode)
                self.assertEqual(0, git(["commit", "-m", "base advances"], advance).returncode)
                self.assertEqual(0, git(["push", "origin", "main"], advance).returncode)
                check = ["python3", "-c",
                         "from pathlib import Path; assert Path('feature.txt').exists() and Path('upstream.txt').exists()"]
                result = writer.finish_task(repo, "diverged", test_commands=[check])
                self.assertEqual("merged", result["status"])
                self.assertEqual("local-merge", result["integration"])
                self.assertEqual("task\n", git(["show", "main:feature.txt"], bare).stdout)
                self.assertEqual("base\n", git(["show", "main:upstream.txt"], bare).stdout)
                self.assertEqual(2, len(git(["rev-list", "--parents", "-n", "1", "main"], bare).stdout.split()) - 1)

    def test_catalog_pending_is_recovered_without_duplicate_merge(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, bare = self.make_repo(root / "git")
            with (mock.patch.object(writer, "STATE_ROOT", root / "state"),
                  mock.patch.object(writer, "WORKTREE_ROOT", root / "worktrees")):
                payload = writer.start_task(repo, "catalog")
                (Path(payload["worktree"]) / "feature.txt").write_text("feature\n")
                def prepare(worktree, repo_name, head):
                    return {"status": "ready", "worktree": str(worktree),
                            "source_commit": head, "repo": repo_name, "events": 0}
                with (mock.patch.object(writer.command_catalog_bridge, "prepare", side_effect=prepare),
                      mock.patch.object(writer.command_catalog_bridge, "publish",
                                        side_effect=[{"status": "pending"}, {"status": "pass"}]) as publish):
                    first = writer.finish_task(repo, "catalog", test_commands=[["git", "diff", "--check"]])
                    self.assertEqual("catalog-pending", first["status"])
                    integrated = git(["rev-parse", "main"], bare).stdout.strip()
                    self.assertEqual(first["merge_sha"], integrated)
                    self.assertTrue(Path(first["catalog_prepared"]["worktree"]).is_dir())
                    second = writer.finish_task(repo, "catalog")
                    self.assertEqual("merged", second["status"])
                    self.assertEqual(integrated, git(["rev-parse", "main"], bare).stdout.strip())
                    self.assertEqual(2, publish.call_count)

    def test_concurrent_remote_update_blocks_without_overwriting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, bare = self.make_repo(root / "git")
            with (mock.patch.object(writer, "STATE_ROOT", root / "state"),
                  mock.patch.object(writer, "WORKTREE_ROOT", root / "worktrees")):
                payload = writer.start_task(repo, "race")
                (Path(payload["worktree"]) / "feature.txt").write_text("feature\n")
                advance = root / "other"
                self.assertEqual(0, git(["clone", str(bare), str(advance)]).returncode)
                self.assertEqual(0, git(["config", "user.name", "Test"], advance).returncode)
                self.assertEqual(0, git(["config", "user.email", "test@example.invalid"], advance).returncode)
                def advance_remote(*_args):
                    (advance / "remote.txt").write_text("changed\n")
                    self.assertEqual(0, git(["add", "."], advance).returncode)
                    self.assertEqual(0, git(["commit", "-m", "remote change"], advance).returncode)
                    self.assertEqual(0, git(["push", "origin", "main"], advance).returncode)
                    return {"status": "not-applicable"}
                with mock.patch.object(writer.command_catalog_bridge, "prepare", side_effect=advance_remote):
                    result = writer.finish_task(repo, "race", test_commands=[["git", "diff", "--check"]])
                self.assertEqual("blocked", result["status"])
                self.assertEqual("integration-input-advanced", result["integration_reason"])
                self.assertEqual("changed\n", git(["show", "main:remote.txt"], bare).stdout)
                self.assertEqual("", git(["ls-tree", "-r", "--name-only", "main", "feature.txt"], bare).stdout)
                self.assertEqual(0, git(["rev-parse", "refs/heads/task/race"], bare).returncode)

    def test_conflicting_edits_keep_both_histories(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, bare = self.make_repo(root / "git")
            with (mock.patch.object(writer, "STATE_ROOT", root / "state"),
                  mock.patch.object(writer, "WORKTREE_ROOT", root / "worktrees")):
                payload = writer.start_task(repo, "conflict")
                (Path(payload["worktree"]) / "base.txt").write_text("task change\n")
                advance = root / "upstream"
                self.assertEqual(0, git(["clone", str(bare), str(advance)]).returncode)
                self.assertEqual(0, git(["config", "user.name", "Test"], advance).returncode)
                self.assertEqual(0, git(["config", "user.email", "test@example.invalid"], advance).returncode)
                (advance / "base.txt").write_text("upstream change\n")
                self.assertEqual(0, git(["add", "."], advance).returncode)
                self.assertEqual(0, git(["commit", "-m", "upstream edit"], advance).returncode)
                self.assertEqual(0, git(["push", "origin", "main"], advance).returncode)
                result = writer.finish_task(repo, "conflict", test_commands=[["git", "diff", "--check"]])
                self.assertEqual("blocked", result["status"])
                self.assertEqual("local-merge-conflict", result["integration_reason"])
                self.assertEqual("upstream change\n", git(["show", "main:base.txt"], bare).stdout)
                self.assertEqual("task change\n", git(["show", "refs/heads/task/conflict:base.txt"], bare).stdout)

    def test_legacy_queued_task_is_not_submitted_as_pr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, bare = self.make_repo(root / "git")
            with (mock.patch.object(writer, "STATE_ROOT", root / "state"),
                  mock.patch.object(writer, "WORKTREE_ROOT", root / "worktrees")):
                payload = writer.start_task(repo, "legacy")
                task = Path(payload["worktree"])
                (task / "feature.txt").write_text("first\n")
                payload["status"] = "queued"
                payload["pr_number"] = 22
                writer._atomic_json(writer._task_record(repo, "legacy"), payload)
                result = writer.finish_task(repo, "legacy")
                self.assertEqual("blocked", result["status"])
                self.assertEqual("local-test-command-required", result["integration_reason"])
                self.assertEqual("base\n", git(["show", "main:base.txt"], bare).stdout)
                self.assertEqual("", git(["ls-tree", "-r", "--name-only", "main", "--", "feature.txt"], bare).stdout)
                self.assertEqual(22, result["pr_number"])

    def test_start_task_ignores_dirty_canonical_checkout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _ = self.make_repo(root / "git")
            state = root / "state"
            worktrees = root / "worktrees"
            (repo / "unrelated-local.txt").write_text("dirty\n", encoding="utf-8")
            with (
                mock.patch.object(writer, "STATE_ROOT", state),
                mock.patch.object(writer, "WORKTREE_ROOT", worktrees),
            ):
                payload = writer.start_task(repo, "dirty-canonical", "codex")
                self.assertTrue(Path(payload["worktree"]).exists())

    def test_failed_pr_does_not_block_independent_pr(self) -> None:
        discovered = [
            {"repo": "gernalix/example", "number": 1, "url": "one"},
            {"repo": "gernalix/example", "number": 2, "url": "two"},
            {"repo": "gernalix/other", "number": 3, "url": "three"},
        ]
        def fake_integrate(repo: str, number: int, **kwargs):
            if number == 1:
                return {"repo": repo, "number": number, "status": "deferred", "reason": "checks-pending"}
            return {"repo": repo, "number": number, "status": "merged"}
        with (
            self.queued_prs(discovered) as infos,
            mock.patch.object(writer, "discover_ready_prs", return_value=discovered),
            mock.patch.object(writer, "_retry_pending_catalog_publications", return_value=[]),
            mock.patch.object(writer, "_read_integration_pr", side_effect=lambda repo, number: (infos[(repo, number)], None)),
            mock.patch.object(writer, "_ok", return_value="abc123"),
            mock.patch.object(writer.command_catalog_bridge, "prepare", return_value={"status": "not-applicable"}),
            mock.patch.object(writer, "integrate_pr", side_effect=fake_integrate),
            mock.patch.object(writer, "cleanup_task_after_merge", return_value={"status": "no-task-record"}),
        ):
            result = writer.process_ready_prs("gernalix")
        self.assertEqual("checks-pending", result["results"][0]["reason"])
        self.assertEqual("merged", result["results"][1]["status"])
        self.assertEqual("merged", result["results"][2]["status"])

    def test_roadmap_uses_the_same_integration_lane_as_other_repositories(self) -> None:
        discovered = [
            {"repo": writer.ROADMAP_REPOSITORY, "number": 10, "url": "one"},
            {"repo": writer.ROADMAP_REPOSITORY, "number": 11, "url": "two"},
        ]
        with (
            self.queued_prs(discovered) as infos,
            mock.patch.object(writer, "discover_ready_prs", return_value=discovered),
            mock.patch.object(writer, "_retry_pending_catalog_publications", return_value=[]),
            mock.patch.object(writer, "_read_integration_pr", side_effect=lambda repo, number: (infos[(repo, number)], None)),
            mock.patch.object(writer, "_ok", return_value="abc123"),
            mock.patch.object(writer.command_catalog_bridge, "prepare", return_value={"status": "not-applicable"}),
            mock.patch.object(writer, "integrate_pr", return_value={"status":"deferred","reason":"checks-pending"}) as integrate,
        ):
            result = writer.process_ready_prs("gernalix")
        self.assertEqual(["deferred", "deferred"],
                         [item["status"] for item in result["results"]])
        self.assertEqual(2, integrate.call_count)
        self.assertEqual("checks-pending", result["results"][1]["reason"])

    def test_status_contract_exposes_pipeline_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _ = self.make_repo(root / "git")
            state = root / "state"
            worktrees = root / "worktrees"
            with (
                mock.patch.object(writer, "STATE_ROOT", state),
                mock.patch.object(writer, "WORKTREE_ROOT", worktrees),
            ):
                payload = writer.start_task(repo, "514458", "codex")
                path = writer._task_record(repo, "514458")
                payload["roadmap_prompt_id"] = "514458"
                payload["status"] = "queued"
                payload["integration_state"] = "checks-pending"
                payload["pr_number"] = 27
                payload["pr_url"] = "https://example/pr/27"
                payload["queue_position"] = 2
                payload["queue_size"] = 4
                writer._atomic_json(path, payload)

                status = writer.task_status_any("514458")
                self.assertEqual("integration", status["pipeline_state"])
                self.assertEqual("checks-pending", status["integration_state"])
                self.assertEqual(27, status["pr_number"])
                self.assertEqual(2, status["queue_position"])
                all_status = writer.all_task_statuses(roadmap_only=True)
                self.assertEqual(["514458"], [item["task_id"] for item in all_status])

    def test_semantic_conflict_maps_to_needs_fix(self) -> None:
        payload = {"status": "queued", "integration_state": "semantic-conflict"}
        self.assertEqual("needs-fix", writer._pipeline_state(payload))

    def test_hard_retry_waits_for_changed_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            record = root / "task.json"
            payload = {"worktree": str(root), "repo": "gernalix/example", "status": "queued",
                       "pr_number": 1, "branch": "task/retry", "canonical_branch": "main", "head_sha": "b" * 40}
            record.write_text(json.dumps(payload))
            info = {"state": "OPEN", "title": "[single-writer] retry", "baseRefOid": "a" * 40, "baseRefName": "main",
                    "number": 1, "isCrossRepository": False, "headRepository": {"nameWithOwner": "gernalix/example"},
                    "headRepositoryOwner": {"login": "gernalix"},
                    "headRefName": "task/retry", "headRefOid": "b" * 40,
                    "statusCheckRollup": [{"conclusion": "FAILURE"}]}
            live_base = ["a" * 40]
            local_head = ["c" * 40]
            def local_git(path, *args, **kwargs):
                if args[0] == "rev-parse": return cp(stdout=local_head[0])
                if args[0] == "var": return cp(stdout="Owner <owner@users.noreply.github.com> 123 +0000")
                return cp()
            def task(*args):
                return record, json.loads(record.read_text())
            blocked = {"repo": "gernalix/example", "number": 1, "status": "deferred", "reason": "task-head-drift"}
            with (mock.patch.object(writer, "RepoLock", return_value=__import__("contextlib").nullcontext()),
                  mock.patch.object(writer, "run", side_effect=lambda args, **k: cp(stdout=json.dumps({"object": {"sha": live_base[0]}} if args[:2] == ["gh", "api"] else info))),
                  mock.patch.object(writer, "_task_by_branch", side_effect=task),
                  mock.patch.object(writer, "_task_by_pr", side_effect=task),
                  mock.patch.object(writer, "_git", side_effect=local_git),
                  mock.patch.object(writer, "_operation_in_progress", return_value=False),
                  mock.patch.object(writer, "_integrate_pr_once", return_value=blocked) as integrate):
                writer.integrate_pr("gernalix/example", 1)
                result = writer.integrate_pr("gernalix/example", 1)
                self.assertTrue(result["retry_suppressed"])
                observed = json.loads(record.read_text())
                self.assertEqual("task-head-drift", observed["integration_state"])
                self.assertEqual("needs-fix", writer._pipeline_state({"status": "queued", **observed}))
                self.assertEqual(1, integrate.call_count)
                live_base[0] = "d" * 40
                # The PR diff base stays unchanged while canonical advances.
                writer.integrate_pr("gernalix/example", 1)
                self.assertEqual(2, integrate.call_count)
                info["statusCheckRollup"] = [{"conclusion": "SUCCESS"}]
                writer.integrate_pr("gernalix/example", 1)
                self.assertEqual(3, integrate.call_count)
                local_head[0] = "e" * 40
                writer.integrate_pr("gernalix/example", 1)
                self.assertEqual(4, integrate.call_count)
                info["state"] = "MERGED"
                writer.integrate_pr("gernalix/example", 1)
                self.assertEqual(5, integrate.call_count)

    def test_integrate_pr_merges_only_ready_task_pr(self) -> None:
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], cwd: Path | None = None, timeout: int = 300):
            calls.append(cmd)
            if cmd[:3] == ["gh", "pr", "view"]:
                return cp(stdout=json.dumps({
                    "title": "[single-writer] 123",
                    "number": 4, "state": "OPEN", "isCrossRepository": False,
                    "headRepository": {"nameWithOwner": "gernalix/example"}, "headRepositoryOwner": {"login": "gernalix"},
                    "isDraft": False,
                    "mergeable": "MERGEABLE",
                    "baseRefName": "main",
                    "headRefName": "task/123",
                    "headRefOid": "abc123",
                    "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
                }))
            if cmd[:3] == ["gh", "repo", "view"]:
                return cp(stdout=json.dumps({"defaultBranchRef": {"name": "main"}}))
            if cmd[:3] == ["gh", "api", "--method"]:
                return cp(stdout=json.dumps({"merged": True, "sha": "merge123"}))
            if cmd[:2] == ["gh", "api"]:
                return cp(stdout=json.dumps({"object": {"sha": "a" * 40}}))
            raise AssertionError(cmd)

        with (
            mock.patch.object(writer, "run", side_effect=fake_run),
            mock.patch.object(writer, "_refresh_task_branch_to_latest_base", return_value={"status": "current"}),
            self.queued_prs([{"repo": "gernalix/example", "number": 4}], branch="task/123"),
        ):
            result = writer.integrate_pr("gernalix/example", 4)
        self.assertEqual("merged", result["status"])
        self.assertTrue(any(cmd[:2] == ["gh", "api"] for cmd in calls))

    def test_check_rollup_uses_latest_duplicate_run(self) -> None:
        items = [
            {
                "name": "instrumentation",
                "workflowName": "Android instrumentation CI",
                "status": "COMPLETED",
                "conclusion": "CANCELLED",
                "startedAt": "2026-09-25T18:09:43Z",
                "completedAt": "2026-09-25T18:09:44Z",
            },
            {
                "name": "instrumentation",
                "workflowName": "Android instrumentation CI",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "startedAt": "2026-09-25T18:09:51Z",
                "completedAt": "2026-09-25T18:26:28Z",
            },
        ]
        self.assertEqual((True, "checks-pass"), writer._check_rollup_allows_merge(items))

    def test_check_rollup_latest_pending_still_blocks(self) -> None:
        items = [
            {
                "name": "unit",
                "workflowName": "Android unit CI",
                "status": "COMPLETED",
                "conclusion": "SUCCESS",
                "startedAt": "2026-09-25T18:00:00Z",
                "completedAt": "2026-09-25T18:05:00Z",
            },
            {
                "name": "unit",
                "workflowName": "Android unit CI",
                "status": "IN_PROGRESS",
                "conclusion": "",
                "startedAt": "2026-09-25T18:10:00Z",
                "completedAt": "0001-01-01T00:00:00Z",
            },
        ]
        self.assertEqual((False, "checks-pending"), writer._check_rollup_allows_merge(items))

    def test_failed_or_pending_checks_are_not_merged(self) -> None:
        def fake_run(cmd: list[str], cwd: Path | None = None, timeout: int = 300):
            if cmd[:3] == ["gh", "pr", "view"]:
                return cp(stdout=json.dumps({
                    "title": "[single-writer] 123",
                    "number": 4, "state": "OPEN", "isCrossRepository": False,
                    "headRepository": {"nameWithOwner": "gernalix/example"}, "headRepositoryOwner": {"login": "gernalix"},
                    "isDraft": False,
                    "mergeable": "MERGEABLE",
                    "baseRefName": "main",
                    "headRefName": "task/123",
                    "headRefOid": "abc123",
                    "statusCheckRollup": [{"status": "IN_PROGRESS", "conclusion": ""}],
                }))
            if cmd[:3] == ["gh", "repo", "view"]:
                return cp(stdout=json.dumps({"defaultBranchRef": {"name": "main"}}))
            if cmd[:2] == ["gh", "api"]:
                return cp(stdout=json.dumps({"object": {"sha": "a" * 40}}))
            raise AssertionError(cmd)

        with (
            mock.patch.object(writer, "run", side_effect=fake_run),
            mock.patch.object(writer, "_refresh_task_branch_to_latest_base", return_value={"status": "current"}),
            self.queued_prs([{"repo": "gernalix/example", "number": 4}], branch="task/123"),
        ):
            result = writer.integrate_pr("gernalix/example", 4)
        self.assertEqual("deferred", result["status"])
        self.assertEqual("checks-pending", result["reason"])

    def test_stale_branch_refresh_precedes_failed_check_gate(self) -> None:
        def fake_run(cmd: list[str], cwd: Path | None = None, timeout: int = 300):
            if cmd[:3] == ["gh", "pr", "view"]:
                return cp(stdout=json.dumps({
                    "title": "[single-writer] 123",
                    "number": 4, "state": "OPEN", "isCrossRepository": False,
                    "headRepository": {"nameWithOwner": "gernalix/example"}, "headRepositoryOwner": {"login": "gernalix"},
                    "body": "",
                    "isDraft": False,
                    "mergeable": "MERGEABLE",
                    "baseRefName": "main",
                    "headRefName": "task/123",
                    "headRefOid": "abc123",
                    "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "FAILURE"}],
                }))
            if cmd[:3] == ["gh", "repo", "view"]:
                return cp(stdout=json.dumps({"defaultBranchRef": {"name": "main"}}))
            if cmd[:2] == ["gh", "api"]:
                return cp(stdout=json.dumps({"object": {"sha": "a" * 40}}))
            raise AssertionError(cmd)

        with (
            mock.patch.object(writer, "run", side_effect=fake_run),
            mock.patch.object(writer, "_refresh_task_branch_to_latest_base", return_value={"status": "refreshed"}),
            self.queued_prs([{"repo": "gernalix/example", "number": 4}], branch="task/123"),
        ):
            result = writer.integrate_pr("gernalix/example", 4)
        self.assertEqual("branch-refreshed", result["reason"])


    def test_clean_rebased_head_recovers_after_leased_push_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            temp = Path(tmp)
            repo, _ = self.make_repo(temp / "git")
            with (mock.patch.object(writer, "STATE_ROOT", temp / "state"),
                  mock.patch.object(writer, "WORKTREE_ROOT", temp / "worktrees")):
                task = writer.start_task(repo, "refresh-retry")
                worktree = Path(task["worktree"])
                branch = task["branch"]
                base_sha = git(["rev-parse", "HEAD"], worktree).stdout.strip()
                (worktree / "feature.txt").write_text("feature\n", encoding="utf-8")
                self.assertEqual(0, git(["add", "feature.txt"], worktree).returncode)
                self.assertEqual(0, git(["commit", "-m", "feature"], worktree).returncode)
                old_head = git(["rev-parse", "HEAD"], worktree).stdout.strip()
                self.assertEqual(0, git(["push", "-u", "origin", branch], worktree).returncode)
                seed = temp / "git" / "seed"
                (seed / "upstream.txt").write_text("upstream\n", encoding="utf-8")
                self.assertEqual(0, git(["add", "upstream.txt"], seed).returncode)
                self.assertEqual(0, git(["commit", "-m", "upstream"], seed).returncode)
                self.assertEqual(0, git(["push", "origin", "main"], seed).returncode)
                self.assertEqual(0, git(["fetch", "origin"], worktree).returncode)
                self.assertEqual(0, git(["rebase", "origin/main"], worktree).returncode)
                rebased_head = git(["rev-parse", "HEAD"], worktree).stdout.strip()
                self.assertNotEqual(old_head, rebased_head)
                record = writer._task_record(repo, "refresh-retry")
                recorded = json.loads(record.read_text(encoding="utf-8"))
                recorded.update(status="queued", base_sha=base_sha, head_sha=old_head)
                record.write_text(json.dumps(recorded), encoding="utf-8")
                original_git = writer._git
                attempts = [0]

                def fail_first_push(path, *args, **kwargs):
                    if args and args[0] == "push" and attempts[0] == 0:
                        attempts[0] += 1
                        return cp(code=1, stderr="transient connection failure")
                    return original_git(path, *args, **kwargs)

                with mock.patch.object(writer, "_git", side_effect=fail_first_push):
                    first = writer._refresh_task_branch_to_latest_base(
                        task["repo"], branch, "main", old_head)
                self.assertEqual("branch-refresh-push-failed", first.get("reason"))
                resumed = writer._refresh_task_branch_to_latest_base(
                    task["repo"], branch, "main", old_head)
                self.assertEqual("refreshed", resumed.get("status"), resumed)
                self.assertEqual(rebased_head, json.loads(record.read_text())["head_sha"])
                remote_head = git(["ls-remote", "origin", "refs/heads/" + branch], worktree).stdout.split()[0]
                self.assertEqual(rebased_head, remote_head)
                current = writer._refresh_task_branch_to_latest_base(
                    task["repo"], branch, "main", rebased_head)
                self.assertEqual("current", current.get("status"))

    def test_branch_refresh_push_failure_redacts_private_email_rejection(self) -> None:
        message = "remote: error: GH007: Your push would publish a private email address."
        self.assertEqual(
            "branch-refresh-email-protection",
            writer._branch_refresh_push_failure(message),
        )
        self.assertEqual(
            "branch-refresh-race",
            writer._branch_refresh_push_failure("! [rejected] task/x (stale info)"),
        )

    def test_rebased_head_recovery_rejects_tampered_tree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            temp = Path(tmp)
            repo, _ = self.make_repo(temp / "git")
            with (mock.patch.object(writer, "STATE_ROOT", temp / "state"),
                  mock.patch.object(writer, "WORKTREE_ROOT", temp / "worktrees")):
                task = writer.start_task(repo, "refresh-check")
                worktree = Path(task["worktree"])
                branch = task["branch"]
                original_base = git(["rev-parse", "HEAD"], worktree).stdout.strip()
                (worktree / "feature.txt").write_text("feature\n", encoding="utf-8")
                self.assertEqual(0, git(["add", "feature.txt"], worktree).returncode)
                self.assertEqual(0, git(["commit", "-m", "feature"], worktree).returncode)
                old_head = git(["rev-parse", "HEAD"], worktree).stdout.strip()
                self.assertEqual(0, git(["push", "-u", "origin", branch], worktree).returncode)
                seed = temp / "git" / "seed"
                (seed / "upstream.txt").write_text("upstream\n", encoding="utf-8")
                self.assertEqual(0, git(["add", "upstream.txt"], seed).returncode)
                self.assertEqual(0, git(["commit", "-m", "upstream"], seed).returncode)
                self.assertEqual(0, git(["push", "origin", "main"], seed).returncode)
                self.assertEqual(0, git(["fetch", "origin"], worktree).returncode)
                self.assertEqual(0, git(["rebase", "origin/main"], worktree).returncode)
                (worktree / "unexpected.txt").write_text("unreviewed\n", encoding="utf-8")
                self.assertEqual(0, git(["add", "unexpected.txt"], worktree).returncode)
                self.assertEqual(0, git(["commit", "-m", "unreviewed"], worktree).returncode)
                record = writer._task_record(repo, "refresh-check")
                state = json.loads(record.read_text())
                state.update(status="queued", base_sha=original_base, head_sha=old_head)
                record.write_text(json.dumps(state), encoding="utf-8")
                result = writer._refresh_task_branch_to_latest_base(
                    task["repo"], branch, "main", old_head)
                self.assertEqual("task-head-drift", result.get("reason"))
                remote_head = git(["ls-remote", "origin", "refs/heads/" + branch], worktree).stdout.split()[0]
                self.assertEqual(old_head, remote_head)


    def test_rebase_retry_handles_advanced_canonical_with_exact_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo, _ = self.make_repo(root / "git")
            with (mock.patch.object(writer, "STATE_ROOT", root / "state"),
                  mock.patch.object(writer, "WORKTREE_ROOT", root / "worktrees")):
                task = writer.start_task(repo, "advanced-retry")
                worktree = Path(task["worktree"])
                branch = task["branch"]
                old_base = git(["rev-parse", "HEAD"], worktree).stdout.strip()
                (worktree / "feature.txt").write_text("original feature\n")
                self.assertEqual(0, git(["add", "feature.txt"], worktree).returncode)
                self.assertEqual(0, git(["commit", "-m", "original feature"], worktree).returncode)
                old_head = git(["rev-parse", "HEAD"], worktree).stdout.strip()
                self.assertEqual(0, git(["push", "-u", "origin", branch], worktree).returncode)
                seed = root / "git" / "seed"
                (seed / "main1.txt").write_text("main1\n")
                self.assertEqual(0, git(["add", "main1.txt"], seed).returncode)
                self.assertEqual(0, git(["commit", "-m", "main1"], seed).returncode)
                self.assertEqual(0, git(["push", "origin", "main"], seed).returncode)
                self.assertEqual(0, git(["fetch", "origin"], worktree).returncode)
                self.assertEqual(0, git(["rebase", "origin/main"], worktree).returncode)
                stranded_head = git(["rev-parse", "HEAD"], worktree).stdout.strip()
                # Simulate another independent PR being merged while the
                # original leased task-branch push remained unsuccessful.
                (seed / "main2.txt").write_text("main2\n")
                self.assertEqual(0, git(["add", "main2.txt"], seed).returncode)
                self.assertEqual(0, git(["commit", "-m", "main2"], seed).returncode)
                self.assertEqual(0, git(["push", "origin", "main"], seed).returncode)
                record = writer._task_record(repo, "advanced-retry")
                state = json.loads(record.read_text())
                state.update(status="queued", base_sha=old_base, head_sha=old_head)
                record.write_text(json.dumps(state))
                result = writer._refresh_task_branch_to_latest_base(
                    task["repo"], branch, "main", old_head)
                self.assertEqual("refreshed", result.get("status"), result)
                repaired_head = git(["rev-parse", "HEAD"], worktree).stdout.strip()
                self.assertNotEqual(stranded_head, repaired_head)
                self.assertEqual(repaired_head, json.loads(record.read_text())["head_sha"])
                remote = git(["ls-remote", "origin", "refs/heads/" + branch], worktree)
                self.assertEqual(repaired_head, remote.stdout.split()[0])
                tree = git(["rev-parse", "HEAD^{tree}"], worktree).stdout.strip()
                main2 = git(["rev-parse", "origin/main"], worktree).stdout.strip()
                replay = git(["merge-tree", "--write-tree", "--merge-base",
                              old_base, old_head, main2], worktree)
                self.assertEqual(0, replay.returncode, replay.stderr)
                self.assertEqual(tree, replay.stdout.strip())


if __name__ == "__main__":
    unittest.main()
