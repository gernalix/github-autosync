from contextlib import closing
import json
from pathlib import Path
import sqlite3
import tempfile
import os
import time
import unittest
from unittest.mock import patch

import repo_gc as gc
import repo_single_writer as writer
import test_repo_single_writer as fixtures


class SafeGcTests(unittest.TestCase):
    def test_missing_repository_is_preserved_and_periodic_runs_are_coalesced(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch.object(writer, 'STATE_ROOT', root/'state'), patch.object(writer, 'WORKTREE_ROOT', root/'worktrees'), patch.object(gc, 'C3_DB', root/'missing.sqlite'):
                payload={'status':'merged','task_id':'example','repo_path':str(root/'absent'),
                         'branch':'task/example','worktree':str(root/'worktrees'/'example')}
                self.assertEqual('repository-unavailable',gc.collect_record(payload)['reason'])
                with patch.object(gc,'sweep',return_value={'checked':0}) as sweep, patch.object(gc,'sweep_legacy_c3',return_value={'checked':0}), patch.object(gc,'sweep_orphan_c3',return_value={'checked':0}):
                    self.assertEqual({'checked':0,'legacy_c3':{'checked':0},'orphan_c3':{'checked':0}},gc.periodic())
                    self.assertEqual({'status':'not-due'},gc.periodic())
                    sweep.assert_called_once_with()

    def fixture(self, root):
        repo, remote = fixtures.SingleWriterTests().make_repo(root / 'git')
        payload = writer.start_task(repo, 'gc-example')
        worktree = Path(payload['worktree'])
        (worktree / 'integrated.txt').write_text('integrated\n')
        fixtures.git(['add', 'integrated.txt'], worktree)
        self.assertEqual(0, fixtures.git(['commit', '-m', 'feature'], worktree).returncode)
        head = fixtures.git(['rev-parse', 'HEAD'], worktree).stdout.strip()
        self.assertEqual(0, fixtures.git(['push', 'origin', 'HEAD:main', 'HEAD:' + payload['branch']], worktree).returncode)
        fixtures.git(['fetch', 'origin', 'main'], repo)
        fixtures.git(['merge', '--ff-only', 'origin/main'], repo)
        payload.update(status='merged', integrated_head=head, merge_sha=head)
        writer._atomic_json(writer._task_record(repo, 'gc-example'), payload)
        return repo, remote, worktree, payload

    def test_dirty_and_changed_work_preserve_all_refs_then_clean_collection(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with patch.object(writer, 'STATE_ROOT', root/'state'), patch.object(writer, 'WORKTREE_ROOT', root/'worktrees'), patch.object(gc, 'C3_DB', root/'missing.sqlite'):
                repo, remote, worktree, payload = self.fixture(root)
                (worktree/'dirty.txt').write_text('preserve')
                self.assertEqual('dirty-changed-or-conflicted', gc.collect_record(payload)['reason'])
                self.assertTrue(worktree.exists())
                self.assertEqual(0, fixtures.git(['show-ref', '--verify', 'refs/heads/'+payload['branch']], remote).returncode)
                (worktree/'dirty.txt').unlink()
                planned=gc.collect_record(payload, dry_run=True)
                self.assertEqual(['worktree','remote-branch','local-branch'], planned['removed'])
                self.assertTrue(worktree.exists())
                result=gc.collect_record(payload)
                self.assertEqual(planned, result)
                self.assertFalse(worktree.exists())
                self.assertNotEqual(0, fixtures.git(['show-ref', '--verify', 'refs/heads/'+payload['branch']], remote).returncode)
                self.assertNotEqual(0, fixtures.git(['show-ref', '--verify', 'refs/heads/'+payload['branch']], repo).returncode)

    def test_ignored_artifact_is_preserved_even_on_merged_worktree(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch.object(writer, 'STATE_ROOT', root/'state'), patch.object(writer, 'WORKTREE_ROOT', root/'worktrees'):
                repo, remote, worktree, payload=self.fixture(root)
                # Git-private exclude configuration is not application work.
                exclude=Path(fixtures.git(['rev-parse','--git-path','info/exclude'],repo).stdout.strip())
                if not exclude.is_absolute():exclude=repo/exclude
                with exclude.open('a') as stream:stream.write('only-copy.db\n')
                artifact=worktree/'only-copy.db';artifact.write_bytes(b'unique recoverable data')
                self.assertEqual('ignored-artifacts-preserved',gc.collect_record(payload)['reason'])
                self.assertEqual(artifact.read_bytes(),b'unique recoverable data')
                self.assertEqual(0,fixtures.git(['show-ref','--verify','refs/heads/'+payload['branch']],remote).returncode)

    def test_active_recovery_and_unintegrated_are_fail_closed(self):
        with patch.object(gc.sqlite3, "connect", side_effect=AssertionError("C3 database opened")):
            self.assertFalse(gc.c3_allows({"task_id":"123456", "roadmap_prompt_id":"123456"}))
            self.assertFalse(gc.c3_allows({"task_id":"new", "worktree":"/home/fixture/.local/share/c3-symphony/workspaces/GH-4"}))
            self.assertTrue(gc.c3_allows({"task_id":"new-project-issue", "worktree":"/tmp/project-task"}))

    def test_remote_only_merged_branch_is_collected_with_expected_tip(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch.object(writer, 'STATE_ROOT', root/'state'), patch.object(writer, 'WORKTREE_ROOT', root/'worktrees'), patch.object(gc, 'C3_DB', root/'missing.sqlite'):
                repo, remote, worktree, payload=self.fixture(root)
                self.assertEqual(0,fixtures.git(['worktree','remove',str(worktree)],repo).returncode)
                self.assertEqual(0,fixtures.git(['branch','-d',payload['branch']],repo).returncode)
                self.assertEqual({'removed':['remote-branch']},gc.collect_record(payload))
                self.assertNotEqual(0,fixtures.git(['show-ref','--verify','refs/heads/'+payload['branch']],remote).returncode)

    def test_legacy_c3_requires_retirement_terminal_ownership_clean_and_integrated(self):
        with patch.object(gc.sqlite3, "connect", side_effect=AssertionError("C3 archive opened")), patch.object(writer, "_git", side_effect=AssertionError("historical Git mutated")):
            self.assertIn("frozen", gc.sweep_legacy_c3()["reason"])

    def test_app_managed_paths_are_never_legacy_gc_targets(self):
        self.assertFalse(gc._legacy_path(Path.home()/'.codex/worktrees/1234/codex-roadmap'))
        self.assertFalse(gc._legacy_path(Path.home()/'.local/share/chatgpt-rdc-supervisor/source'))
        self.assertTrue(gc._legacy_path(Path.home()/'.local/share/c2-supervisor/worktrees/123456'))

    def test_orphan_gc_requires_positive_terminal_owner_and_preserves_unknown_refs(self):
        with patch.object(gc.sqlite3, "connect", side_effect=AssertionError("C3 archive opened")), patch.object(writer, "_git", side_effect=AssertionError("historical Git mutated")):
            self.assertIn("frozen", gc.sweep_orphan_c3()["reason"])

class ReviewedArchiveTests(unittest.TestCase):
    fixture=SafeGcTests.fixture

    def test_explicit_retired_checkout_preserves_original_without_opening_historical_database(self):
        import hashlib,subprocess
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch.object(writer,'STATE_ROOT',root/'state'),patch.object(writer,'WORKTREE_ROOT',root/'worktrees'):
                repo,remote,tree,payload=self.fixture(root)
                (tree/'ignored-original').write_text('private recoverable artifact')
                exclude=Path(writer._ok(repo,'rev-parse','--git-path','info/exclude'))
                if not exclude.is_absolute():exclude=repo/exclude
                with exclude.open('a') as stream:stream.write('ignored-original\n')
                review=self.review(root,repo,tree,payload)
                with patch.object(gc,'_legacy_path',return_value=True):
                    with self.assertRaisesRegex(ValueError,'frozen'):gc.archive_reviewed_worktree(repo,review)
                marker=root/'retired.json';marker.write_text(json.dumps({'schema':'c3.c2-retired.v1','units':['c2-runtime.service']}))
                value=json.loads(review.read_text());value['retirement_sha256']=hashlib.sha256(marker.read_bytes()).hexdigest();review.write_text(json.dumps(value))
                original=writer.run;checks=[]
                def run(argv,*args,**kwargs):
                    if argv[0]=='systemctl':
                        checks.append(argv);return subprocess.CompletedProcess(argv,0,'inactive\n','')
                    return original(argv,*args,**kwargs)
                with patch.object(gc,'_legacy_path',return_value=True),patch.object(gc,'RETIREMENT_MARKER',marker),patch.object(writer,'run',side_effect=run),patch.object(gc.sqlite3,'connect',side_effect=AssertionError('C3 archive must remain frozen')):
                    receipt=gc.archive_reviewed_worktree(repo,review,scope_guard=lambda *a:None,allow_reviewed_retired_history=True)
                self.assertEqual(len(checks),2)
                self.assertFalse(tree.exists())
                self.assertEqual((Path(receipt['original'])/'ignored-original').read_text(),'private recoverable artifact')
                self.assertTrue((Path(receipt['preservation'])/'commits.bundle').is_file())

    def test_retired_review_refuses_changed_marker_dirty_checkout_and_reactivated_unit(self):
        import hashlib,subprocess
        for failure in ('marker','dirty','reactivated'):
            with self.subTest(failure=failure),tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp)
                with patch.object(writer,'STATE_ROOT',root/'state'),patch.object(writer,'WORKTREE_ROOT',root/'worktrees'):
                    repo,remote,tree,payload=self.fixture(root)
                    review=self.review(root,repo,tree,payload)
                    marker=root/'retired.json';marker.write_text(json.dumps({'schema':'c3.c2-retired.v1','units':['c2-runtime.service']}))
                    value=json.loads(review.read_text());value['retirement_sha256']=hashlib.sha256(marker.read_bytes()).hexdigest();review.write_text(json.dumps(value))
                    if failure=='marker':marker.write_text(marker.read_text()+'\n')
                    if failure=='dirty':(tree/'unpublished.txt').write_text('valid local work')
                    original=writer.run;checks=[]
                    def run(argv,*args,**kwargs):
                        if argv[0]=='systemctl':
                            checks.append(argv)
                            return subprocess.CompletedProcess(argv,0,'active\n' if len(checks)>1 else 'inactive\n','')
                        return original(argv,*args,**kwargs)
                    with patch.object(gc,'_legacy_path',return_value=True),patch.object(gc,'RETIREMENT_MARKER',marker),patch.object(writer,'run',side_effect=run):
                        with self.assertRaisesRegex(ValueError,'retirement evidence changed|unpublished|not confirmed inactive'):
                            gc.archive_reviewed_worktree(repo,review,scope_guard=lambda *a:None,allow_reviewed_retired_history=True)
                    self.assertTrue(tree.exists())
                    self.assertEqual(writer._ok(tree,'rev-parse','HEAD'),payload['integrated_head'])

    def test_stale_queued_owner_requires_exact_already_merged_receipt_and_catalog(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch.object(writer,'STATE_ROOT',root/'state'),patch.object(writer,'WORKTREE_ROOT',root/'worktrees'):
                repo,remote,tree,payload=self.fixture(root)
                payload.update(status='queued',pr_number=1)
                record=writer._task_record(repo,payload['task_id']);writer._atomic_json(record,payload)
                info={'state':'MERGED','headRefName':payload['branch'],'headRefOid':payload['integrated_head'],'baseRefName':'main','mergeCommit':{'oid':payload['merge_sha']}}
                original=writer.run
                def response(argv,*args,**kwargs):
                    if argv[:3]==['gh','pr','view']:
                        import subprocess
                        return subprocess.CompletedProcess(argv,0,json.dumps(info),'')
                    return original(argv,*args,**kwargs)
                with patch.object(writer,'run',side_effect=response),patch.object(writer.command_catalog_bridge,'prepare',return_value={'status':'not-applicable'}) as prepare:
                    info['state']='OPEN'
                    self.assertEqual(writer.recover_merged_task(payload['repo'],payload['branch'],scope_guard=lambda *a:None)['status'],'preserved');prepare.assert_not_called()
                    info['state']='MERGED';info['headRefName']='task/another'
                    self.assertEqual(writer.recover_merged_task(payload['repo'],payload['branch'],scope_guard=lambda *a:None)['status'],'preserved');prepare.assert_not_called()
                    info['headRefName']=payload['branch'];(tree/'unpublished').write_text('retain')
                    self.assertEqual(writer.recover_merged_task(payload['repo'],payload['branch'],scope_guard=lambda *a:None)['status'],'preserved');prepare.assert_not_called()
                    (tree/'unpublished').unlink()
                    with patch.object(writer.command_catalog_bridge,'publish',return_value={'status':'pending'}):
                        blocked=writer.recover_merged_task(payload['repo'],payload['branch'],scope_guard=lambda *a:None)
                        self.assertEqual(blocked['reason'],'merged-catalog-not-verified')
                        self.assertEqual(json.loads(record.read_text())['status'],'queued')
                    result=writer.recover_merged_task(payload['repo'],payload['branch'],scope_guard=lambda *a:None)
                self.assertEqual(result['status'],'merged');self.assertEqual(json.loads(record.read_text())['status'],'merged')
                self.assertEqual(writer._ok(repo,'branch','--format=%(refname:short)'),'main')

    def test_cleanup_checks_integration_against_fresh_canonical_tracking(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch.object(writer,'STATE_ROOT',root/'state'),patch.object(writer,'WORKTREE_ROOT',root/'worktrees'):
                repo,remote,tree,payload=self.fixture(root)
                fixtures.git(['worktree','remove',str(tree)],repo)
                old=writer._ok(repo,'rev-parse','origin/main^')
                fixtures.git(['update-ref','refs/remotes/origin/main',old],repo)
                result=writer.cleanup_terminal_task(payload['repo'],payload['branch'],expected_head=payload['integrated_head'],canonical_sha=payload['merge_sha'],scope_guard=lambda *args:None,preservation_chat_id='01a15d5d-1567-7b20-915f-d9e72f0af83a')
                self.assertEqual(result['removed'],['remote-branch','local-branch'])
                self.assertEqual(writer._ok(repo,'rev-parse','origin/main'),payload['merge_sha'])

    def test_missing_historical_checkout_keeps_verified_bundle_before_ref_deletion(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch.object(writer,'STATE_ROOT',root/'state'),patch.object(writer,'WORKTREE_ROOT',root/'worktrees'):
                repo,remote,tree,payload=self.fixture(root)
                payload['roadmap_prompt_id']='123456'
                writer._atomic_json(writer._task_record(repo,payload['task_id']),payload)
                fixtures.git(['worktree','remove',str(tree)],repo)
                self.assertEqual(gc.collect_record(payload)['removed'],[])
                calls=[]
                with patch.object(gc.sqlite3,'connect',side_effect=AssertionError('historical DB must stay frozen')):
                    result=writer.cleanup_terminal_task(payload['repo'],payload['branch'],
                        expected_head=payload['integrated_head'],canonical_sha=payload['merge_sha'],
                        scope_guard=lambda *args:calls.append(args),
                        preservation_chat_id='01a15d5d-1567-7b20-915f-d9e72f0af83a')
                self.assertEqual(result['removed'],['remote-branch','local-branch'])
                self.assertTrue(calls)
                self.assertTrue(gc.preserved_integrated_history(payload,payload['integrated_head'],'origin/main'))
                bundles=list((root/'state'/'preserved-refs').glob('*/*/commits.bundle'))
                self.assertEqual(len(bundles),1)
                self.assertEqual(bundles[0].stat().st_mode&0o777,0o600)
                bundles[0].unlink()
                self.assertFalse(gc.preserved_integrated_history(payload,payload['integrated_head'],'origin/main'))

    def review(self,root,repo,tree,payload,disposition='integrated'):
        import hashlib
        head=writer._ok(tree,'rev-parse','HEAD')
        status=writer._git(tree,'status','--porcelain=v1','-z','--untracked-files=all').stdout
        value={'worktree':str(tree),'expected_head':head,'canonical_sha':writer._ok(repo,'rev-parse','origin/main'),
               'status_sha256':hashlib.sha256(status.encode()).hexdigest(),'disposition':disposition,
               'replacement_commit':writer._ok(repo,'rev-parse','origin/main'),
               'chat_id':'01a145f5-8e5c-7842-bd33-97f757614c7d',
               'index_sha256':hashlib.sha256(writer._git(tree,'diff','--cached','--binary','--full-index','HEAD').stdout.encode()).hexdigest(),
               'worktree_fingerprint':hashlib.sha256(json.dumps(gc.worktree_snapshot(tree),sort_keys=True).encode()).hexdigest(),
               'inactive_confirmation':'User reports no active chats; reviewed completed work'}
        p=root/'review.json';p.write_text(json.dumps(value));return p

    def test_complete_dirty_ignored_index_and_symlink_preservation_and_rerun(self):
        import tarfile
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch.object(writer,'STATE_ROOT',root/'state'),patch.object(writer,'WORKTREE_ROOT',root/'worktrees'):
                repo,remote,tree,payload=self.fixture(root)
                (tree/'integrated.txt').write_text('staged contribution')
                fixtures.git(['add','integrated.txt'],tree)
                (tree/'integrated.txt').write_text('local contribution')
                exclude=Path(writer._ok(repo,'rev-parse','--git-path','info/exclude'))
                if not exclude.is_absolute():exclude=repo/exclude
                with exclude.open('a') as stream:stream.write('only-copy.db\n')
                (tree/'only-copy.db').write_bytes(b'private ignored original')
                os.link(tree/'only-copy.db',tree/'hardlinked-original')
                external=root/'external';external.write_text('outside tree')
                (tree/'link').symlink_to(external)
                review=self.review(root,repo,tree,payload)
                result=gc.archive_reviewed_worktree(repo,review)
                self.assertEqual(result['status'],'archived');self.assertFalse(tree.exists());self.assertTrue(external.exists())
                self.assertEqual((Path(result['original'])/'only-copy.db').read_bytes(),b'private ignored original')
                archive=Path(result['preservation'])
                with tarfile.open(archive/'contents.tar.gz') as tar:
                    self.assertEqual(tar.extractfile('only-copy.db').read(),b'private ignored original')
                    self.assertEqual(tar.extractfile('integrated.txt').read(),b'local contribution')
                    self.assertTrue(tar.getmember('link').issym())
                self.assertIn(b'staged contribution',(archive/'index.patch').read_bytes())
                self.assertEqual(gc.archive_reviewed_worktree(repo,review),result)
                self.assertEqual(0,fixtures.git(['show-ref','--verify','refs/heads/'+payload['branch']],remote).returncode)

    def test_cross_device_archival_keeps_actual_source_and_durable_original_copy(self):
        import errno
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch.object(writer,'STATE_ROOT',root/'state'),patch.object(writer,'WORKTREE_ROOT',root/'worktrees'):
                repo,remote,tree,payload=self.fixture(root)
                (tree/'local.txt').write_text('valid local original')
                (tree/'link').symlink_to('local.txt')
                expected=gc.worktree_snapshot(tree);review=self.review(root,repo,tree,payload)
                rename=os.rename;blocked=[]
                def cross_device(src,dst,*args,**kwargs):
                    if Path(src)==tree and not blocked:
                        blocked.append(True);raise OSError(errno.EXDEV,'cross-device')
                    return rename(src,dst,*args,**kwargs)
                with patch.object(os,'rename',side_effect=cross_device):
                    result=gc.archive_reviewed_worktree(repo,review)
                self.assertEqual(result['status'],'archived');self.assertFalse(tree.exists())
                original=Path(result['original']);retained=Path(result['retained_source'])
                self.assertEqual(gc.worktree_snapshot(original),expected)
                self.assertEqual(gc.worktree_snapshot(retained),expected)
                self.assertEqual(retained.parent.stat().st_mode&0o777,0o700)
                (retained/'late-write').write_text('still recoverable')
                self.assertTrue((retained/'late-write').exists())
                self.assertEqual(gc.archive_reviewed_worktree(repo,review),result)

    def test_cross_device_copy_failure_restores_source_without_deregistering(self):
        import errno,shutil
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch.object(writer,'STATE_ROOT',root/'state'),patch.object(writer,'WORKTREE_ROOT',root/'worktrees'):
                repo,remote,tree,payload=self.fixture(root);review=self.review(root,repo,tree,payload)
                rename=os.rename;blocked=[]
                def cross_device(src,dst,*args,**kwargs):
                    if Path(src)==tree and not blocked:
                        blocked.append(True);raise OSError(errno.EXDEV,'cross-device')
                    return rename(src,dst,*args,**kwargs)
                def fail_copy(*args,**kwargs):
                    receipts=list((root/'state'/'preserved-worktrees').glob('*/*/receipt.json'))
                    self.assertEqual(len(receipts),1)
                    saved=json.loads(receipts[0].read_text())
                    self.assertTrue(Path(saved['retained_source']).is_dir())
                    raise OSError('copy failed')
                with patch.object(os,'rename',side_effect=cross_device),patch.object(shutil,'copytree',side_effect=fail_copy):
                    with self.assertRaisesRegex(OSError,'copy failed'):
                        gc.archive_reviewed_worktree(repo,review)
                self.assertTrue(tree.exists())
                self.assertIn(str(tree),writer._ok(repo,'worktree','list','--porcelain'))

    def test_reviewed_patch_equivalent_collection_preserves_originals_and_remote_tip_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch.object(writer,'STATE_ROOT',root/'state'),patch.object(writer,'WORKTREE_ROOT',root/'worktrees'):
                repo,remote,tree,payload=self.fixture(root)
                # Simulate the original checkout surviving an integrator rebase.
                self.assertEqual(0,fixtures.git(['commit','--amend','-m','equivalent original'],tree).returncode)
                tip=writer._ok(tree,'rev-parse','HEAD')
                self.assertNotEqual(tip,payload['integrated_head'])
                review=self.review(root,repo,tree,payload,'patch-equivalent')
                archived=gc.archive_reviewed_worktree(repo,review)
                self.assertTrue(gc.preserved_patch_equivalent(payload,tip,'origin/main'))
                result=gc.collect_record(payload)
                self.assertEqual(result,{'removed':['remote-branch','local-branch']})
                self.assertTrue((Path(archived['original'])/'integrated.txt').is_file())
                self.assertTrue((Path(archived['preservation'])/'commits.bundle').is_file())
                self.assertNotEqual(0,fixtures.git(['show-ref','--verify','refs/heads/'+payload['branch']],remote).returncode)

    def test_closed_equivalent_source_requires_receipt_and_verified_private_preservation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch.object(writer,'STATE_ROOT',root/'state'),patch.object(writer,'WORKTREE_ROOT',root/'worktrees'):
                repo,remote,tree,payload=self.fixture(root)
                writer._ok(tree,'commit','--amend','-m','closed original')
                tip=writer._ok(tree,'rev-parse','HEAD');canonical=payload['merge_sha']
                writer._ok(tree,'push','origin',tip+':refs/heads/fixture-original-object')
                writer._ok(remote,'update-ref','refs/heads/'+payload['branch'],tip)
                payload.pop('merge_sha');payload.pop('integrated_head')
                payload.update(status='queued',head_sha=tip,pr_number=19)
                record=writer._task_record(repo,payload['task_id']);writer._atomic_json(record,payload)
                original=writer.run
                def provider(args,cwd=None,timeout=300):
                    if args[:3]==['gh','pr','view']:return fixtures.cp(stdout=json.dumps(dict(state='CLOSED',headRefName=payload['branch'],headRefOid=tip,baseRefName='main',mergeCommit=None)))
                    return original(args,cwd,timeout)
                with patch.object(writer,'run',side_effect=provider):
                    writer.retire_integrated_closed_task(payload['repo'],payload['branch'],expected_head=tip,canonical_sha=canonical,chat_id='01a15d5d-1567-7b20-915f-d9e72f0af83a',reason='Reviewed byte-identical replacement',scope_guard=lambda *a:None,allow_patch_equivalent=True)
                payload=json.loads(record.read_text())
                self.assertFalse(gc.preserved_patch_equivalent(payload,tip,'origin/main'))
                archived=gc.archive_reviewed_worktree(repo,self.review(root,repo,tree,payload,'patch-equivalent'))
                self.assertTrue(gc.preserved_patch_equivalent(payload,tip,'origin/main'))
                unsafe=dict(payload);unsafe.pop('closed_pr_retirement')
                self.assertFalse(gc.preserved_patch_equivalent(unsafe,tip,'origin/main'))
                self.assertEqual(gc.collect_record(payload),{'removed':['remote-branch','local-branch']})
                self.assertEqual((Path(archived['original'])/'integrated.txt').read_text(),'integrated\n')
                self.assertTrue((Path(archived['preservation'])/'commits.bundle').is_file())
                self.assertEqual(json.loads(record.read_text())['status'],'superseded')

    def test_archived_equivalent_tip_does_not_authorize_changed_branch_or_missing_bundle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch.object(writer,'STATE_ROOT',root/'state'),patch.object(writer,'WORKTREE_ROOT',root/'worktrees'):
                repo,remote,tree,payload=self.fixture(root)
                fixtures.git(['commit','--amend','-m','equivalent original'],tree)
                tip=writer._ok(tree,'rev-parse','HEAD')
                archived=gc.archive_reviewed_worktree(repo,self.review(root,repo,tree,payload,'patch-equivalent'))
                bundle=Path(archived['preservation'])/'commits.bundle'
                original=bundle.read_bytes();bundle.write_bytes(b'corrupt')
                self.assertFalse(gc.preserved_patch_equivalent(payload,tip,'origin/main'))
                self.assertEqual(gc.collect_record(payload)['removed'],[])
                bundle.write_bytes(original)
                self.assertTrue(gc.preserved_patch_equivalent(payload,tip,'origin/main'))
                self.assertFalse(gc.preserved_patch_equivalent(payload,payload['integrated_head'],'origin/main'))
                ancestor=writer._ok(repo,'rev-parse','origin/main^')
                fixtures.git(['update-ref','refs/heads/'+payload['branch'],ancestor],remote)
                blocked=gc.collect_record(payload)
                self.assertEqual(blocked['reason'],'remote-changed-or-active')
                self.assertEqual(blocked['removed'],[])
                self.assertEqual(writer._ok(repo,'rev-parse',payload['branch']),tip)
                fixtures.git(['update-ref','refs/heads/'+payload['branch'],payload['integrated_head']],remote)
                # A newly recreated task directory also invalidates the archival receipt.
                tree.mkdir();self.assertFalse(gc.preserved_patch_equivalent(payload,tip,'origin/main'))

    def test_explicit_terminal_history_review_preserves_dirty_originals_and_removes_refs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch.object(writer,'STATE_ROOT',root/'state'),patch.object(writer,'WORKTREE_ROOT',root/'worktrees'):
                repo,remote,tree,payload=self.fixture(root)
                payload.update(status='superseded',roadmap_prompt_id='123456',terminal_evidence='Already superseded prototype')
                record=writer._task_record(repo,payload['task_id']);writer._atomic_json(record,payload)
                (tree/'unpublished.txt').write_text('preserve unpublished prototype')
                review=self.review(root,repo,tree,payload)
                with self.assertRaisesRegex(ValueError,'active or frozen'):
                    gc.archive_reviewed_worktree(repo,review,allow_reviewed_terminal_history=True)
                with patch.object(gc.sqlite3,'connect',side_effect=AssertionError('historical DB must stay frozen')):
                    receipt=gc.archive_reviewed_worktree(repo,review,scope_guard=lambda *args:None,allow_reviewed_terminal_history=True)
                    result=writer.cleanup_terminal_task(payload['repo'],payload['branch'],expected_head=payload['integrated_head'],canonical_sha=payload['merge_sha'],scope_guard=lambda *args:None,preservation_chat_id='01a15d5d-1567-7b20-915f-d9e72f0af83a')
                self.assertEqual(result['removed'],['remote-branch','local-branch'])
                self.assertEqual((Path(receipt['original'])/'unpublished.txt').read_text(),'preserve unpublished prototype')
                self.assertEqual(json.loads(record.read_text())['status'],'superseded')

    def test_reviewed_frozen_patch_equivalent_tip_is_collected_without_recapturing_as_ancestor(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch.object(writer,'STATE_ROOT',root/'state'),patch.object(writer,'WORKTREE_ROOT',root/'worktrees'):
                repo,remote,tree,payload=self.fixture(root)
                fixtures.git(['commit','--amend','-m','equivalent original'],tree)
                tip=writer._ok(tree,'rev-parse','HEAD');payload['roadmap_prompt_id']='123456'
                writer._atomic_json(writer._task_record(repo,payload['task_id']),payload)
                review=self.review(root,repo,tree,payload,'patch-equivalent')
                gc.archive_reviewed_worktree(repo,review,scope_guard=lambda *args:None,allow_reviewed_terminal_history=True)
                with patch.object(gc.sqlite3,'connect',side_effect=AssertionError('historical DB must stay frozen')):
                    result=writer.cleanup_terminal_task(payload['repo'],payload['branch'],expected_head=tip,canonical_sha=payload['merge_sha'],scope_guard=lambda *args:None,preservation_chat_id='01a15d5d-1567-7b20-915f-d9e72f0af83a')
                self.assertEqual(result['removed'],['remote-branch','local-branch'])

    def test_active_and_frozen_owners_remain_untouched(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch.object(writer,'STATE_ROOT',root/'state'),patch.object(writer,'WORKTREE_ROOT',root/'worktrees'):
                repo,remote,tree,payload=self.fixture(root);review=self.review(root,repo,tree,payload)
                for status,roadmap in [('active',None),('queued',None),('merged','123456')]:
                    payload.update(status=status,roadmap_prompt_id=roadmap)
                    writer._atomic_json(writer._task_record(repo,payload['task_id']),payload)
                    with self.assertRaisesRegex(ValueError,'active or frozen'):gc.archive_reviewed_worktree(repo,review)
                    self.assertTrue(tree.exists())

    def test_web_task_provenance_archives_only_exact_owner_and_collects_refs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch.object(writer,'STATE_ROOT',root/'state'),patch.object(writer,'WORKTREE_ROOT',root/'worktrees'):
                repo,remote,tree,payload=self.fixture(root)
                payload.update(actor='chatgpt-web',integration='local-fast-forward',
                               integration_state='merged',head_sha=payload['integrated_head'])
                record=writer._task_record(repo,payload['task_id'])
                writer._atomic_json(record,payload)
                review=self.review(root,repo,tree,payload)
                value=json.loads(review.read_text());value.pop('chat_id')
                value['task_id']=payload['task_id'];review.write_text(json.dumps(value))
                guard=lambda *args:None
                tip=payload['integrated_head']
                kwargs=dict(scope_guard=guard,allow_integrated_history=True,task_id=payload['task_id'])
                with self.assertRaisesRegex(ValueError,'exact integrated review'):
                    gc.archive_reviewed_worktree(repo,review,allow_integrated_history=True,task_id=payload['task_id'])
                with self.assertRaisesRegex(ValueError,'exact integrated review'):
                    gc.archive_reviewed_worktree(repo,review,**dict(kwargs,task_id='another'))
                for field, bad in [('actor','codex'),('status','active'),('head_sha','0'*40),('roadmap_prompt_id','123456')]:
                    writer._atomic_json(record,dict(payload,**{field:bad}))
                    with self.assertRaisesRegex(ValueError,'provenance'):
                        gc.archive_reviewed_worktree(repo,review,**kwargs)
                    self.assertTrue(tree.exists())
                writer._atomic_json(record,payload)
                with self.assertRaisesRegex(ValueError,'must be archived'):
                    writer.cleanup_terminal_task(payload['repo'],payload['branch'],expected_head=tip,
                        canonical_sha=payload['merge_sha'],scope_guard=guard,preservation_task_id=payload['task_id'])
                # The only copy of an ignored artifact must survive as original.
                exclude=Path(writer._ok(repo,'rev-parse','--git-path','info/exclude'))
                if not exclude.is_absolute():exclude=repo/exclude
                with exclude.open('a') as stream:stream.write('private-artifact\n')
                (tree/'private-artifact').write_text('synthetic artifact')
                review=self.review(root,repo,tree,payload)
                value=json.loads(review.read_text());value.pop('chat_id');value['task_id']=payload['task_id']
                review.write_text(json.dumps(value))
                receipt=gc.archive_reviewed_worktree(repo,review,**kwargs)
                self.assertEqual('archived',receipt['status'])
                self.assertEqual('synthetic artifact',(Path(receipt['original'])/'private-artifact').read_text())
                self.assertTrue(gc.preserved_integrated_history(payload,tip,'origin/main'))
                self.assertFalse(gc.preserved_integrated_history(dict(payload,task_id='other'),tip,'origin/main'))
                result=writer.cleanup_terminal_task(payload['repo'],payload['branch'],expected_head=tip,
                    canonical_sha=payload['merge_sha'],scope_guard=guard,preservation_task_id=payload['task_id'])
                self.assertEqual(['remote-branch','local-branch'],result['removed'])
                self.assertEqual('merged',json.loads(record.read_text())['status'])

    def test_web_task_ref_only_preserves_bundle_without_chat_uuid(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch.object(writer,'STATE_ROOT',root/'state'),patch.object(writer,'WORKTREE_ROOT',root/'worktrees'):
                repo,remote,tree,payload=self.fixture(root)
                payload.update(actor='chatgpt-web',integration='local-fast-forward',
                               integration_state='merged',head_sha=payload['integrated_head'])
                writer._atomic_json(writer._task_record(repo,payload['task_id']),payload)
                self.assertEqual(0,fixtures.git(['worktree','remove',str(tree)],repo).returncode)
                tip=payload['integrated_head']
                result=writer.cleanup_terminal_task(payload['repo'],payload['branch'],expected_head=tip,
                    canonical_sha=payload['merge_sha'],scope_guard=lambda *args:None,preservation_task_id=payload['task_id'])
                self.assertEqual(['remote-branch','local-branch'],result['removed'])
                self.assertTrue(gc.preserved_integrated_history(payload,tip,'origin/main'))
                reviews=list((writer.STATE_ROOT/'preserved-refs').glob('*/*/review.json'))
                self.assertEqual(1,len(reviews))
                proof=json.loads(reviews[0].read_text())
                self.assertEqual(payload['task_id'],proof['task_id'])
                self.assertNotIn('chat_id',proof)

    def test_explicit_integrated_history_preserves_original_then_collects_only_refs(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch.object(writer,'STATE_ROOT',root/'state'),patch.object(writer,'WORKTREE_ROOT',root/'worktrees'):
                repo,remote,tree,payload=self.fixture(root)
                payload['roadmap_prompt_id']='123456'
                writer._atomic_json(writer._task_record(repo,payload['task_id']),payload)
                review=self.review(root,repo,tree,payload)
                with patch.object(gc.sqlite3,'connect',side_effect=AssertionError('historical DB must stay frozen')):
                    receipt=gc.archive_reviewed_worktree(repo,review,allow_integrated_history=True)
                    tip=payload['integrated_head']
                    self.assertTrue(gc.preserved_integrated_history(payload,tip,'origin/main'))
                    self.assertEqual(gc.collect_record(payload)['removed'],['remote-branch','local-branch'])
                self.assertEqual(writer._ok(repo,'branch','--format=%(refname:short)'),'main')
                self.assertTrue((Path(receipt['original'])/'integrated.txt').is_file())
                self.assertFalse(gc.preserved_integrated_history(payload,'0'*40,'origin/main'))
                (Path(receipt['preservation'])/'commits.bundle').unlink()
                self.assertFalse(gc.preserved_integrated_history(payload,tip,'origin/main'))

    def archived_codex_task(self, *, archive=True, outside=False, named=False, canonical="main"):
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(writer, 'STATE_ROOT', root / 'state'))
        self.enterContext(patch.object(writer, 'WORKTREE_ROOT', root / 'worktrees'))
        self.enterContext(patch.object(Path, 'home', return_value=root))
        repo, remote, tree, task = self.fixture(root)
        folder = task['repo'].replace('/', '_') if named else 'session'
        parent = root / ('other' if outside else '.codex/worktrees') / folder
        parent.mkdir(parents=True)
        checkout = parent / (task['task_id'] if named else repo.name)
        writer._ok(repo, 'worktree', 'move', str(tree), str(checkout))
        tip = task['integrated_head']
        task.update(worktree=str(checkout), actor='codex-desktop:fixture',
                    head_sha=tip, integration_state='merged', integration='local-fast-forward')
        if named:
            actor_id = '01a15d5d-1567-7b20-915f-d9e72f0af83a'
            actor = f'codex:{actor_id}:fixture' if canonical == 'master' else f'codex {actor_id} | fixture'
            task.update(actor=actor, candidate_sha=tip, canonical_branch=canonical,
                        local_tests=[{'exit_code': 0, 'argv_sha256': 'a' * 64}])
            if canonical != 'main':
                writer._ok(repo, 'push', 'origin', 'HEAD:refs/heads/' + canonical)
                writer._ok(remote, 'symbolic-ref', 'HEAD', 'refs/heads/' + canonical)
                writer._ok(repo, 'symbolic-ref', 'refs/remotes/origin/HEAD',
                           'refs/remotes/origin/' + canonical)
        writer._atomic_json(writer._task_record(repo, task['task_id']), task)
        if archive:
            review = self.review(root, repo, checkout, task)
            receipt = gc.archive_reviewed_worktree(repo, review, allow_integrated_history=True)
            saved = Path(receipt['preservation'])
        else:
            writer._ok(repo, 'worktree', 'remove', str(checkout))
            saved = None
        self.assertFalse(checkout.exists())
        return repo, remote, task, saved

    def collect_codex_task(self, task, **overrides):
        args = dict(expected_head=task['integrated_head'], canonical_sha=task['merge_sha'],
                    scope_guard=lambda *args: None,
                    preservation_chat_id='01a15d5d-1567-7b20-915f-d9e72f0af83a')
        args.update(overrides)
        return writer.cleanup_terminal_task(task['repo'], task['branch'], **args)

    def assert_task_refs(self, repo, remote, task, *, present=True):
        ref = 'refs/heads/' + task['branch']
        for directory in (repo, remote):
            head = fixtures.git(['show-ref', '--verify', ref], directory)
            if present:
                self.assertEqual(head.stdout.split(), [task['integrated_head'], ref])
            else:
                self.assertNotEqual(head.returncode, 0)

    def test_scoped_cleanup_collects_only_archived_codex_refs(self):
        repo, remote, task, saved = self.archived_codex_task()
        for result in (gc.collect_record(task), self.collect_codex_task(task, preservation_chat_id=None)):
            self.assertEqual(result['removed'], [])
        self.assert_task_refs(repo, remote, task)
        # A later fast-forward must retain exact ancestry of the archived task.
        writer._ok(repo, 'checkout', '-b', 'subsequent')
        writer._ok(repo, 'commit', '--allow-empty', '-m', 'further work')
        new_tip = writer._ok(repo, 'rev-parse', 'HEAD')
        writer._ok(repo, 'push', 'origin', 'HEAD:main')
        writer._ok(repo, 'checkout', 'main')
        writer._ok(repo, 'merge', '--ff-only', 'origin/main')
        result = self.collect_codex_task(task, canonical_sha=new_tip)
        self.assertEqual(['remote-branch', 'local-branch'], result['removed'])
        self.assert_task_refs(repo, remote, task, present=False)
        self.assertEqual(new_tip, writer._ok(remote, 'rev-parse', 'main'))
        self.assertEqual((saved / 'original/integrated.txt').read_text(), 'integrated\n')
        self.assertTrue(gc.preserved_integrated_history(task, task['integrated_head'], 'origin/main'))

    def test_named_archived_codex_task_requires_scoped_review_on_live_default(self):
        for canonical in ('main', 'master'):
            with self.subTest(canonical=canonical):
                repo, remote, task, saved = self.archived_codex_task(named=True, canonical=canonical)
                self.assertEqual([], gc.collect_record(task)['removed'])
                self.assertEqual([], self.collect_codex_task(task, preservation_chat_id=None)['removed'])
                self.assert_task_refs(repo, remote, task)
                receipt = self.collect_codex_task(task)
                self.assertEqual(['remote-branch', 'local-branch'], receipt['removed'])
                self.assert_task_refs(repo, remote, task, present=False)
                self.assertEqual(task['merge_sha'], writer._ok(remote, 'rev-parse', 'HEAD'))
                self.assertTrue((saved / 'original/integrated.txt').is_file())
                self.assertTrue(gc._preserved_worktree(task, task['merge_sha'], require_private=True))

    def test_named_archived_codex_task_rejects_missing_or_mismatched_proof(self):
        repo, remote, task, saved = self.archived_codex_task(named=True)
        record = writer._task_record(repo, task['task_id'])
        for change in (dict(actor='codex'), dict(actor='other'), dict(coordination='other'),
                       dict(candidate_sha='0' * 40), dict(canonical_branch='other'),
                       dict(local_tests=[]), dict(local_tests=[{'exit_code': 1, 'argv_sha256': 'a' * 64}]),
                       dict(local_tests=[{'exit_code': 0}]), dict(pr_number=1)):
            with self.subTest(change=change):
                writer._atomic_json(record, {**task, **change})
                if change.get('canonical_branch'):
                    writer._ok(repo, 'push', 'origin', 'HEAD:refs/heads/other')
                self.assertEqual([], self.collect_codex_task(task)['removed'])
                self.assert_task_refs(repo, remote, task)
        writer._atomic_json(record, task)
        (saved / 'original').rename(saved / 'withheld')
        self.assertEqual([], self.collect_codex_task(task)['removed'])
        self.assert_task_refs(repo, remote, task)

    def test_named_codex_archive_default_switch_preserves_refs_even_at_same_sha(self):
        repo, remote, task, _ = self.archived_codex_task(named=True, canonical='master')
        writer._ok(remote, 'symbolic-ref', 'HEAD', 'refs/heads/main')
        self.assertEqual([], self.collect_codex_task(task)['removed'])
        self.assert_task_refs(repo, remote, task)

    def test_codex_archive_cannot_be_replaced_by_ref_only_receipt(self):
        repo, remote, task, _ = self.archived_codex_task(archive=False)
        self.assertEqual([], self.collect_codex_task(task)['removed'])
        self.assert_task_refs(repo, remote, task)

    def test_codex_missing_archive_evidence_keeps_refs(self):
        repo, remote, task, saved = self.archived_codex_task()
        for name in ('commits.bundle', 'receipt.json', 'review.json', 'original'):
            with self.subTest(name=name):
                path = saved / name
                moved = path.rename(saved / 'withheld')
                try:
                    self.assertEqual([], self.collect_codex_task(task)['removed'])
                    self.assert_task_refs(repo, remote, task)
                finally:
                    moved.rename(path)

    def test_codex_recreated_checkout_or_dangling_link_keeps_refs(self):
        repo, remote, task, saved = self.archived_codex_task()
        checkout = Path(task['worktree'])
        checkout.symlink_to(checkout.parent / 'missing')
        self.assertEqual([], self.collect_codex_task(task)['removed'])
        self.assertTrue(checkout.is_symlink())
        checkout.unlink()
        checkout.mkdir()
        (checkout / 'new.txt').write_text('keep')
        self.assertEqual([], self.collect_codex_task(task)['removed'])
        self.assertEqual('keep', (checkout / 'new.txt').read_text())
        self.assert_task_refs(repo, remote, task)

    def test_codex_reappearance_during_remote_check_cannot_delete_either_ref(self):
        repo, remote, task, saved = self.archived_codex_task()
        real_git = writer._git
        checkout = Path(task['worktree'])
        def reappear(cwd, *args, **kwargs):
            result = real_git(cwd, *args, **kwargs)
            if args[:2] == ('ls-remote', '--heads') and args[-1] == 'refs/heads/' + task['branch']:
                checkout.mkdir(exist_ok=True)
            return result
        with patch.object(writer, '_git', side_effect=reappear):
            self.assertEqual([], self.collect_codex_task(task)['removed'])
        self.assertTrue(checkout.is_dir())
        self.assert_task_refs(repo, remote, task)

    def test_codex_archive_rejects_changed_tip_or_changed_owner(self):
        repo, remote, task, saved = self.archived_codex_task()
        record = writer._task_record(repo, task['task_id'])
        for change in (dict(status='active'), dict(roadmap_prompt_id='123456'),
                       dict(integrated_head='0' * 40), dict(head_sha='0' * 40),
                       dict(status='superseded', terminal_evidence='retired')):
            with self.subTest(change=change):
                writer._atomic_json(record, {**task, **change})
                result = self.collect_codex_task(task)
                if change.get('status') == 'active':
                    self.assertEqual('nonterminal', result['reason'])
                else:
                    self.assertEqual([], result['removed'])
                self.assert_task_refs(repo, remote, task)
        writer._atomic_json(record, task)
        old = writer._ok(repo, 'rev-parse', 'main^')
        writer._ok(remote, 'update-ref', 'refs/heads/' + task['branch'], old)
        self.assertEqual([], self.collect_codex_task(task)['removed'])
        self.assertEqual(old, writer._ok(remote, 'rev-parse', task['branch']))
        self.assertEqual(task['integrated_head'], writer._ok(repo, 'rev-parse', task['branch']))

    def test_codex_reattached_branch_keeps_both_refs(self):
        repo, remote, task, saved = self.archived_codex_task()
        other = repo.parent / 'reopened'
        real_git = writer._git

        def reattach(cwd, *args, **kwargs):
            result = real_git(cwd, *args, **kwargs)
            if args[:2] == ('ls-remote', '--heads') and args[-1] == 'refs/heads/' + task['branch']:
                writer._ok(repo, 'worktree', 'add', str(other), task['branch'])
            return result

        with patch.object(writer, '_git', side_effect=reattach):
            self.assertEqual([], self.collect_codex_task(task)['removed'])
        self.assertTrue((other / 'integrated.txt').is_file())
        self.assert_task_refs(repo, remote, task)

    def test_codex_changed_server_main_keeps_both_refs(self):
        repo, remote, task, saved = self.archived_codex_task()
        real_git = writer._git

        def change_main(cwd, *args, **kwargs):
            result = real_git(cwd, *args, **kwargs)
            if args[:2] == ('ls-remote', '--heads') and args[-1] == 'refs/heads/' + task['branch']:
                writer._ok(remote, 'update-ref', 'refs/heads/main', writer._ok(repo, 'rev-parse', 'main^'))
            return result

        with patch.object(writer, '_git', side_effect=change_main):
            self.assertEqual([], self.collect_codex_task(task)['removed'])
        self.assert_task_refs(repo, remote, task)

    def test_codex_removed_original_between_deletions_preserves_local_branch(self):
        repo, remote, task, saved = self.archived_codex_task()
        real_git = writer._git

        def lose_original(cwd, *args, **kwargs):
            result = real_git(cwd, *args, **kwargs)
            if args[:2] == ('push', 'origin') and result.returncode == 0:
                (saved / 'original').rename(saved / 'withheld')
            return result

        with patch.object(writer, '_git', side_effect=lose_original):
            self.assertEqual(['remote-branch'], self.collect_codex_task(task)['removed'])
        self.assertEqual(task['integrated_head'], writer._ok(repo, 'rev-parse', task['branch']))
        (saved / 'withheld').rename(saved / 'original')
        self.assertEqual(['local-branch'], self.collect_codex_task(task)['removed'])
        self.assert_task_refs(repo, remote, task, present=False)

    def test_other_unmanaged_archive_remains_outside_codex_cleanup(self):
        repo, remote, task, saved = self.archived_codex_task(outside=True)
        self.assertEqual([], self.collect_codex_task(task)['removed'])
        self.assert_task_refs(repo, remote, task)

    def test_superseded_integrated_history_requires_positive_terminal_evidence(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch.object(writer,'STATE_ROOT',root/'state'),patch.object(writer,'WORKTREE_ROOT',root/'worktrees'):
                repo,remote,tree,payload=self.fixture(root)
                payload.update(status='superseded',roadmap_prompt_id='123456')
                record=writer._task_record(repo,payload['task_id']);writer._atomic_json(record,payload)
                review=self.review(root,repo,tree,payload)
                with self.assertRaisesRegex(ValueError,'active or frozen'):
                    gc.archive_reviewed_worktree(repo,review,allow_integrated_history=True)
                payload['terminal_evidence']='Reviewed obsolete task; original commits integrated'
                writer._atomic_json(record,payload)
                receipt=gc.archive_reviewed_worktree(repo,review,allow_integrated_history=True)
                self.assertEqual(gc.collect_record(payload)['removed'],['remote-branch','local-branch'])
                self.assertEqual(json.loads(record.read_text())['status'],'superseded')
                self.assertTrue(Path(receipt['original']).is_dir())

    def test_same_status_with_new_file_contents_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch.object(writer,'STATE_ROOT',root/'state'),patch.object(writer,'WORKTREE_ROOT',root/'worktrees'):
                repo,remote,tree,payload=self.fixture(root)
                (tree/'integrated.txt').write_text('reviewed dirty text')
                review=self.review(root,repo,tree,payload)
                (tree/'integrated.txt').write_text('unreviewed dirty text')
                with self.assertRaisesRegex(ValueError,'contents changed'):gc.archive_reviewed_worktree(repo,review)
                self.assertEqual((tree/'integrated.txt').read_text(),'unreviewed dirty text')

    def test_only_positive_modern_numeric_receipts_allow_collection(self):
        basic={'task_id':'123456','status':'merged','worktree':'/tmp/modern'}
        self.assertFalse(gc.c3_allows(basic))
        proved={**basic,'pr_number':1,'integration_state':'merged','integrated_head':'a'*40,'merge_sha':'b'*40}
        self.assertTrue(gc.c3_allows(proved))
        self.assertFalse(gc.c3_allows({**proved,'roadmap_prompt_id':'123456'}))
        self.assertFalse(gc.c3_allows({**proved,'worktree':'/home/fixture/.local/share/c3-symphony/legacy'}))

    def test_stale_review_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch.object(writer,'STATE_ROOT',root/'state'),patch.object(writer,'WORKTREE_ROOT',root/'worktrees'):
                repo,remote,tree,payload=self.fixture(root);review=self.review(root,repo,tree,payload)
                (tree/'changed').write_text('new work')
                with self.assertRaisesRegex(ValueError,'changed'):gc.archive_reviewed_worktree(repo,review)
                self.assertEqual((tree/'changed').read_text(),'new work')

    def test_change_during_copy_never_removes_source(self):
        import tarfile
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch.object(writer,'STATE_ROOT',root/'state'),patch.object(writer,'WORKTREE_ROOT',root/'worktrees'):
                repo,remote,tree,payload=self.fixture(root);review=self.review(root,repo,tree,payload)
                original=tarfile.TarFile.addfile;changed=False
                def concurrent(tar,*args,**kwargs):
                    nonlocal changed
                    if not changed:(tree/'integrated.txt').write_text('concurrent update');changed=True
                    return original(tar,*args,**kwargs)
                with patch.object(tarfile.TarFile,'addfile',concurrent):
                    with self.assertRaisesRegex(ValueError,'stability|readback'):gc.archive_reviewed_worktree(repo,review)
                self.assertTrue(tree.exists());self.assertEqual((tree/'integrated.txt').read_text(),'concurrent update')

    def split_tip_fixture(self, root):
        repo,remote,tree,payload=self.fixture(root)
        (tree/'late-source.txt').write_text('valid source integrated by later PR\n')
        fixtures.git(['add','late-source.txt'],tree)
        self.assertEqual(fixtures.git(['commit','-m','late valid source'],tree).returncode,0)
        tip=writer._ok(tree,'rev-parse','HEAD')
        self.assertEqual(fixtures.git(['push','origin','HEAD:main'],tree).returncode,0)
        fixtures.git(['fetch','origin'],repo)
        receipt=gc.archive_reviewed_worktree(repo,self.review(root,repo,tree,payload))
        return repo,remote,tree,payload,tip,receipt

    def test_independently_integrated_local_and_exact_remote_tips_are_collected_after_preservation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp)
            with patch.object(writer,'STATE_ROOT',root/'state'),patch.object(writer,'WORKTREE_ROOT',root/'worktrees'):
                repo,remote,tree,payload,tip,receipt=self.split_tip_fixture(root)
                before=writer._task_record(repo,'gc-example').read_bytes()
                self.assertTrue(gc.preserved_integrated_split_tips(payload,tip,payload['integrated_head'],'origin/main'))
                self.assertEqual(gc.collect_record(payload),{'removed':['remote-branch','local-branch']})
                self.assertEqual(writer._task_record(repo,'gc-example').read_bytes(),before)
                self.assertEqual((Path(receipt['original'])/'late-source.txt').read_text(),'valid source integrated by later PR\n')
                self.assertEqual(writer._ok(repo,'rev-parse','origin/main'),tip)

    def test_split_tip_cleanup_refuses_changed_remote_or_lost_preservation(self):
        for failure in ['remote','bundle','recreated']:
            with self.subTest(failure=failure),tempfile.TemporaryDirectory() as tmp:
                root=Path(tmp)
                with patch.object(writer,'STATE_ROOT',root/'state'),patch.object(writer,'WORKTREE_ROOT',root/'worktrees'):
                    repo,remote,tree,payload,tip,receipt=self.split_tip_fixture(root)
                    if failure=='remote':
                        # Even another already integrated ancestor is unexpected.
                        ancestor=writer._ok(repo,'rev-parse',payload['integrated_head']+'^')
                        fixtures.git(['update-ref','refs/heads/'+payload['branch'],ancestor],remote)
                    elif failure=='bundle':(Path(receipt['preservation'])/'commits.bundle').write_bytes(b'corrupt')
                    else:tree.mkdir()
                    self.assertEqual(gc.collect_record(payload)['removed'],[])
                    self.assertEqual(writer._ok(repo,'rev-parse','refs/heads/'+payload['branch']),tip)
                    self.assertEqual(fixtures.git(['show-ref','--verify','refs/heads/'+payload['branch']],remote).returncode,0)
