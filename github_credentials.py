"""Scoped 1Password boundary for GitHub CLI and HTTPS credential requests."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import shlex
from urllib.parse import urlsplit

REFERENCE = 'FEDORA_GITHUB_ENV'
REFERENCE_ENV = 'OP_GITHUB_REFERENCE'
GH_PROGRAM = '/usr/bin/gh'
# Scrub inherited authentication and diagnostics even on a host mid-migration.
_STRIP = ('GH_TOKEN', 'GITHUB_TOKEN', 'GH_ENTERPRISE_TOKEN', 'GITHUB_ENTERPRISE_TOKEN',
          'BWS_ACCESS_TOKEN', 'GH_DEBUG', 'OP_SERVICE_ACCOUNT_TOKEN', 'OP_CONNECT_TOKEN',
          'OP_CONNECT_HOST', 'GH_REPO')
_NO_TRACE = ('GIT_CONFIG_PARAMETERS', 'GIT_TRACE', 'GIT_TRACE_CURL', 'GIT_CURL_VERBOSE',
             'GIT_TRACE_PACKET', 'GIT_TRACE2', 'GIT_TRACE2_EVENT', 'GIT_TRACE2_PERF')


def runtime_command(reference: str = REFERENCE) -> list[str]:
    if not re.fullmatch(r'[A-Z][A-Z0-9_]{0,95}', reference):
        raise ValueError('invalid GitHub reference')
    return [str(Path.home() / '.local/bin/op-credential'), '--ref', reference,
            '--var', 'GH_TOKEN=GITHUB_TOKEN', '--']


def _check_destination(args: list[str]) -> None:
    for i, arg in enumerate(args):
        following = args[i + 1] if i + 1 < len(args) else ''
        if arg == '--hostname' or arg.startswith('--hostname='):
            host = following if arg == '--hostname' else arg.split('=', 1)[1]
            if host != 'github.com':
                raise ValueError('unsupported GitHub host')
        if arg.startswith('//') or re.match(r'^[A-Za-z][A-Za-z0-9+.-]*://', arg):
            url = urlsplit(arg)
            if url.scheme != 'https' or url.netloc not in ('github.com', 'api.github.com'):
                raise ValueError('unsupported GitHub endpoint')
        target = None
        if arg in ('--repo', '-R'):
            target = following
        elif arg.startswith(('--repo=', '-R')):
            target = arg.removeprefix('--repo=').removeprefix('-R').removeprefix('=')
        elif i == 2 and args[:2] == ['repo', 'view'] and not arg.startswith('-'):
            target = arg
        if target is not None:
            if not re.fullmatch(r'(?:(?:https://)?github\.com/)?[\w.-]+(?:/[\w.-]+)?', target):
                raise ValueError('unsupported GitHub repository host')


def prepare_process(cmd: list[str], env: dict[str, str] | None = None
                    ) -> tuple[list[str], dict[str, str] | None]:
    if not cmd or Path(cmd[0]).name != 'gh':
        return cmd, env
    _check_destination(cmd[1:])
    clean = {k: v for k, v in (os.environ if env is None else env).items()
             if k not in _STRIP + _NO_TRACE and not k.startswith('OP_SESSION_')}
    reference = clean.pop(REFERENCE_ENV, REFERENCE)
    clean['GH_HOST'] = 'github.com'
    clean['GH_PROMPT_DISABLED'] = '1'
    return [*runtime_command(reference), GH_PROGRAM, *cmd[1:]], clean


def git_credential_helper(reference: str | None = None) -> str:
    """A stateless Git helper. Only GitHub HTTPS get may request a token."""
    if reference is None:
        reference = os.environ.get(REFERENCE_ENV, REFERENCE)
    command = shlex.join([*runtime_command(reference), GH_PROGRAM, 'auth', 'git-credential', 'get'])
    # Private bootstrap can supply the helper without a URL-specific config.
    # Parse the destination before invoking the provider. Do not copy user
    # input, bootstrap variables, other tokens or Git traces to the child.
    return (
        '!f() { case "$1" in get) ;; store|erase) /usr/bin/cat >/dev/null; return 0 ;; '
        '*) return 1 ;; esac; p= h=; '
        'while IFS= read -r line && [ -n "$line" ]; do case "$line" in '
        'protocol=https) p=y ;; host=github.com) h=y ;; protocol=*|host=*|url=*) '
        'printf "quit=true\\n\\n"; return 1 ;; esac; done; '
        'if [ "$p$h" = yy ]; then printf "protocol=https\\nhost=github.com\\n\\n" | '
        '/usr/bin/env -i PATH=/usr/bin:/bin HOME="$HOME" USER="$USER" '
        'XDG_RUNTIME_DIR="$XDG_RUNTIME_DIR" DBUS_SESSION_BUS_ADDRESS="$DBUS_SESSION_BUS_ADDRESS" '
        'GH_HOST=github.com GH_PROMPT_DISABLED=1 ' + command + ' && return 0; fi; '
        'printf "quit=true\\n\\n"; return 1; }; f'
    )


def service_git_dropin(reference: str = REFERENCE) -> str:
    """Render a unit-local drop-in without reading credentials or changing Git."""
    settings = {REFERENCE_ENV: reference, 'GIT_CONFIG_COUNT': '2', 'GIT_CONFIG_KEY_0': 'credential.helper',
                'GIT_CONFIG_VALUE_0': '', 'GIT_CONFIG_KEY_1': 'credential.https://github.com.helper',
                'GIT_CONFIG_VALUE_1': git_credential_helper(reference),
                'GIT_TERMINAL_PROMPT': '0', 'GIT_ASKPASS': '/usr/bin/false'}
    lines = ['[Service]', 'UnsetEnvironment=' + ' '.join(_STRIP + _NO_TRACE)]
    for key, value in settings.items():
        lines.append('Environment=' + json.dumps(key + '=' + value.replace('%', '%%'), ensure_ascii=False))
    return '\n'.join(lines) + '\n'
