"""Read-only local drift observations shared by autosync and its watchdog."""
from __future__ import annotations

import os
from pathlib import Path
import subprocess
from typing import Any

from repository_policy import normalize_remote

MODE_ENV = "GITHUB_AUTOSYNC_MODE"


def audit_requested(explicit: bool = False) -> bool:
    mode = os.environ.get(MODE_ENV, "")
    if mode not in {"", "audit"}:
        raise ValueError(f"{MODE_ENV} accepts only 'audit' or unset")
    return explicit or mode == "audit"


def _git(worktree: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["/usr/bin/git", "--no-optional-locks", "-c", "core.fsmonitor=false",
         "-c", "core.untrackedCache=false", *args],
        cwd=worktree, capture_output=True, text=True, check=False, timeout=30,
        env={
            "PATH": "/usr/bin:/bin", "LC_ALL": "C", "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_NO_LAZY_FETCH": "1",
            "GIT_OPTIONAL_LOCKS": "0", "GIT_TERMINAL_PROMPT": "0",
            "GIT_ALLOW_PROTOCOL": "",
        },
    )


def inspect_checkout(worktree: Path, remote: str, branch: str = "") -> dict[str, Any]:
    """Report against cached tracking refs, without repairing missing upstreams."""
    if not worktree.is_dir() or not (worktree / ".git").exists():
        return {"status": "unknown", "reason": "missing-worktree"}
    try:
        origin = _git(worktree, "config", "--local", "--get", "remote.origin.url")
        if origin.returncode or normalize_remote(origin.stdout) != normalize_remote(remote):
            return {"status": "unknown", "reason": "origin-mismatch"}
        current = _git(worktree, "branch", "--show-current")
        actual = current.stdout.strip()
        if current.returncode or not actual:
            return {"status": "unknown", "reason": "detached-or-unknown-branch"}
        if branch and branch != "UNKNOWN" and actual != branch:
            return {"status": "drift", "reason": "wrong-branch"}
        # A local clean/process filter may run an external program during status.
        # Fail closed without reading or emitting the command or its output.
        filters = _git(worktree, "config", "--name-only", "--get-regexp", r"^filter\..*\.(clean|process)$")
        if filters.returncode == 0:
            return {"status": "unknown", "reason": "external-filter-configured"}
        if filters.returncode != 1:
            return {"status": "unknown", "reason": "filter-probe-failed"}
        status = _git(worktree, "status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=dirty")
        if status.returncode:
            return {"status": "unknown", "reason": "status-failed"}
        dirty = bool(status.stdout.strip())
        tracking = _git(worktree, "rev-parse", "--symbolic-full-name", "@{u}")
        upstream = tracking.stdout.strip()
        if tracking.returncode or not upstream.startswith("refs/remotes/origin/"):
            return {"status": "unknown", "reason": "cached-origin-upstream-unavailable", "dirty": dirty}
        distance = _git(worktree, "rev-list", "--left-right", "--count", f"HEAD...{upstream}")
        if distance.returncode:
            return {"status": "unknown", "reason": "relation-unavailable", "dirty": dirty}
        ahead, behind = map(int, distance.stdout.split())
        return {"status": "drift" if dirty or ahead or behind else "current",
                "dirty": dirty, "ahead": ahead, "behind": behind}
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return {"status": "unknown", "reason": "local-probe-failed"}
