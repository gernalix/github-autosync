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
        self.wrapper=self.root/'op-credential'
        self.wrapper.write_text('''#!/usr/bin/env python3
import os,pathlib,sys
assert not any(k in os.environ for k in ['GH_TOKEN','GITHUB_TOKEN','BWS_ACCESS_TOKEN','GH_DEBUG','OP_SERVICE_ACCOUNT_TOKEN','OP_CONNECT_TOKEN','OP_SESSION_example','GH_ENTERPRISE_TOKEN'])
args=sys.argv[1:]
ref_file=pathlib.Path(__file__).with_name('expected-ref')
assert args[:5]==['--ref',ref_file.read_text() if ref_file.is_file() else 'FEDORA_GITHUB_ENV','--var','GH_TOKEN=GITHUB_TOKEN','--']
p=pathlib.Path(__file__).with_name('count');n=int(p.read_text())+1 if p.exists() else 1;p.write_text(str(n))
cmd=args[5:]
os.execvpe(cmd[0],cmd,dict(os.environ,GH_TOKEN='inert-'+str(n)))
''');self.wrapper.chmod(0o755)
        self.gh=self.root/'gh'
        self.gh.write_text('''#!/usr/bin/env python3
import os,pathlib,sys
p=pathlib.Path(__file__).with_name('count');n=int(p.read_text())
assert os.getenv('GH_HOST') == 'github.com'
assert os.environ.get('GH_TOKEN')=='inert-'+str(n)
assert not any(k in os.environ for k in ['GITHUB_TOKEN','BWS_ACCESS_TOKEN','GH_DEBUG','OP_SERVICE_ACCOUNT_TOKEN','OP_CONNECT_TOKEN','OP_SESSION_example','GH_ENTERPRISE_TOKEN'])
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
            return [str(self.wrapper), '--ref', reference, '--var', 'GH_TOKEN=GITHUB_TOKEN', '--']

        p=patch.object(credentials,'runtime_command',side_effect=runtime);p.start();self.addCleanup(p.stop)
        p=patch.object(credentials,'GH_PROGRAM', str(self.gh),create=True);p.start();self.addCleanup(p.stop)
        askpass=self.root/'askpass'
        askpass.write_text('#!/bin/sh\nprintf called > "'+str(self.root/'askpass-called')+'"\nexit 1\n');askpass.chmod(0o755)
        p=patch.dict(os.environ,{'PATH':str(self.root)+':'+os.environ['PATH'],'GH_TOKEN':'inert-old','GITHUB_TOKEN':'inert-old','BWS_ACCESS_TOKEN':'inert-bootstrap','GH_DEBUG':'api',
            'OP_SERVICE_ACCOUNT_TOKEN':'inert','OP_CONNECT_TOKEN':'inert','OP_SESSION_example':'inert',
            'GH_ENTERPRISE_TOKEN':'inert','GH_HOST':'other.invalid','GIT_ASKPASS':str(askpass)});p.start();self.addCleanup(p.stop)

    def test_both_clients_fetch_fresh_values_without_parent_or_debug_leak(self):
        for i,run in enumerate([autosync_core.run,repo_single_writer.run],1):
            result=run(['gh','api','repos/fixture'])
            self.assertEqual(result.returncode,0,result.stderr)
            self.assertEqual(result.stdout.strip(),'accepted-'+str(i))
        self.assertEqual(os.environ['GH_TOKEN'],'inert-old')
        self.assertNotIn('inert-',result.stdout+result.stderr)

    def test_vault_failure_does_not_execute_native_gh(self):
        self.wrapper.write_text('#!/bin/sh\nexit 37\n')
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
        (self.root / 'expected-ref').write_text(reference)
        with patch.dict(os.environ, {credentials.REFERENCE_ENV: reference}):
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
        self.wrapper.write_text('#!/bin/sh\nexit 37\n')
        env=dict(os.environ,GIT_CONFIG_GLOBAL=os.devnull,GIT_CONFIG_SYSTEM=os.devnull,GIT_TERMINAL_PROMPT='0')
        result=subprocess.run(['git','-c','credential.helper=','-c','credential.helper='+credentials.git_credential_helper(),'credential','fill'],input='protocol=https\nhost=github.com\n\n',timeout=15,capture_output=True,text=True,env=env,cwd=self.root)
        self.assertNotEqual(result.returncode,0)
        self.assertFalse((self.root/'gh-called').exists())
        self.assertNotIn('password=',result.stdout)
        self.assertFalse((self.root/'askpass-called').exists())



    def test_helper_rejects_another_host_before_reading_any_field(self):
        env = dict(os.environ, GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_SYSTEM=os.devnull,
                   GIT_TERMINAL_PROMPT="0")
        for protocol, host in (("http", "github.com"), ("https", "github.com.other.invalid"),
                               ("https", "other.invalid"), ("https", "github.com:1234")):
            result = subprocess.run(
                ["git", "-c", "credential.helper=", "-c", "credential.helper=" +
                 credentials.git_credential_helper(), "credential", "fill"],
                input=f"protocol={protocol}\nhost={host}\n\n",
                env=env, capture_output=True, text=True, timeout=10, cwd=self.root)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("password=", result.stdout)
            self.assertFalse((self.root / "count").exists())
            self.assertFalse((self.root / "askpass-called").exists())

    def test_unknown_operation_rejects_without_provider(self):
        command = credentials.git_credential_helper()[1:]
        result = subprocess.run(["/bin/sh", "-c", command + " other"], input="", text=True,
                                capture_output=True, cwd=self.root, timeout=10)
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse((self.root / "count").exists())

    def test_nonstandard_gh_endpoint_rejected_before_provider(self):
        for command in (["gh", "api", "--hostname", "other.invalid", "user"],
                        ["gh", "api", "https://other.invalid/repos"],
                        ["gh", "api", "HTTPS://other.invalid/repos"],
                        ["gh", "api", "//other.invalid/repos"],
                        ["gh", "repo", "view", "other.invalid/owner/repo"],
                        ["gh", "pr", "view", "1", "-Rother.invalid/owner/repo"],
                        ["gh", "repo", "view", "--repo=other.invalid/owner/repo"]):
            with self.assertRaises(ValueError):
                credentials.prepare_process(command)
        self.assertFalse((self.root / "count").exists())


class InstalledContractTests(unittest.TestCase):
    def test_op_wrapper_and_explicit_alias(self):
        self.assertEqual(credentials.runtime_command(), [
            str(Path.home() / ".local/bin/op-credential"), "--ref", "FEDORA_GITHUB_ENV",
            "--var", "GH_TOKEN=GITHUB_TOKEN", "--"])
        self.assertEqual(credentials.REFERENCE_ENV, "OP_GITHUB_REFERENCE")
        command, env = credentials.prepare_process(["gh", "api", "repos/example"])
        self.assertEqual(command[-3:], ["/usr/bin/gh", "api", "repos/example"])
        self.assertEqual(env["GH_HOST"], "github.com")
        self.assertIn("/usr/bin/gh auth git-credential get", credentials.git_credential_helper())

    def test_scoped_service_uses_one_reference_for_cli_and_https(self):
        import shlex
        reference = "FEDORA_FIXTURE_GITHUB_ENV"
        lines = credentials.service_git_dropin(reference).splitlines()
        env = dict(shlex.split(line.removeprefix('Environment='))[0].split('=', 1)
                   for line in lines if line.startswith('Environment='))
        self.assertEqual(env[credentials.REFERENCE_ENV], reference)
        self.assertEqual(env['GIT_CONFIG_VALUE_1'], credentials.git_credential_helper(reference))
        cmd, clean = credentials.prepare_process(["gh", "api", "user"],
                                                 {**env, "GIT_TRACE_CURL": "1", "GH_DEBUG": "api"})
        self.assertEqual(cmd[2], reference)
        self.assertNotIn("GIT_TRACE_CURL", clean)
        self.assertNotIn("GH_DEBUG", clean)
        self.assertEqual(clean["GH_PROMPT_DISABLED"], "1")

    def test_service_helper_is_scoped_and_has_no_expansion_of_credentials(self):
        import shlex
        lines = credentials.service_git_dropin().splitlines()
        env = dict(shlex.split(line.removeprefix('Environment='))[0].split('=', 1)
                   for line in lines if line.startswith('Environment='))
        self.assertEqual(env['GIT_CONFIG_COUNT'], '2')
        self.assertEqual(env['GIT_CONFIG_KEY_0'], 'credential.helper')
        self.assertEqual(env['GIT_CONFIG_VALUE_0'], '')
        self.assertEqual(env['GIT_CONFIG_KEY_1'], 'credential.https://github.com.helper')
        self.assertEqual(env['GIT_CONFIG_VALUE_1'], credentials.git_credential_helper())
        self.assertEqual(env['GIT_TERMINAL_PROMPT'], '0')
        self.assertIn("OP_SERVICE_ACCOUNT_TOKEN", next(x for x in lines if x.startswith("UnsetEnvironment=")))
        self.assertNotIn("bws-credential", env['GIT_CONFIG_VALUE_1'])

    def test_rejects_ambiguous_or_malformed_reference(self):
        for name in ("", "TWO NAMES", "A\nB", "X%H", "A;OTHER", "V$X"):
            with self.assertRaises(ValueError):
                credentials.git_credential_helper(name)


if __name__=='__main__':unittest.main()
