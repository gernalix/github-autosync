import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import autosync_core
import github_credentials as credentials
import repo_single_writer


class GitHubCredentialBoundaryTests(unittest.TestCase):
    def test_only_lookup_reads_the_provider(self):
        env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
                   GIT_TERMINAL_PROMPT="0", GIT_ALLOW_PROTOCOL="file")
        helper = credentials.git_credential_helper()
        command = ["git", "-c", "credential.helper=", "-c", "credential.helper=" + helper, "credential"]
        for operation in ("approve", "reject", "fill", "approve", "reject"):
            body = "protocol=https\nhost=github.com\n"
            if operation != "fill":
                body += "username=inert\npassword=demo-only\n"
            result = subprocess.run(command + [operation], input=body + "\n", text=True,
                                    cwd=self.root, env=env, capture_output=True, timeout=10)
            self.assertEqual(result.returncode, 0)
            self.assertFalse(result.stderr)
            if operation != "fill":
                self.assertFalse(result.stdout)
        self.assertEqual((self.root / "count").read_text(), "1")
        self.assertFalse((self.root / "askpass-called").exists())

    def setUp(self):
        self.temp=tempfile.TemporaryDirectory();self.addCleanup(self.temp.cleanup)
        self.root=Path(self.temp.name)
        self.bws=self.root/'bws-credential'
        self.bws.write_text('''#!/usr/bin/env python3
import os,pathlib,sys
assert not any(k in os.environ for k in ['GH_TOKEN','GITHUB_TOKEN','BWS_ACCESS_TOKEN','GH_DEBUG'])
args=sys.argv[1:]
assert args[:5]==['--ref',os.environ.get('EXPECTED_REFERENCE','FEDORA_GITHUB_ENV'),'--var','GH_TOKEN=GITHUB_TOKEN','--']
p=pathlib.Path(__file__).with_name('count');n=int(p.read_text())+1 if p.exists() else 1;p.write_text(str(n))
cmd=args[5:]
os.execvpe(cmd[0],cmd,dict(os.environ,GH_TOKEN='inert-'+str(n)))
''');self.bws.chmod(0o755)
        self.gh=self.root/'gh'
        self.gh.write_text('''#!/usr/bin/env python3
import os,pathlib,sys
p=pathlib.Path(__file__).with_name('count');n=int(p.read_text())
assert os.environ.get('GH_TOKEN')=='inert-'+str(n)
assert not any(k in os.environ for k in ['GITHUB_TOKEN','BWS_ACCESS_TOKEN','GH_DEBUG'])
pathlib.Path(__file__).with_name('gh-called').write_text('called')
if sys.argv[1:]==['auth','git-credential','get']:
 text=''
 for line in sys.stdin:
  if not line.strip():break
  text+=line
 assert 'host=github.com' in text
 print('username=inert-user\\npassword='+os.environ['GH_TOKEN']+'\\n')
else:print('accepted-'+str(n))
''');self.gh.chmod(0o755)
        def runtime(reference=credentials.REFERENCE):
            return [str(self.bws), '--ref', reference, '--var', 'GH_TOKEN=GITHUB_TOKEN', '--']

        p=patch.object(credentials,'runtime_command',side_effect=runtime);p.start();self.addCleanup(p.stop)
        askpass=self.root/'askpass'
        askpass.write_text('#!/bin/sh\nprintf called > "'+str(self.root/'askpass-called')+'"\nexit 1\n');askpass.chmod(0o755)
        p=patch.dict(os.environ,{'PATH':str(self.root)+':'+os.environ['PATH'],'GH_TOKEN':'inert-old','GITHUB_TOKEN':'inert-old','BWS_ACCESS_TOKEN':'inert-bootstrap','GH_DEBUG':'api','GIT_ASKPASS':str(askpass)});p.start();self.addCleanup(p.stop)

    def test_both_clients_fetch_fresh_values_without_parent_or_debug_leak(self):
        for i,run in enumerate([autosync_core.run,repo_single_writer.run],1):
            result=run(['gh','api','repos/fixture'])
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertEqual(result.stdout.strip(),'accepted-'+str(i))
        self.assertEqual(os.environ['GH_TOKEN'],'inert-old')
        self.assertNotIn('inert-',result.stdout+result.stderr)

    def test_vault_failure_does_not_execute_native_gh(self):
        self.bws.write_text('#!/bin/sh\nexit 37\n')
        for run in [autosync_core.run,repo_single_writer.run]:
            result=run(['gh','api','repos/fixture'])
            self.assertEqual(result.returncode,37)
        self.assertFalse((self.root/'gh-called').exists())

    def test_non_github_commands_preserve_explicit_environment(self):
        result=autosync_core.run(['/bin/sh','-c','printf %s "$MARKER"'],env={'MARKER':'non-secret-fixture'})
        self.assertEqual(result.stdout,'non-secret-fixture')
        self.assertFalse((self.root/'count').exists())

    def test_scoped_reference_is_used_by_gh_and_git_helpers(self):
        reference = 'FEDORA_FIXTURE_GITHUB_ENV'
        with patch.dict(os.environ, {credentials.REFERENCE_ENV: reference, 'EXPECTED_REFERENCE': reference}):
            command, child_env = credentials.prepare_process(['gh', 'api', 'repos/fixture'])
            self.assertNotIn(credentials.REFERENCE_ENV, child_env)
            result = subprocess.run(command, env=child_env, capture_output=True, text=True, timeout=15)
            self.assertEqual(result.stdout.strip(), 'accepted-1', result.stderr)
            self.assertEqual(result.returncode, 0)

            env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
                       GIT_TERMINAL_PROMPT='0')
            for helper in (credentials.git_credential_helper(),
                           credentials.git_credential_helper(reference)):
                result = subprocess.run(
                    ['git', '-c', 'credential.helper=', '-c', 'credential.helper=' + helper,
                     'credential', 'fill'],
                    input='protocol=https\nhost=github.com\n\n', env=env, cwd=self.root,
                    capture_output=True, text=True, timeout=15,
                )
                self.assertEqual(result.returncode, 0, result.stderr)

    def test_git_private_credential_protocol_uses_vault_helper(self):
        env=dict(os.environ,GIT_CONFIG_GLOBAL=os.devnull,GIT_CONFIG_SYSTEM=os.devnull,GIT_TERMINAL_PROMPT='0')
        result=subprocess.run(['git','-c','credential.helper=','-c','credential.helper='+credentials.git_credential_helper(),'credential','fill'],input='protocol=https\nhost=github.com\n\n',timeout=15,capture_output=True,text=True,env=env,cwd=self.root)
        self.assertEqual(result.returncode,0,result.stderr)
        fields=dict(line.split('=',1) for line in result.stdout.splitlines() if '=' in line)
        self.assertEqual(fields['password'],'inert-1')
        self.assertFalse(result.stderr)

    def test_git_does_not_use_other_helpers_on_vault_failure(self):
        self.bws.write_text('#!/bin/sh\nexit 37\n')
        env=dict(os.environ,GIT_CONFIG_GLOBAL=os.devnull,GIT_CONFIG_SYSTEM=os.devnull,GIT_TERMINAL_PROMPT='0')
        result=subprocess.run(['git','-c','credential.helper=','-c','credential.helper='+credentials.git_credential_helper(),'credential','fill'],input='protocol=https\nhost=github.com\n\n',timeout=15,capture_output=True,text=True,env=env,cwd=self.root)
        self.assertNotEqual(result.returncode,0)
        self.assertFalse((self.root/'gh-called').exists())
        self.assertNotIn('password=',result.stdout)
        self.assertFalse((self.root/'askpass-called').exists())


if __name__=='__main__':unittest.main()
