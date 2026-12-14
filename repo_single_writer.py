#!/usr/bin/env python3
"""Isolated task branches with a single local writer and local verification.

Task integration is performed directly on Fedora, without pull requests or
GitHub Actions. Historical PR helpers remain for read-only recovery only.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import fcntl
import hashlib
import json
import os
from pathlib import Path
from contextlib import closing
import re
import sqlite3
import subprocess
import tempfile
from github_credentials import prepare_process
import sys
from typing import Any
from urllib.parse import quote

import command_catalog_bridge
import private_bootstrap

TASK_PREFIX = "task/"
PR_PREFIX = "[single-writer]"
STATE_ROOT = Path.home() / ".local/state/codex-github-autosync/single-writer"
WORKTREE_ROOT = Path.home() / ".local/share/codex-github-autosync/worktrees"
ROADMAP_REPOSITORY = "gernalix/codex-roadmap"
# These canonical branches are advanced by dedicated local writers. The
# generic repository hook must not intercept their Git ref transactions.
INDEPENDENT_CANONICAL_WRITER_REPOSITORIES = frozenset(
    {
        "gernalix/activity-watch-data",
        "gernalix/codex-usage",
    }
)
HOOK_MARKER = "github-autosync-single-writer-v1"


def run(cmd: list[str], cwd: Path | None = None, timeout: int = 300) -> subprocess.CompletedProcess[str]:
    cmd, env = prepare_process(cmd)
    return subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        timeout=timeout,
    )


def _git(repo: Path, *args: str, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return run(["git", *args], repo, timeout)


def _ok(repo: Path, *args: str, timeout: int = 120) -> str:
    proc = _git(repo, *args, timeout=timeout)
    if proc.returncode:
        detail = proc.stderr.strip() or proc.stdout.strip() or f"exit={proc.returncode}"
        raise RuntimeError(f"git {' '.join(args)} failed: {detail}")
    return proc.stdout.strip()


def _safe_task_id(value: str) -> str:
    text = re.sub(r"[^A-Za-z0-9._-]+", "-", value.strip()).strip("-")
    if not text:
        raise ValueError("task_id is empty")
    return text[:80]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso_now() -> str:
    return _utc_now().isoformat(timespec="seconds")


def _remote_url(repo: Path) -> str:
    return _ok(repo, "remote", "get-url", "origin")


def _normalize_repo_url(value: str) -> str:
    text = value.strip().removesuffix(".git").rstrip("/")
    if text.startswith("git@github.com:"):
        text = "https://github.com/" + text.removeprefix("git@github.com:")
    return text.lower()


def resolve_repo_path(
    repo_slug: str,
    project_id: str | int | None = None,
    *,
    megavault: Path | None = None,
) -> Path | None:
    repo_slug = repo_slug.strip()
    if not repo_slug:
        return None
    target_url = _normalize_repo_url("https://github.com/" + repo_slug)
    mv = (megavault or (Path.home() / "MegaVault")).expanduser()
    db = mv / "megavault.sqlite"
    if db.is_file():
        try:
            conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
            conn.row_factory = sqlite3.Row
            if project_id is not None and str(project_id).strip():
                rows = conn.execute(
                    """SELECT worktree_path,remote_url,canonical,repository_kind
                       FROM repositories
                       WHERE project_id=? AND worktree_path IS NOT NULL AND remote_url IS NOT NULL
                       ORDER BY coalesce(canonical,0) DESC, repository_id""",
                    (int(project_id),),
                ).fetchall()
            else:
                rows = conn.execute(
                    """SELECT worktree_path,remote_url,canonical,repository_kind
                       FROM repositories
                       WHERE worktree_path IS NOT NULL AND remote_url IS NOT NULL
                       ORDER BY coalesce(canonical,0) DESC, repository_id"""
                ).fetchall()
            conn.close()
            for row in rows:
                if _normalize_repo_url(str(row["remote_url"])) != target_url:
                    continue
                path = Path(str(row["worktree_path"])).expanduser()
                if path.exists():
                    return path.resolve()
        except (sqlite3.Error, OSError, ValueError):
            pass
    name = repo_slug.rsplit("/", 1)[-1]
    fallbacks = [Path.home() / "projects" / name]
    if name.lower() == "megavault":
        fallbacks.insert(0, Path.home() / "MegaVault")
    for path in fallbacks:
        if path.exists():
            return path.resolve()
    return None


def _repo_slug(repo: Path) -> str:
    url = _remote_url(repo).removesuffix(".git").rstrip("/")
    if url.startswith("git@github.com:"):
        url = "https://github.com/" + url.removeprefix("git@github.com:")
    if "github.com/" in url:
        return url.split("github.com/", 1)[1]
    return repo.name


def _canonical_branch(repo: Path) -> str:
    symbolic = _git(repo, "symbolic-ref", "--quiet", "--short", "refs/remotes/origin/HEAD")
    if symbolic.returncode == 0 and "/" in symbolic.stdout.strip():
        return symbolic.stdout.strip().split("/", 1)[1]
    current = _ok(repo, "branch", "--show-current")
    if not current:
        raise RuntimeError("canonical branch is unknown")
    return current


def _git_common_dir(repo: Path) -> Path:
    raw = _ok(repo, "rev-parse", "--git-common-dir")
    path = Path(raw)
    return path.resolve() if path.is_absolute() else (repo / path).resolve()


def _effective_hooks_dir(repo: Path) -> Path:
    configured = _git(repo, "config", "--get", "core.hooksPath")
    if configured.returncode == 0 and configured.stdout.strip():
        path = Path(configured.stdout.strip())
        return path.resolve() if path.is_absolute() else (repo / path).resolve()
    return _git_common_dir(repo) / "hooks"


def _auth_path(repo: Path) -> Path:
    return _git_common_dir(repo) / "github-autosync-writer-auth.json"


def _writer_hook(canonical_ref: str, auth_path: Path, prior: Path | None) -> str:
    prior_literal = repr(str(prior) if prior else "")
    return f'''#!/usr/bin/env python3
# {HOOK_MARKER}
import json
import os
import subprocess
import sys

CANONICAL_REF = {canonical_ref!r}
AUTH_PATH = {str(auth_path)!r}
PRIOR = {prior_literal}

phase = sys.argv[1] if len(sys.argv) > 1 else ""
payload = sys.stdin.read()

if PRIOR and os.path.isfile(PRIOR) and os.access(PRIOR, os.X_OK):
    prior = subprocess.run([PRIOR, *sys.argv[1:]], input=payload, text=True)
    if prior.returncode:
        raise SystemExit(prior.returncode)

if phase != "prepared":
    raise SystemExit(0)

updates = []
for line in payload.splitlines():
    parts = line.split()
    if len(parts) == 3 and parts[2] == CANONICAL_REF:
        updates.append(tuple(parts))

if not updates:
    raise SystemExit(0)

# A local fast-forward to the exact fetched canonical remote tip is a read-side
# synchronization, not a new canonical write. Allow it without writer auth.
remote_ref = "refs/remotes/origin/" + CANONICAL_REF.rsplit("/", 1)[-1]
remote_tip = subprocess.run(
    ["git", "rev-parse", "--verify", remote_ref],
    text=True,
    stdout=subprocess.PIPE,
    stderr=subprocess.DEVNULL,
    check=False,
).stdout.strip()
if remote_tip and all(update[1] == remote_tip for update in updates):
    raise SystemExit(0)

try:
    with open(AUTH_PATH, "r", encoding="utf-8") as handle:
        auth = json.load(handle)
except Exception:
    print(f"BLOCKED: {{CANONICAL_REF}} is single-writer protected.", file=sys.stderr)
    print("Use repo-task finish with locally verified tests.", file=sys.stderr)
    raise SystemExit(1)

allowed = (str(auth.get("old")), str(auth.get("new")), str(auth.get("ref")))
for update in updates:
    if update != allowed:
        print(f"BLOCKED: unauthorized update of {{CANONICAL_REF}}.", file=sys.stderr)
        raise SystemExit(1)
raise SystemExit(0)
'''


def ensure_guard(repo: Path, canonical_branch: str | None = None) -> dict[str, Any]:
    repo = repo.expanduser().resolve()
    slug = _repo_slug(repo)
    if slug.lower() in INDEPENDENT_CANONICAL_WRITER_REPOSITORIES:
        return {"repo": slug, "status": "delegated-independent-writer"}
    branch = canonical_branch or _canonical_branch(repo)
    hooks = _effective_hooks_dir(repo)
    hooks.mkdir(parents=True, exist_ok=True)
    target = hooks / "reference-transaction"
    prior = hooks / "reference-transaction.pre-single-writer"
    if target.exists():
        current = target.read_text(encoding="utf-8", errors="replace")
        if HOOK_MARKER not in current and not prior.exists():
            target.replace(prior)
    # The retired roadmap-specific hook used a different authorization file.
    # Keep its source as recoverable evidence, not a second active authority.
    legacy_roadmap = (slug.lower() == ROADMAP_REPOSITORY.lower() and prior.exists()
                      and 'roadmap-pull-authorization.json' in prior.read_text(encoding="utf-8", errors="replace"))
    script = _writer_hook(f"refs/heads/{branch}", _auth_path(repo),
                         prior if prior.exists() and not legacy_roadmap else None)
    if not target.exists() or target.read_text(encoding="utf-8", errors="replace") != script:
        tmp = target.with_suffix(".tmp")
        tmp.write_text(script, encoding="utf-8")
        os.chmod(tmp, 0o755)
        tmp.replace(target)
    return {"repo": slug, "status": "installed", "branch": branch}


def remove_guard(repo: Path) -> dict[str, Any]:
    """Remove only this tool's canonical-branch guard, restoring a prior hook."""
    repo = repo.expanduser().resolve()
    slug = _repo_slug(repo)
    hooks = _effective_hooks_dir(repo)
    target = hooks / "reference-transaction"
    prior = hooks / "reference-transaction.pre-single-writer"
    auth = _auth_path(repo)

    if not target.exists():
        if prior.exists():
            prior.replace(target)
            auth.unlink(missing_ok=True)
            return {"repo": slug, "status": "restored-prior"}
        auth.unlink(missing_ok=True)
        return {"repo": slug, "status": "absent"}

    current = target.read_text(encoding="utf-8", errors="replace")
    if HOOK_MARKER not in current:
        return {"repo": slug, "status": "unmanaged"}

    if prior.exists():
        target.unlink()
        prior.replace(target)
        status = "restored-prior"
    else:
        target.unlink()
        status = "removed"
    auth.unlink(missing_ok=True)
    return {"repo": slug, "status": status}


def authorize_ref_update(repo: Path, old: str, new: str, branch: str) -> Path:
    path = _auth_path(repo)
    payload = {"old": old, "new": new, "ref": f"refs/heads/{branch}"}
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(tmp, 0o600)
    tmp.replace(path)
    return path


def _task_record(repo: Path, task_id: str) -> Path:
    slug = re.sub(r"[^A-Za-z0-9._-]+", "_", _repo_slug(repo))
    return STATE_ROOT / slug / "tasks" / f"{_safe_task_id(task_id)}.json"


def _atomic_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def start_task(repo: Path, task_id: str, actor: str = "agent", *, scope_guard=None) -> dict[str, Any]:
    with RepoLock(_repo_slug(repo.expanduser().resolve())):
        if scope_guard is not None: scope_guard(repo, _repo_slug(repo))
        return _start_task_unlocked(repo, task_id, actor, scope_guard=scope_guard)


def _start_task_unlocked(repo: Path, task_id: str, actor: str = "agent", *, scope_guard=None) -> dict[str, Any]:
    repo = repo.expanduser().resolve()
    task_id = _safe_task_id(task_id)
    if not (repo / ".git").exists() and _git(repo, "rev-parse", "--is-inside-work-tree").returncode != 0:
        raise RuntimeError(f"not a git repository: {repo}")
    slug = _repo_slug(repo)
    canonical = _canonical_branch(repo)
    if scope_guard is not None: scope_guard(repo, slug)
    ensure_guard(repo, canonical)
    # Worker isolation must not depend on the state of the canonical checkout.
    # The task worktree starts from the freshly fetched remote canonical tip.
    record_path = _task_record(repo, task_id)
    if record_path.exists():
        existing = json.loads(record_path.read_text(encoding="utf-8"))
        if existing.get("status") == "superseded":
            raise RuntimeError(f"task was retired as superseded: {task_id}")
        if existing.get("status") in {"active", "blocked", "queued", "ready"} and Path(existing["worktree"]).exists():
            if existing.get("status") == "active":
                existing["heartbeat_at"] = _iso_now()
                existing["lease_expires_at"] = None
                if scope_guard is not None: scope_guard(repo, slug)
                _atomic_json(record_path, existing)
            return existing

    if scope_guard is not None: scope_guard(repo, slug)
    fetched = _git(repo, "fetch", "--no-tags", "origin",
                   f"refs/heads/{canonical}:refs/remotes/origin/{canonical}", timeout=180)
    if fetched.returncode:
        raise RuntimeError(fetched.stderr.strip() or "canonical fetch failed")
    branch = TASK_PREFIX + task_id
    safe_slug = re.sub(r"[^A-Za-z0-9._-]+", "_", slug)
    worktree = WORKTREE_ROOT / safe_slug / task_id
    if scope_guard is not None: scope_guard(repo, slug)
    worktree.parent.mkdir(parents=True, exist_ok=True)
    if worktree.exists():
        raise RuntimeError(f"task worktree already exists: {worktree}")
    remote_base = f"origin/{canonical}"
    base = remote_base if _git(repo, "show-ref", "--verify", "--quiet", f"refs/remotes/{remote_base}").returncode == 0 else canonical
    if _git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}").returncode == 0:
        if scope_guard is not None: scope_guard(repo, slug)
        add = _git(repo, "worktree", "add", str(worktree), branch, timeout=180)
    else:
        if scope_guard is not None: scope_guard(repo, slug)
        add = _git(repo, "worktree", "add", "-b", branch, str(worktree), base, timeout=180)
    if add.returncode:
        raise RuntimeError(add.stderr.strip() or add.stdout.strip() or "worktree creation failed")
    payload = {
        "schema_version": 1,
        "task_id": task_id,
        "actor": actor,
        "repo": slug,
        "repo_path": str(repo),
        "canonical_branch": canonical,
        "branch": branch,
        "worktree": str(worktree),
        "status": "active",
        "coordination": "isolated-branch",
        "created_at": _iso_now(),
        "heartbeat_at": _iso_now(),
        "lease_expires_at": None,
    }
    if scope_guard is not None: scope_guard(repo, slug)
    _atomic_json(record_path, payload)
    return payload


def heartbeat_task(repo: Path, task_id: str) -> dict[str, Any]:
    repo = repo.expanduser().resolve()
    task_id = _safe_task_id(task_id)
    record_path = _task_record(repo, task_id)
    if not record_path.exists():
        raise RuntimeError(f"unknown task: {task_id}")
    payload = json.loads(record_path.read_text(encoding="utf-8"))
    if payload.get("status") != "active":
        raise RuntimeError(f"task is not active: {payload.get('status')}")
    worktree = Path(str(payload.get("worktree") or ""))
    if not worktree.exists():
        payload["status"] = "orphaned"
        payload["orphaned_at"] = _iso_now()
        _atomic_json(record_path, payload)
        raise RuntimeError("task worktree is missing")
    payload["heartbeat_at"] = _iso_now()
    payload["lease_expires_at"] = None
    _atomic_json(record_path, payload)
    return payload


def retire_superseded_task(repo: Path, task_id: str, terminal_evidence: str) -> dict[str, Any]:
    """Retire an obsolete task record without publishing or deleting its branch."""
    if not terminal_evidence.strip():
        raise RuntimeError("canonical terminal evidence required")
    repo = repo.expanduser().resolve()
    record_path = _task_record(repo, task_id)
    if not record_path.is_file():
        raise RuntimeError(f"unknown task: {task_id}")
    payload = json.loads(record_path.read_text(encoding="utf-8"))
    if payload.get("status") == "superseded":
        return payload
    if payload.get("status") not in {"active", "blocked"} or payload.get("pr_number"):
        raise RuntimeError("task has integration state; cannot retire without review")
    if payload.get("repo") != _repo_slug(repo):
        raise RuntimeError("task repository identity mismatch")
    worktree = Path(str(payload.get("worktree") or ""))
    if not worktree.is_dir() or _ok(worktree, "branch", "--show-current") != payload.get("branch"):
        raise RuntimeError("task worktree or branch mismatch")
    if _ok(worktree, "status", "--porcelain"):
        raise RuntimeError("task worktree is dirty")
    canonical = str(payload["canonical_branch"])
    fetched = _git(worktree, "fetch", "--no-tags", "origin",
                   f"+refs/heads/{canonical}:refs/remotes/origin/{canonical}", timeout=180)
    if fetched.returncode:
        raise RuntimeError(fetched.stderr.strip() or "canonical fetch failed")
    if _ok(worktree, "rev-list", "--count", f"origin/{canonical}..HEAD") != "0":
        raise RuntimeError("task branch has unintegrated commits")
    prs = run(["gh", "pr", "list", "--repo", payload["repo"], "--head",
               str(payload["branch"]), "--state", "all", "--json", "number"], timeout=120)
    if prs.returncode:
        raise RuntimeError(prs.stderr.strip() or "task PR lookup failed")
    if json.loads(prs.stdout):
        raise RuntimeError("task branch has a PR; review integration state")
    payload.update({"status": "superseded", "retired_at": _iso_now(),
                    "terminal_evidence": terminal_evidence.strip(), "lease_expires_at": None})
    _atomic_json(record_path, payload)
    return payload


def _task_dir_for_slug(slug: str) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", slug)
    return STATE_ROOT / safe / "tasks"


def _find_task_record_any(task_id: str, repo: str | None = None) -> tuple[Path, dict[str, Any]] | None:
    safe_id = _safe_task_id(task_id)
    if not STATE_ROOT.is_dir():
        return None
    matches = sorted(STATE_ROOT.glob(f"*/tasks/{safe_id}.json"))
    valid = []
    for path in matches:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if str(payload.get("task_id") or "") != safe_id:
            continue
        if repo is not None and str(payload.get("repo") or "").lower() != repo.lower():
            continue
        valid.append((path, payload))
    if len(valid) > 1:
        raise RuntimeError(f"ambiguous task id: {safe_id}; specify repository")
    return valid[0] if valid else None


def _task_by_branch(repo_slug: str, branch: str) -> tuple[Path, dict[str, Any]] | None:
    root = _task_dir_for_slug(repo_slug)
    if not root.is_dir():
        return None
    candidates = []
    for path in sorted(root.glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if (str(payload.get("branch") or "") == branch
                and str(payload.get("repo") or "").lower() == repo_slug.lower()):
            candidates.append((path, payload))
    current = [item for item in candidates if item[1].get("status") not in {"merged", "superseded"}]
    selected = current or candidates
    if len(selected) > 1:
        raise RuntimeError("ambiguous repository branch task identity")
    return selected[0] if selected else None



def _observe_task(
    repo_slug: str,
    branch: str,
    state: str,
    *,
    reason: str | None = None,
    pr_number: int | None = None,
    pr_url: str | None = None,
    queue_position: int | None = None,
    queue_size: int | None = None,
) -> None:
    # Observation cannot create or replace the PR authority granted by finish.
    found = (_task_by_pr(repo_slug, pr_number) if pr_number is not None
             else _task_by_branch(repo_slug, branch))
    if found is None:
        return
    path, payload = found
    if str(payload.get("branch") or "") != branch:
        return
    payload["integration_state"] = state
    payload["integration_reason"] = reason
    payload["integration_observed_at"] = _iso_now()
    if pr_url is not None:
        payload["pr_url"] = pr_url
    if queue_position is not None:
        payload["queue_position"] = queue_position
    if queue_size is not None:
        payload["queue_size"] = queue_size
    _atomic_json(path, payload)


def _pipeline_state(payload: dict[str, Any]) -> str:
    status = str(payload.get("status") or "")
    integration = str(payload.get("integration_state") or "")
    if status == "merged":
        return "done"
    if status in {"blocked", "orphaned"}:
        return "needs-fix"
    if integration in HARD_RETRY_REASONS or integration in {
        "semantic-conflict",
        "checks-failed",
        "task-worktree-missing",
        "task-worktree-dirty",
        "task-git-operation-in-progress",
        "wrong-base-branch",
        "non-task-branch",
        "merge-race-or-failure",
    }:
        return "needs-fix"
    if status in {"queued", "ready"}:
        return "integration"
    if status == "active":
        return "running"
    return status or "unknown"


def task_status_any(task_id: str, repo: str | None = None) -> dict[str, Any]:
    found = _find_task_record_any(task_id, repo)
    if found is None:
        return {"task_id": _safe_task_id(task_id), "status": "no-task-record", "pipeline_state": "unknown"}
    _, payload = found
    return {
        "task_id": payload.get("task_id"),
        "roadmap_prompt_id": payload.get("roadmap_prompt_id"),
        "repo": payload.get("repo"),
        "branch": payload.get("branch"),
        "status": payload.get("status"),
        "pipeline_state": _pipeline_state(payload),
        "integration_state": payload.get("integration_state"),
        "integration_reason": payload.get("integration_reason"),
        "integration_observed_at": payload.get("integration_observed_at"),
        "pr_number": payload.get("pr_number"),
        "pr_url": payload.get("pr_url"),
        "queue_position": payload.get("queue_position"),
        "queue_size": payload.get("queue_size"),
        "queued_at": payload.get("queued_at"),
        "merged_at": payload.get("merged_at"),
        "merge_sha": payload.get("merge_sha"),
        "roadmap_completion_queued_at": payload.get("roadmap_completion_queued_at"),
        "roadmap_completion_deferred": bool(payload.get("roadmap_completion_deferred", False)),
        "roadmap_completion_defer_reason": payload.get("roadmap_completion_defer_reason"),
    }


def all_task_statuses(*, roadmap_only: bool = False) -> list[dict[str, Any]]:
    if not STATE_ROOT.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for path in sorted(STATE_ROOT.glob("*/tasks/*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        task_id = str(payload.get("task_id") or "")
        if not task_id:
            continue
        if roadmap_only and not (
            str(payload.get("roadmap_prompt_id") or "") == task_id
            or (re.fullmatch(r"\d{6}", task_id) and str(payload.get("actor") or "") == "codex")
        ):
            continue
        items.append(task_status_any(task_id, repo=str(payload.get("repo") or "")))
    return sorted(items, key=lambda item: str(item.get("task_id") or ""))


def _task_by_pr(repo_slug: str, number: int) -> tuple[Path, dict[str, Any]] | None:
    root = _task_dir_for_slug(repo_slug)
    if not root.is_dir():
        return None
    candidates = []
    for path in sorted(root.glob("*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        if payload.get("pr_number") == number and str(payload.get("repo") or "").lower() == repo_slug.lower():
            candidates.append((path, payload))
    # Imported historical records can reuse a provider PR number. An open
    # integration belongs to the unique current task, never the first filename.
    current = [item for item in candidates if item[1].get("status") not in {"merged", "superseded"}]
    selected = current or candidates
    if len(selected) > 1:
        raise RuntimeError("ambiguous repository PR task identity")
    return selected[0] if selected else None


def _operation_in_progress(worktree: Path) -> bool:
    if _git(worktree, "ls-files", "-u").stdout.strip():
        return True
    for marker in ("MERGE_HEAD", "CHERRY_PICK_HEAD", "REVERT_HEAD", "rebase-merge", "rebase-apply", "sequencer"):
        path = _git(worktree, "rev-parse", "--git-path", marker)
        if path.returncode == 0:
            candidate = Path(path.stdout.strip())
            if not candidate.is_absolute():
                candidate = worktree / candidate
            if candidate.exists():
                return True
    return False


def cleanup_task_after_merge(
    repo_slug: str,
    branch: str,
    *,
    expected_head: str | None = None,
    merge_sha: str | None = None,
    scope_guard=None,
) -> dict[str, Any]:
    with RepoLock(repo_slug):
        if scope_guard is not None: scope_guard()
        return _cleanup_task_after_merge_unlocked(repo_slug, branch, expected_head=expected_head,
                                                  merge_sha=merge_sha, scope_guard=scope_guard)


def _cleanup_task_after_merge_unlocked(
    repo_slug: str,
    branch: str,
    *,
    expected_head: str | None = None,
    merge_sha: str | None = None,
    scope_guard=None,
) -> dict[str, Any]:
    found = _task_by_branch(repo_slug, branch)
    if found is None:
        return {"status": "no-task-record"}
    record_path, payload = found
    repo = Path(str(payload["repo_path"])).expanduser().resolve()
    worktree = Path(str(payload["worktree"])).expanduser()
    payload["status"] = "merged"
    payload["merged_at"] = _iso_now()
    payload["merge_sha"] = merge_sha
    payload["lease_expires_at"] = None
    payload["integration_state"] = "merged"
    payload["integration_reason"] = None
    payload["integration_observed_at"] = _iso_now()

    payload["integrated_head"] = expected_head or payload.get("integrated_head")
    if scope_guard is not None: scope_guard(repo, repo_slug)
    _atomic_json(record_path, payload)
    from repo_gc import collect_record
    result = collect_record(payload, scope_guard=scope_guard)
    payload["cleanup"] = sorted(set(payload.get("cleanup", [])) | set(result["removed"]))
    if scope_guard is not None: scope_guard(repo, repo_slug)
    _atomic_json(record_path, payload)
    return {"status": "merged", "cleanup": payload["cleanup"],
            "cleanup_deferred": result.get("reason"), "task_id": payload.get("task_id")}


def recover_merged_task(repo_slug: str, branch: str, *, scope_guard) -> dict[str, Any]:
    """Recover a stale queued owner only from an exact, already merged provider receipt."""
    with RepoLock(repo_slug):
        scope_guard()
        found=_task_by_branch(repo_slug,branch)
        if not found:return {"status":"preserved","reason":"no-task-record"}
        record,payload=found
        if payload.get("status")!="queued" or not isinstance(payload.get("pr_number"),int):
            return {"status":"preserved","reason":"not-a-queued-PR"}
        repo=Path(payload['repo_path']);tree=Path(payload['worktree'])
        response=run(['gh','pr','view',str(payload['pr_number']),'--repo',repo_slug,'--json',
                      'state,headRefName,headRefOid,baseRefName,mergeCommit'],timeout=120)
        try:info=json.loads(response.stdout) if response.returncode==0 else {}
        except ValueError:info={}
        head=info.get('headRefOid');merged=(info.get('mergeCommit') or {}).get('oid')
        canonical=_canonical_branch(repo)
        if (info.get('state')!='MERGED' or info.get('headRefName')!=branch
                or info.get('baseRefName')!=canonical
                or not re.fullmatch(r'[0-9a-f]{40}',str(head))
                or not re.fullmatch(r'[0-9a-f]{40}',str(merged))):
            return {"status":"preserved","reason":"no-matching-merged-receipt"}
        if (not tree.is_dir() or _git_common_dir(tree)!=_git_common_dir(repo)
                or _operation_in_progress(tree) or _git(tree,'status','--porcelain','--untracked-files=all').stdout.strip()
                or _ok(tree,'rev-parse','HEAD')!=head or _ok(tree,'symbolic-ref','--short','HEAD')!=branch):
            return {"status":"preserved","reason":"source-does-not-match-merged-head"}
        scope_guard(repo,repo_slug)
        live=_ok(repo,'ls-remote','origin','refs/heads/'+canonical).split()[0]
        fetched=_git(repo,'fetch','--no-tags','origin','refs/heads/'+canonical+':refs/remotes/origin/'+canonical)
        if (fetched.returncode or _ok(repo,'rev-parse','refs/remotes/origin/'+canonical)!=live
                or _git(repo,'merge-base','--is-ancestor',merged,live).returncode
                or _git(repo,'merge-base','--is-ancestor',head,live).returncode):
            return {"status":"preserved","reason":"merged-receipt-not-in-current-canonical-history"}
        prepared=command_catalog_bridge.prepare(tree,repo_slug,head)
        if prepared.get('status')=='ready':prepared['merge_sha']=merged
        publication=command_catalog_bridge.publish(prepared)
        if publication.get('status') not in {'pass','not-applicable'}:
            return {"status":"preserved","reason":"merged-catalog-not-verified","catalog":publication}
        # No task status is changed until source, canonical history and catalog
        # all prove the existing integration. This never integrates an open PR.
        scope_guard(repo,repo_slug)
        if (_ok(tree,'rev-parse','HEAD')!=head or _git(tree,'status','--porcelain','--untracked-files=all').stdout.strip()
                or _ok(repo,'ls-remote','origin','refs/heads/'+canonical).split()[0]!=live):
            return {"status":"preserved","reason":"source-or-canonical-advanced"}
        cleanup=_cleanup_task_after_merge_unlocked(repo_slug,branch,expected_head=head,merge_sha=merged,scope_guard=scope_guard)
        return {"status":"merged","pr_number":payload['pr_number'],"merge_sha":merged,"catalog":publication,"cleanup":cleanup}


def _exact_patch_equivalence(repo: Path, head: str, canonical: str) -> list[str]:
    """Require equivalent patches AND byte-identical current affected paths."""
    changes = _git(repo, 'cherry', canonical, head)
    lines = changes.stdout.splitlines()
    if changes.returncode or not lines or any(not line.startswith('- ') for line in lines):
        raise ValueError('source patches are not all integrated equivalents')
    base = _ok(repo, 'merge-base', canonical, head)
    listed = _git(repo, 'diff', '--no-renames', '--name-only', '-z', base, head)
    if listed.returncode:
        raise ValueError('source changed paths unavailable')
    paths = listed.stdout.split('\0')
    paths = [path for path in paths if path]
    if not paths or len(paths) > 256 or _git(
            repo, '--literal-pathspecs', 'diff', '--quiet', head, canonical, '--', *paths).returncode:
        raise ValueError('equivalent patches require exact affected-path contents')
    return paths


def retire_integrated_closed_task(repo_slug: str, branch: str, *, expected_head: str,
                                 canonical_sha: str, chat_id: str, reason: str, scope_guard,
                                 allow_patch_equivalent: bool = False) -> dict[str, Any]:
    """Retire an explicitly reviewed CLOSED PR whose source is integrated elsewhere.

    Preserve its true closed outcome and files; this never invents a merged PR.
    Normal terminal GC performs private preservation and ref collection later.
    """
    import uuid
    uuid.UUID(chat_id)
    if not reason.strip() or not branch.startswith('task/'):
        raise ValueError('explicit integrated-source review required')
    with RepoLock(repo_slug):
        scope_guard()
        found=_task_by_branch(repo_slug,branch)
        if not found:raise ValueError('native source owner missing')
        record,payload=found;repo=Path(payload['repo_path']);tree=Path(payload['worktree'])
        if payload.get('status')=='superseded' and payload.get('closed_pr_retirement'):
            return payload['closed_pr_retirement']
        if payload.get('status') not in {'active','ready','queued'} or not isinstance(payload.get('pr_number'),int):
            raise ValueError('source is not a reviewable PR owner')
        if payload.get('roadmap_prompt_id'):raise ValueError('frozen roadmap owner')
        info=run(['gh','pr','view',str(payload['pr_number']),'--repo',repo_slug,'--json',
                  'state,headRefName,headRefOid,baseRefName,mergeCommit'],timeout=120)
        pr=json.loads(info.stdout) if info.returncode==0 else {}
        canonical=payload['canonical_branch'];pr_head=pr.get('headRefOid')
        split_source=(pr_head!=expected_head and pr_head in {payload.get('head_sha'),payload.get('integrated_head')})
        if (pr.get('state')!='CLOSED' or pr.get('mergeCommit') or pr.get('headRefName')!=branch
                or not re.fullmatch(r'[0-9a-f]{40}',str(pr_head))
                or (pr_head!=expected_head and not split_source) or pr.get('baseRefName')!=canonical):
            raise ValueError('exact closed unmerged PR receipt required')
        if (not tree.is_dir() or _git_common_dir(tree)!=_git_common_dir(repo)
                or _operation_in_progress(tree) or _ok(tree,'symbolic-ref','--short','HEAD')!=branch
                or _ok(tree,'rev-parse','HEAD')!=expected_head
                or _git(tree,'status','--porcelain','--untracked-files=all').stdout.strip()):
            raise ValueError('clean unchanged closed source required')
        scope_guard(repo,repo_slug)
        fetched=_git(repo,'fetch','--no-tags','origin','refs/heads/'+canonical+':refs/remotes/origin/'+canonical)
        live=_ok(repo,'ls-remote','origin','refs/heads/'+canonical).split()[0]
        if (fetched.returncode or live!=canonical_sha
                or _ok(repo,'rev-parse','origin/'+canonical)!=live):
            raise ValueError('canonical remote changed since review')
        equivalence = None
        if (_git(repo,'merge-base','--is-ancestor',expected_head,live).returncode
                or _git(repo,'merge-base','--is-ancestor',pr_head,live).returncode):
            if allow_patch_equivalent:
                paths = _exact_patch_equivalence(repo, expected_head, live)
                _exact_patch_equivalence(repo, pr_head, live)
                equivalence = dict(method='patch-and-exact-paths', source_head=expected_head,
                                   canonical_sha=live, paths=paths)
            else:
                raise ValueError('every source commit must be integrated in current canonical history')
        if split_source and _ok(repo,'rev-parse',expected_head+'^{tree}')!=_ok(repo,'rev-parse',pr_head+'^{tree}'):
            raise ValueError('reviewed local source differs from the exact closed PR contents')
        receipt=dict(status='superseded',pr_number=payload['pr_number'],pr_state='CLOSED',
                     source_head=expected_head,closed_pr_head=pr_head,canonical_sha=live,chat_id=chat_id,reason=reason)
        if equivalence:
            receipt['equivalence'] = equivalence
        scope_guard(repo,repo_slug)
        if (_ok(tree,'rev-parse','HEAD')!=expected_head or _operation_in_progress(tree)
                or _git(tree,'status','--porcelain','--untracked-files=all').stdout.strip()):
            raise ValueError('closed source changed before retirement')
        payload.update(status='superseded',retired_at=_iso_now(),terminal_evidence=reason,
                       closed_pr_retirement=receipt)
        _atomic_json(record,payload)
        return receipt


def cleanup_terminal_task(repo_slug: str, branch: str, *, expected_head: str, canonical_sha: str, scope_guard=None, preservation_chat_id=None, preservation_task_id=None) -> dict[str, Any]:
    """Collect only an already terminal record; never manufacture merged status."""
    with RepoLock(repo_slug):
        if scope_guard is not None: scope_guard()
        found=_task_by_branch(repo_slug,branch)
        if found is None:return {"status":"preserved","reason":"no-task-record"}
        record,payload=found;repo=Path(payload['repo_path'])
        if payload.get('status') not in {'merged','superseded'}:
            return {"status":"preserved","reason":"nonterminal"}
        tip=_git(repo,'rev-parse','--verify','refs/heads/'+branch)
        if tip.returncode==0 and tip.stdout.strip()!=expected_head:
            return {"status":"preserved","reason":"changed-tip"}
        live=_ok(repo,'ls-remote','origin','refs/heads/'+payload['canonical_branch']).split()[0]
        if live!=canonical_sha:return {"status":"preserved","reason":"remote-advanced"}
        tracking='refs/remotes/origin/'+payload['canonical_branch']
        if _git(repo,'rev-parse','--verify',tracking).stdout.strip()!=live:
            if scope_guard is not None: scope_guard(repo,repo_slug)
            fetched=_git(repo,'fetch','--no-tags','origin','refs/heads/'+payload['canonical_branch']+':'+tracking)
            if (fetched.returncode or _ok(repo,'rev-parse',tracking)!=live
                    or _ok(repo,'ls-remote','origin','refs/heads/'+payload['canonical_branch']).split()[0]!=live):
                return {"status":"preserved","reason":"canonical-fetch-changed"}
        from repo_gc import collect_record,preserve_integrated_ref,preserved_integrated_history,verify_integrated_web_task
        if preservation_task_id is not None:
            if (preservation_chat_id is not None or scope_guard is None
                    or branch != 'task/'+preservation_task_id):
                raise ValueError('exact scoped Web task cleanup required')
            scope_guard(repo,repo_slug)
            verify_integrated_web_task(repo, repo_slug, preservation_task_id, expected_head, live, worktree=payload['worktree'])
            if Path(payload['worktree']).exists():
                raise ValueError('Web task checkout must be archived before ref cleanup')
            if not preserved_integrated_history(payload,expected_head,tracking):
                if tip.returncode != 0:
                    raise ValueError('missing Web task preservation receipt or local ref')
                preserve_integrated_ref(payload,expected_head,tracking,None,scope_guard=scope_guard,task_id=preservation_task_id)
            if not preserved_integrated_history(payload,expected_head,tracking):
                raise ValueError('Web task preservation readback failed')
        if (preservation_chat_id and tip.returncode==0
                and _git(repo,'merge-base','--is-ancestor',expected_head,'refs/remotes/origin/'+payload['canonical_branch']).returncode==0):
            preserve_integrated_ref(payload,expected_head,'refs/remotes/origin/'+payload['canonical_branch'],
                                    preservation_chat_id,scope_guard=scope_guard)
        if scope_guard is not None: scope_guard(repo, repo_slug)
        # Only a scoped, explicitly reviewed terminal cleanup can collect the
        # refs of a checkout archived outside our own worktree root.
        reviewed_main = None
        if (scope_guard is not None and preservation_chat_id and tip.returncode == 0
                and expected_head == payload.get('integrated_head')):
            reviewed_main = canonical_sha
        result = collect_record(payload, scope_guard=scope_guard, reviewed_main=reviewed_main)
        payload['cleanup']=sorted(set(payload.get('cleanup',[]))|set(result['removed']))
        if scope_guard is not None: scope_guard(repo, repo_slug)
        _atomic_json(record,payload)
        return result


def _checkpoint_task(worktree: Path, task_id: str, *, scope_guard=None) -> None:
    if _operation_in_progress(worktree):
        raise RuntimeError("task has an unfinished Git operation/conflict")
    status = _ok(worktree, "status", "--porcelain")
    if not status:
        return
    if scope_guard is not None: scope_guard()
    add = _git(worktree, "add", "-A", timeout=120)
    if add.returncode:
        raise RuntimeError(add.stderr.strip() or "git add failed")
    staged = _git(worktree, "diff", "--cached", "--quiet")
    if staged.returncode == 1:
        if scope_guard is not None: scope_guard()
        commit = _git(worktree, "commit", "-m", f"task {task_id}: checkpoint completed work", timeout=300)
        if commit.returncode:
            raise RuntimeError(commit.stderr.strip() or "task commit failed")
    elif staged.returncode != 0:
        raise RuntimeError("staged diff check failed")


def finish_task(
    repo: Path, task_id: str, *, test_commands: list[list[str]] | None = None,
    scope_guard=None,
) -> dict[str, Any]:
    with RepoLock(_repo_slug(repo)):
        if scope_guard is not None:
            scope_guard(repo, _repo_slug(repo))
        return _finish_task_unlocked(repo, task_id, test_commands=test_commands, scope_guard=scope_guard)


def _publish_queued_followup(repo, record_path, payload, *, scope_guard=None):
    """Append reviewed commits to the same open PR without rewriting history."""
    worktree = Path(payload["worktree"])
    branch = str(payload["branch"])
    if _ok(worktree, "branch", "--show-current") != branch or _operation_in_progress(worktree):
        raise RuntimeError("queued task worktree or branch mismatch")
    if _ok(worktree, "status", "--porcelain"):
        raise RuntimeError("queued follow-up must be committed and clean")
    head = _ok(worktree, "rev-parse", "HEAD")
    previous = str(payload.get("head_sha") or "")
    if head == previous:
        return payload
    if not re.fullmatch(r"[0-9a-f]{40}", previous) or _git(
            worktree, "merge-base", "--is-ancestor", previous, head).returncode:
        raise RuntimeError("queued follow-up must preserve the published ancestry")
    command = ["gh", "pr", "view", str(payload["pr_number"]), "--repo", payload["repo"],
               "--json", "state,headRefName,headRefOid,baseRefName"]
    def read_open_pr():
        result = run(command, timeout=120)
        if result.returncode:
            raise RuntimeError("queued PR read failed")
        info = json.loads(result.stdout)
        if (info.get("state") != "OPEN" or info.get("headRefName") != branch
                or info.get("baseRefName") != payload["canonical_branch"]
                or info.get("headRefOid") not in {previous, head}):
            raise RuntimeError("queued PR is closed or its ownership changed")
        return info
    read_open_pr()
    if scope_guard is not None:
        scope_guard(repo, str(payload["repo"]))
    pushed = _git(worktree, "push", "origin", f"HEAD:refs/heads/{branch}", timeout=300)
    if pushed.returncode:
        raise RuntimeError(pushed.stderr.strip() or "queued follow-up push failed")
    if read_open_pr().get("headRefOid") != head:
        raise RuntimeError("queued follow-up remote readback mismatch")
    payload.update(head_sha=head, status="queued", integration_state="queued",
                   integration_reason=None, integration_observed_at=_iso_now())
    payload.pop("integration_retry", None)
    if scope_guard is not None:
        scope_guard(repo, str(payload["repo"]))
    _atomic_json(record_path, payload)
    return payload


def _finish_task_unlocked(
    repo: Path, task_id: str, *, test_commands: list[list[str]] | None = None,
    scope_guard=None,
) -> dict[str, Any]:
    """Validate and integrate a task locally under its per-repository writer lock.

    A source-branch push is a durable checkpoint, never evidence of integration.
    The candidate is tested in an isolated worktree *after* rebasing/merging the
    current remote canonical tip. No PR, Actions check, or remote merge API is used.
    """
    repo = repo.expanduser().resolve()
    task_id = _safe_task_id(task_id)
    record_path = _task_record(repo, task_id)
    if not record_path.is_file():
        raise RuntimeError(f"unknown task: {task_id}")
    payload = json.loads(record_path.read_text(encoding="utf-8"))
    if payload.get("status") == "merged":
        return payload
    if payload.get("status") not in {"active", "blocked", "queued", "ready", "catalog-pending"}:
        raise RuntimeError(f"task is not finishable: {payload.get('status')}")
    if Path(str(payload.get("repo_path") or "")).resolve() != repo:
        raise RuntimeError("task repository identity changed")
    slug = _repo_slug(repo)
    if payload.get("repo") != slug:
        raise RuntimeError("task remote identity changed")
    canonical = str(payload["canonical_branch"])
    branch = str(payload["branch"])
    if branch != TASK_PREFIX + task_id or branch == canonical:
        raise RuntimeError("task branch identity changed")
    task = Path(str(payload["worktree"])).resolve()
    if not task.is_dir() or _git_common_dir(task) != _git_common_dir(repo):
        raise RuntimeError("task worktree missing or unrelated")
    if _ok(task, "branch", "--show-current") != branch or _operation_in_progress(task):
        raise RuntimeError("task worktree branch or Git state changed")
    if test_commands is not None and (
        not isinstance(test_commands, list)
        or any(not isinstance(cmd, list) or not cmd or
               any(not isinstance(arg, str) or not arg for arg in cmd)
               for cmd in test_commands)
    ):
        raise ValueError("test commands must be nonempty JSON argv arrays")
    def guard() -> None:
        if scope_guard is not None:
            scope_guard(repo, slug)
    def blocked(reason: str, **extra: Any) -> dict[str, Any]:
        payload.update(status="blocked", integration_state="blocked",
                       integration_reason=reason, integration_observed_at=_iso_now(), **extra)
        guard()
        _atomic_json(record_path, payload)
        return payload

    # A completed Git merge may still have an unconfirmed local command
    # catalog publication. Never report it as already-integrated by mistake.
    if payload.get("catalog_prepared") and payload.get("candidate_sha"):
        if _ok(repo, "branch", "--show-current") != canonical or _operation_in_progress(repo):
            raise RuntimeError("canonical checkout is not on its expected branch")
        if _ok(repo, "status", "--porcelain", "--untracked-files=all"):
            raise RuntimeError("canonical checkout has uncommitted work; preserving it")
        candidate = str(payload["candidate_sha"])
        if (_ok(task, "rev-parse", "HEAD") != payload.get("head_sha") or
            _ok(task, "status", "--porcelain", "--untracked-files=all")):
            return blocked("catalog-source-changed")
        remote = _ok(repo, "ls-remote", "origin", f"refs/heads/{canonical}", timeout=45)
        if not remote:
            return blocked("catalog-remote-unavailable")
        fetched = _git(repo, "fetch", "--no-tags", "origin",
                       f"refs/heads/{canonical}:refs/remotes/origin/{canonical}")
        if fetched.returncode or _git(repo, "merge-base", "--is-ancestor",
                                    candidate, remote.split()[0]).returncode:
            return blocked("catalog-merge-unverified")
        try:
            receipt = command_catalog_bridge.publish(payload["catalog_prepared"])
        except Exception:
            receipt = {"status": "pending", "reason": "catalog-publication-error"}
        payload["catalog"] = receipt
        if receipt.get("status") not in {"pass", "not-applicable"}:
            payload.update(status="catalog-pending", integration_reason="local-catalog-pending")
            guard()
            _atomic_json(record_path, payload)
            return payload
        staging = Path(str(payload["catalog_prepared"].get("worktree") or ""))
        if staging.is_dir() and staging != task and _git_common_dir(staging) == _git_common_dir(repo):
            if not _ok(staging, "status", "--porcelain", "--untracked-files=all"):
                _git(repo, "worktree", "remove", str(staging), timeout=120)
        _cleanup_task_after_merge_unlocked(slug, branch,
                                           expected_head=str(payload["head_sha"]),
                                           merge_sha=candidate, scope_guard=scope_guard)
        record = json.loads(record_path.read_text(encoding="utf-8"))
        record.update(integration=payload.get("integration"),
                      catalog=receipt, local_tests=payload.get("local_tests", []))
        record.pop("catalog_prepared", None)
        guard()
        _atomic_json(record_path, record)
        return record

    guard()
    _checkpoint_task(task, task_id, scope_guard=scope_guard)
    head = _ok(task, "rev-parse", "HEAD")
    if _ok(task, "status", "--porcelain", "--untracked-files=all"):
        return blocked("task-not-clean", head_sha=head)
    # Publish the complete task history before attempting integration.
    guard()
    push = _git(task, "push", "-u", "origin", f"HEAD:refs/heads/{branch}", timeout=180)
    if push.returncode:
        return blocked("task-push-failed", head_sha=head)
    remote_task = _ok(task, "ls-remote", "origin", f"refs/heads/{branch}", timeout=45)
    if not remote_task or remote_task.split()[0] != head:
        return blocked("task-remote-checkpoint-mismatch", head_sha=head)
    # A peer's local work must not prevent a durable checkpoint of this
    # isolated task. Only integration into the canonical checkout is blocked.
    if _ok(repo, "branch", "--show-current") != canonical or _operation_in_progress(repo):
        return blocked("canonical-checkout-unavailable", head_sha=head)
    if _ok(repo, "status", "--porcelain", "--untracked-files=all"):
        return blocked("canonical-checkout-dirty", head_sha=head)
    guard()
    fetch = _git(repo, "fetch", "--no-tags", "origin",
                 f"refs/heads/{canonical}:refs/remotes/origin/{canonical}", timeout=180)
    if fetch.returncode:
        return blocked("canonical-fetch-failed", head_sha=head)
    base = _ok(repo, "rev-parse", f"refs/remotes/origin/{canonical}")
    if _ok(repo, "ls-remote", "origin", f"refs/heads/{canonical}", timeout=45).split()[0] != base:
        return blocked("canonical-remote-advanced", head_sha=head)
    current = _ok(repo, "rev-parse", f"refs/heads/{canonical}")
    if current != base:
        # Never rewrite an independently advanced local canonical checkout.
        if _git(repo, "merge-base", "--is-ancestor", current, base).returncode:
            return blocked("canonical-local-diverged", head_sha=head)
        guard()
        update = _git(repo, "merge", "--ff-only", base, timeout=120)
        if update.returncode:
            return blocked("canonical-local-sync-failed", head_sha=head)
    if _git(repo, "merge-base", "--is-ancestor", head, base).returncode == 0:
        result = _cleanup_task_after_merge_unlocked(slug, branch, expected_head=head,
                                                    merge_sha=base, scope_guard=scope_guard)
        record = json.loads(record_path.read_text(encoding="utf-8"))
        record.update(integration="no-op" if head == base else "already-integrated", no_op=True)
        guard()
        _atomic_json(record_path, record)
        return record

    if not test_commands:
        return blocked("local-test-command-required", head_sha=head, base_sha=base)
    # Fast-forward when possible; otherwise construct a two-parent merge
    # without moving the protected canonical ref or touching existing worktrees.
    if _git(repo, "merge-base", "--is-ancestor", base, head).returncode == 0:
        candidate = head
        integration = "local-fast-forward"
    else:
        merged = _git(repo, "merge-tree", "--write-tree", base, head, timeout=120)
        if merged.returncode or not merged.stdout.splitlines():
            return blocked("local-merge-conflict", head_sha=head, base_sha=base)
        tree = merged.stdout.splitlines()[0].strip()
        if not re.fullmatch(r"[0-9a-f]{40}", tree):
            return blocked("local-merge-tree-invalid", head_sha=head, base_sha=base)
        candidate = _ok(repo, "commit-tree", tree, "-p", base, "-p", head,
                        "-m", f"Integrate {branch} (locally verified)")
        integration = "local-merge"
    test_root = WORKTREE_ROOT / re.sub(r"[^A-Za-z0-9._-]+", "_", slug)
    test_root.mkdir(parents=True, exist_ok=True)
    test_dir = Path(tempfile.mkdtemp(prefix=task_id + "-test-", dir=test_root))
    attached = False
    finished = False
    keep_candidate = False
    try:
        guard()
        add = _git(repo, "worktree", "add", "--detach", str(test_dir), candidate, timeout=120)
        if add.returncode:
            return blocked("local-test-worktree-unavailable", head_sha=head)
        attached = True
        results = []
        for index, argv in enumerate(test_commands, 1):
            try:
                check = run(argv, cwd=test_dir, timeout=300)
                code = check.returncode
            except subprocess.TimeoutExpired:
                code = 124
            # Do not persist full argv or logs (potential secrets).
            results.append({"index": index, "program": Path(argv[0]).name,
                            "argv_sha256": hashlib.sha256(json.dumps(argv).encode()).hexdigest(),
                            "exit_code": code})
            if code:
                return blocked("local-test-failed", head_sha=head, base_sha=base,
                               candidate_sha=candidate, local_tests=results)
        if (_ok(test_dir, "status", "--porcelain", "--untracked-files=all")
                or _git(repo, "diff", "--check", base, candidate).returncode):
            return blocked("local-test-tree-not-clean", head_sha=head, candidate_sha=candidate,
                           local_tests=results)
        catalog = command_catalog_bridge.prepare(test_dir, slug, head)
        if catalog.get("status") not in {"ready", "not-applicable"}:
            return blocked("local-catalog-preparation-failed", head_sha=head,
                           candidate_sha=candidate, local_tests=results)
        # Recheck every input immediately before the sole canonical update.
        if (_ok(repo, "rev-parse", f"refs/heads/{canonical}") != base or
            _ok(repo, "branch", "--show-current") != canonical or
            _ok(repo, "status", "--porcelain", "--untracked-files=all") or
            _ok(task, "rev-parse", "HEAD") != head or
            _ok(repo, "ls-remote", "origin", f"refs/heads/{canonical}", timeout=45).split()[0] != base or
            _ok(task, "ls-remote", "origin", f"refs/heads/{branch}", timeout=45).split()[0] != head):
            return blocked("integration-input-advanced", head_sha=head, base_sha=base,
                           local_tests=results)
        guard()
        auth = authorize_ref_update(repo, base, candidate, canonical)
        try:
            ff = _git(repo, "merge", "--ff-only", candidate, timeout=120)
        finally:
            auth.unlink(missing_ok=True)
        if ff.returncode:
            return blocked("authorized-local-merge-failed", head_sha=head,
                           candidate_sha=candidate, local_tests=results)
        guard()
        publish = _git(repo, "push", "origin", f"refs/heads/{canonical}:refs/heads/{canonical}",
                       timeout=180)
        if publish.returncode or _ok(repo, "ls-remote", "origin",
                                    f"refs/heads/{canonical}", timeout=45).split()[0] != candidate:
            return blocked("canonical-push-or-readback-failed", head_sha=head,
                           candidate_sha=candidate, local_tests=results)
        catalog["merge_sha"] = candidate
        payload.update(status="catalog-pending", integration_reason="local-catalog-pending",
                       head_sha=head, base_sha=base, merge_sha=candidate, candidate_sha=candidate,
                       local_tests=results, integration=integration, catalog_prepared=catalog)
        keep_candidate = True
        guard()
        _atomic_json(record_path, payload)
        try:
            receipt = command_catalog_bridge.publish(catalog)
        except Exception:
            receipt = {"status": "pending", "reason": "catalog-publication-error"}
        payload["catalog"] = receipt
        if receipt.get("status") not in {"pass", "not-applicable"}:
            guard()
            _atomic_json(record_path, payload)
            return payload
        finished = True
        keep_candidate = False
    finally:
        if not keep_candidate and attached and _git(test_dir, "status", "--porcelain", "--untracked-files=all").stdout.strip() == "":
            _git(repo, "worktree", "remove", str(test_dir), timeout=120)
        elif attached and not keep_candidate:
            payload["local_test_worktree"] = str(test_dir)
            guard()
            _atomic_json(record_path, payload)
        elif not attached:
            test_dir.rmdir()
    if finished:
        _cleanup_task_after_merge_unlocked(slug, branch, expected_head=head,
                                           merge_sha=candidate, scope_guard=scope_guard)
        record = json.loads(record_path.read_text(encoding="utf-8"))
        record.update(integration=integration, local_tests=payload["local_tests"],
                      base_sha=base, merge_sha=candidate, catalog=payload["catalog"])
        record.pop("catalog_prepared", None)
        guard()
        _atomic_json(record_path, record)
        return record
    return blocked("local-integration-incomplete", head_sha=head)


def _check_rollup_activity_key(item: dict[str, Any]) -> tuple[str, str] | None:
    name = str(item.get("name") or item.get("context") or "").strip()
    if not name:
        return None
    workflow = str(item.get("workflowName") or item.get("workflow_name") or "").strip()
    return workflow, name


def _check_rollup_activity_at(item: dict[str, Any]) -> str | None:
    completed = str(item.get("completedAt") or item.get("completed_at") or "").strip()
    if completed and not completed.startswith("0001-"):
        return completed
    started = str(item.get("startedAt") or item.get("started_at") or "").strip()
    if started and not started.startswith("0001-"):
        return started
    created = str(item.get("createdAt") or item.get("created_at") or "").strip()
    if created and not created.startswith("0001-"):
        return created
    return None


def _latest_check_rollup(items: Any) -> list[dict[str, Any]]:
    if not isinstance(items, list):
        return []
    latest: dict[tuple[str, str], tuple[str, dict[str, Any]]] = {}
    passthrough: list[dict[str, Any]] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        key = _check_rollup_activity_key(item)
        activity_at = _check_rollup_activity_at(item)
        if key is None or activity_at is None:
            passthrough.append(item)
            continue
        current = latest.get(key)
        if current is None or activity_at > current[0]:
            latest[key] = (activity_at, item)
    return passthrough + [row for _, row in latest.values()]


def _check_rollup_allows_merge(items: Any) -> tuple[bool, str]:
    if not items:
        return True, "no-checks"
    for item in _latest_check_rollup(items):
        if not isinstance(item, dict):
            continue
        status = str(item.get("status") or "").upper()
        conclusion = str(item.get("conclusion") or item.get("state") or "").upper()
        if status and status not in {"COMPLETED", "SUCCESS"}:
            return False, "checks-pending"
        if conclusion in {"PENDING", "QUEUED", "IN_PROGRESS"}:
            return False, "checks-pending"
        if conclusion and conclusion not in {"SUCCESS", "NEUTRAL", "SKIPPED", "EXPECTED", "COMPLETED"}:
            return False, "checks-failed"
    return True, "checks-pass"


def discover_ready_prs(owner: str) -> list[dict[str, Any]]:
    search = run(
        ["gh", "search", "prs", PR_PREFIX, "--owner", owner, "--state", "open", "--limit", "200",
         "--json", "repository,number,title,url"],
        timeout=180,
    )
    if search.returncode:
        return []
    try:
        rows = json.loads(search.stdout)
    except json.JSONDecodeError:
        return []
    result = []
    for row in rows:
        if not str(row.get("title") or "").startswith(PR_PREFIX):
            continue
        repository = row.get("repository") or {}
        full = repository.get("nameWithOwner") or repository.get("name_with_owner")
        if not full and repository.get("owner") and repository.get("name"):
            owner_value = repository["owner"]
            owner_name = owner_value.get("login") if isinstance(owner_value, dict) else owner_value
            full = f"{owner_name}/{repository['name']}"
        if not full:
            continue
        result.append({"repo": str(full), "number": int(row["number"]), "url": row.get("url")})
    return sorted(result, key=lambda item: (item["repo"].lower(), item["number"]))


class RepoLock:
    def __init__(self, repo: str):
        safe = re.sub(r"[^A-Za-z0-9._-]+", "_", repo.lower())
        self.path = STATE_ROOT / "locks" / f"{safe}.lock"
        self.handle: Any = None

    def __enter__(self) -> "RepoLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = self.path.open("w", encoding="utf-8")
        fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX)
        return self

    def __exit__(self, exc_type: object, exc: object, tb: object) -> None:
        if self.handle:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_UN)
            self.handle.close()


def _branch_refresh_push_failure(stderr: str) -> str:
    """Classify a failed leased refresh without persisting sensitive stderr."""
    message = stderr.lower()
    if "gh007" in message and "private email" in message:
        return "branch-refresh-email-protection"
    if "stale info" in message or "non-fast-forward" in message or "fetch first" in message:
        return "branch-refresh-race"
    if "remote rejected" in message:
        return "branch-refresh-remote-rejected"
    return "branch-refresh-push-failed"


def _refresh_task_branch_to_latest_base(
    repo_slug: str,
    branch: str,
    canonical: str,
    expected_head: str,
) -> dict[str, Any]:
    """Rebase a queued task branch when canonical advanced after queueing."""
    found = _task_by_branch(repo_slug, branch)
    if found is None:
        return {"status": "deferred", "reason": "task-untracked"}
    record_path, payload = found
    worktree = Path(str(payload.get("worktree") or "")).expanduser()
    if not worktree.exists():
        return {"status": "deferred", "reason": "task-worktree-missing"}
    if _operation_in_progress(worktree):
        return {"status": "deferred", "reason": "task-git-operation-in-progress"}
    dirty = _git(worktree, "status", "--porcelain")
    if dirty.returncode or dirty.stdout.strip():
        return {"status": "deferred", "reason": "task-worktree-dirty"}
    fetched = _git(
        worktree, "fetch", "--no-tags", "origin",
        f"+refs/heads/{canonical}:refs/remotes/origin/{canonical}", timeout=180,
    )
    if fetched.returncode:
        return {"status": "deferred", "reason": "base-fetch-failed"}
    local_head = _ok(worktree, "rev-parse", "HEAD")
    remote_base = _ok(worktree, "rev-parse", f"refs/remotes/origin/{canonical}")
    if local_head != expected_head:
        # A successful rebase followed by a failed leased push leaves a clean
        # local candidate and the original remote PR head. Recover only when
        # a fresh, conflict-free replay reproduces the candidate's exact tree.
        original_base = str(payload.get("base_sha") or "")
        if not re.fullmatch(r"[0-9a-f]{40}", original_base):
            return {"status": "deferred", "reason": "task-head-drift"}
        if _git(worktree, "merge-base", "--is-ancestor", original_base, expected_head).returncode:
            return {"status": "deferred", "reason": "task-head-drift"}
        # The canonical branch can advance again while a failed push is being
        # retried. Prove the stranded head was an exact replay on its *previous*
        # canonical base before ever rebasing it onto the newest canonical tip.
        shared = _git(worktree, "merge-base", local_head, remote_base)
        if shared.returncode or not re.fullmatch(r"[0-9a-f]{40}", shared.stdout.strip()):
            return {"status": "deferred", "reason": "task-head-drift"}
        candidate_base = shared.stdout.strip()
        if _git(worktree, "merge-base", "--is-ancestor", original_base, candidate_base).returncode:
            return {"status": "deferred", "reason": "task-head-drift"}
        replay = _git(worktree, "merge-tree", "--write-tree", "--merge-base",
                      original_base, expected_head, candidate_base, timeout=120)
        if replay.returncode or replay.stdout.strip() != _ok(worktree, "rev-parse", "HEAD^{tree}"):
            return {"status": "deferred", "reason": "task-head-drift"}
        if candidate_base != remote_base:
            updated = _git(worktree, "merge-tree", "--write-tree", "--merge-base",
                           original_base, expected_head, remote_base, timeout=120)
            if updated.returncode:
                return {"status": "deferred", "reason": "semantic-conflict"}
            advanced = _git(worktree, "rebase", f"refs/remotes/origin/{canonical}", timeout=300)
            if advanced.returncode:
                _git(worktree, "rebase", "--abort", timeout=120)
                return {"status": "deferred", "reason": "semantic-conflict"}
            local_head = _ok(worktree, "rev-parse", "HEAD")
            if updated.stdout.strip() != _ok(worktree, "rev-parse", "HEAD^{tree}"):
                return {"status": "deferred", "reason": "task-head-drift"}
        pushed = _git(
            worktree, "push",
            f"--force-with-lease=refs/heads/{branch}:{expected_head}",
            "origin", f"HEAD:refs/heads/{branch}", timeout=300,
        )
        if pushed.returncode:
            return {"status": "deferred", "reason": _branch_refresh_push_failure(pushed.stderr)}
        payload.update(status="queued", base_sha=remote_base, head_sha=local_head,
                       refreshed_at=_iso_now())
        _atomic_json(record_path, payload)
        return {"status": "refreshed"}
    contains = _git(worktree, "merge-base", "--is-ancestor", remote_base, local_head)
    if contains.returncode == 0:
        payload["base_sha"] = remote_base
        payload["head_sha"] = local_head
        _atomic_json(record_path, payload)
        return {"status": "current"}
    if contains.returncode != 1:
        return {"status": "deferred", "reason": "base-relation-failed"}
    rebased = _git(worktree, "rebase", f"refs/remotes/origin/{canonical}", timeout=300)
    if rebased.returncode:
        _git(worktree, "rebase", "--abort", timeout=120)
        return {"status": "deferred", "reason": "semantic-conflict"}
    new_head = _ok(worktree, "rev-parse", "HEAD")
    pushed = _git(
        worktree, "push",
        f"--force-with-lease=refs/heads/{branch}:{expected_head}",
        "origin", f"HEAD:refs/heads/{branch}", timeout=300,
    )
    if pushed.returncode:
        return {"status": "deferred", "reason": _branch_refresh_push_failure(pushed.stderr)}
    payload["status"] = "queued"
    payload["base_sha"] = remote_base
    payload["head_sha"] = new_head
    payload["refreshed_at"] = _iso_now()
    _atomic_json(record_path, payload)
    return {"status": "refreshed"}


def _github_json(endpoint: str) -> Any:
    response = run(["gh", "api", endpoint], timeout=120)
    if response.returncode:
        raise ValueError("GitHub evidence unavailable")
    return json.loads(response.stdout)


def _dependency_reason(repo: str, body: str) -> str | None:
    # Dependencies are explicit, never inferred from issue-closing references.
    for declaration in re.findall(r"(?im)^\s*depends[- ]on\s*:\s*(.+)$", body):
        refs = re.findall(r"https://github\.com/([\w.-]+/[\w.-]+)/pull/(\d+)|([\w.-]+/[\w.-]+)?#(\d+)", declaration)
        if not refs:
            return "dependency-invalid"
        for url_repo, url_number, short_repo, short_number in refs:
            dependency_repo = url_repo or short_repo or repo
            dependency_number = url_number or short_number
            try:
                dependency = _github_json(f"repos/{dependency_repo}/pulls/{dependency_number}")
            except (ValueError, TypeError):
                return "dependency-unverified"
            if not dependency.get("merged_at"):
                return "dependency-unmerged"
    return None


def _patch_ranges(patch: str) -> list[tuple[int, int]]:
    return [(int(start), int(start) + max(1, int(count or "1")))
            for start, count in re.findall(r"(?m)^@@ -(\d+)(?:,(\d+))? \+", patch)]


def _independence_reason(repo: str, head: str, canonical: str, blocked_prs: list[int]) -> str | None:
    if not blocked_prs:
        return None
    try:
        # All comparisons share a live canonical SHA. Context overlap fails closed;
        # non-overlapping edits still have to rebase and pass CI on current main.
        base = _github_json(f"repos/{repo}/commits/{quote(canonical, safe='')}")["sha"]
        candidate = _github_json(f"repos/{repo}/compare/{base}...{head}")
        for number in blocked_prs:
            prior = _github_json(f"repos/{repo}/pulls/{number}")
            if prior.get("merged_at") or prior.get("state") != "open":
                continue
            earlier = _github_json(f"repos/{repo}/compare/{base}...{prior['head']['sha']}")
            for comparison in (candidate, earlier):
                if comparison.get("total_commits", 0) > len(comparison["commits"]) or len(comparison["files"]) >= 300:
                    return "independence-unverified"
            if {c["sha"] for c in candidate["commits"]} & {c["sha"] for c in earlier["commits"]}:
                return "dependency-unmerged"
            for a in candidate["files"]:
                for b in earlier["files"]:
                    if {a["filename"], a.get("previous_filename", a["filename"])}.isdisjoint(
                        {b["filename"], b.get("previous_filename", b["filename"])}):
                        continue
                    if a.get("status") != "modified" or b.get("status") != "modified":
                        return "queue-overlapping-change"
                    ar, br = _patch_ranges(a.get("patch", "")), _patch_ranges(b.get("patch", ""))
                    if not ar or not br:
                        return "independence-unverified"
                    if any(x <= v and u <= y for x, y in ar for u, v in br):
                        return "queue-overlapping-change"
    except (ValueError, KeyError, TypeError):
        return "independence-unverified"
    return None


def _redacted_source_policy(repo: str, number: int) -> dict[str, Any] | None:
    """Resolve private Git policy through existing registry/task owners."""
    root = resolve_repo_path(repo)
    task = _task_by_pr(repo, number)
    if root is None and task:
        root = Path(str(task[1]["repo_path"]))
    if root is None or _git(root, "config", "--bool", "--get", "megavault.redactedFastForward").stdout.strip() != "true":
        return None
    expected = _git(root, "config", "--get", "megavault.redactedRepositoryId").stdout.strip()
    if not expected.isdecimal():
        raise ValueError("redacted repository ID binding unavailable")
    remote = "https://github.com/" + repo
    database = Path.home() / "MegaVault/megavault.sqlite"
    with closing(sqlite3.connect(f"file:{database}?mode=ro", uri=True)) as conn:
        rows = conn.execute("SELECT worktree_path FROM repositories WHERE canonical=1 AND status='active' AND remote_url IN (?,?)",(remote,remote+".git")).fetchall()
    return {"github_id":int(expected),"active":len(rows)==1 and Path(rows[0][0]).resolve()==root.resolve()}


def _redacted_fast_forward_pr(repo: str, number: int, branch: str, head: str, head_branch: str, *, expected_repository_id: int, before_update=None, update_ref=None) -> dict[str, Any]:
    """Owner-only FF of the tested bytes, never a GitHub-generated merge commit."""
    def api(endpoint: str, *args: str) -> Any:
        result = run(["gh", "api", endpoint, *args], timeout=120)
        if result.returncode:
            raise ValueError("redacted integration API failed")
        return json.loads(result.stdout)
    try:
        metadata = api("repos/" + repo)
        if metadata["id"] != expected_repository_id:
            raise ValueError("redacted repository identity changed")
        base = api(f"repos/{repo}/branches/{branch}")["commit"]["sha"]
        comparison = api(f"repos/{repo}/compare/{base}...{head}")
        if comparison["status"] not in ("ahead", "identical") or comparison.get("behind_by", 0):
            raise ValueError("redacted integration requires fast-forward")
        commits = api(f"repos/{repo}/commits?sha={head}&per_page=100", "--paginate", "--slurp")
        if not commits or not any(commits):
            raise ValueError("redacted commit metadata unavailable")
        for page in commits:
            for commit in page:
                for role in ("author", "committer"):
                    identity = commit["commit"][role]
                    if identity["name"] != "Redacted maintainer" or identity["email"] != "redacted@example.invalid":
                        raise ValueError("redacted commit identity required")
        if before_update is not None:
            before_update(base)
        if base != head:
            # Non-forced update preserves every concurrent canonical commit.
            # Public branch protection checks the actual tested head as well.
            if update_ref is None:
                api(f"repos/{repo}/git/refs/heads/{branch}", "--method", "PATCH", "-f", "sha=" + head, "-F", "force=false")
            else:
                update_ref()
        if api(f"repos/{repo}/branches/{branch}")["commit"]["sha"] != head:
            raise ValueError("redacted canonical readback mismatch")
        pr = api(f"repos/{repo}/pulls/{number}")
        if not pr.get("merged"):
            return {"repo":repo,"number":number,"status":"deferred","reason":"fast-forward-applied-awaiting-pr-readback"}
        return {"repo":repo,"number":number,"status":"merged","sha":head,"head_branch":head_branch,"head_sha":head,"redacted_fast_forward":True}
    except (ValueError, KeyError, TypeError):
        return {"repo":repo,"number":number,"status":"deferred","reason":"redacted-fast-forward-verification-failed"}


HARD_RETRY_REASONS = frozenset({
    "branch-refresh-email-protection", "task-head-drift", "checks-failed",
    "semantic-conflict", "task-worktree-dirty", "task-git-operation-in-progress",
})


def _retry_fingerprint(info: dict[str, Any], payload: dict[str, Any], blocked_prs: list[int]) -> str | None:
    # Without a live base identity, suppression cannot be justified.
    if not re.fullmatch(r"[0-9a-f]{40}", str(info.get("canonicalLiveOid") or "")):
        return None
    worktree = Path(str(payload.get("worktree") or ""))
    if not worktree.is_dir():
        return None
    local = []
    for argv in (("rev-parse", "HEAD"), ("status", "--porcelain=v1", "--untracked-files=all"),
                 ("var", "GIT_COMMITTER_IDENT")):
        result = _git(worktree, *argv)
        if result.returncode:
            return None
        # Git identity timestamps vary every second; only identity matters.
        value = result.stdout.strip()
        if argv[0] == "var":
            value = value.rsplit(">", 1)[0] + ">"
        local.append(value)
    operation = _operation_in_progress(worktree)
    evidence = {"pr": info, "local": local, "operation": operation, "predecessors": blocked_prs}
    return hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()


def _read_integration_pr(repo: str, number: int) -> tuple[dict[str, Any], str | None]:
    view = run(["gh", "pr", "view", str(number), "--repo", repo,
                "--json", "number,title,body,state,isDraft,mergeable,baseRefName,baseRefOid,headRefName,headRefOid,statusCheckRollup,mergeCommit,isCrossRepository,headRepository,headRepositoryOwner"], timeout=120)
    if view.returncode:
        return {}, "pr-read-failed"
    try:
        info = json.loads(view.stdout)
    except json.JSONDecodeError:
        return {}, "pr-json-invalid"
    return (info, None) if isinstance(info, dict) else ({}, "pr-json-invalid")


def _authorized_pr_task(repo: str, number: int, info: dict[str, Any]) -> tuple[tuple[Path, dict[str, Any]] | None, str | None]:
    """Remote labels describe a PR; only a queued local receipt authorizes it."""
    try:
        found = _task_by_pr(repo, number)
    except RuntimeError:
        return None, "task-identity-ambiguous"
    if found is None:
        return None, "task-untracked"
    path, payload = found
    state = str(info.get("state") or "").upper()
    if state not in {"OPEN", "MERGED"}:
        return None, "pr-not-open-or-merged"
    statuses = {"queued", "ready"} if state == "OPEN" else {"queued", "ready", "merged", "catalog-pending"}
    if payload.get("status") not in statuses:
        return None, "task-not-queued"
    source = info.get("headRepository") or {}
    owner = info.get("headRepositoryOwner") or {}
    if not isinstance(source, dict) or not isinstance(owner, dict):
        return None, "pr-source-unverified"
    source_repo = str(source.get("nameWithOwner") or "")
    if not source_repo and owner.get("login") and source.get("name"):
        source_repo = f"{owner['login']}/{source['name']}"
    if info.get("isCrossRepository") is not False or source_repo.lower() != repo.lower():
        return None, "pr-source-unverified"
    branch = str(payload.get("branch") or "")
    if (info.get("number") != number
            or not branch.startswith(TASK_PREFIX) or info.get("headRefName") != branch
            or not payload.get("canonical_branch") or info.get("baseRefName") != payload["canonical_branch"]
            or not payload.get("head_sha") or info.get("headRefOid") != payload["head_sha"]):
        return None, "task-pr-identity-mismatch"
    try:
        branch_owner = _task_by_branch(repo, branch)
    except RuntimeError:
        return None, "task-identity-ambiguous"
    if branch_owner is None or branch_owner[0] != path:
        return None, "task-identity-ambiguous"
    return found, None


def integrate_pr(repo: str, number: int, *, blocked_prs: list[int] | None = None) -> dict[str, Any]:
    with RepoLock(repo):
        info, reason = _read_integration_pr(repo, number)
        if reason:
            return {"repo": repo, "number": number, "status": "deferred", "reason": reason}
        if not str(info.get("title") or "").startswith(PR_PREFIX):
            return {"repo": repo, "number": number, "status": "ignored"}
        found, reason = _authorized_pr_task(repo, number, info)
        if reason:
            return {"repo": repo, "number": number, "status": "deferred", "reason": reason}
        # baseRefOid is the PR's diff base and may lag the actual branch tip.
        # Suppression must expire as soon as the server's canonical tip moves.
        if found and info.get("baseRefName"):
            live = run(["gh", "api", f"repos/{repo}/git/ref/heads/{quote(info['baseRefName'], safe='')}"], timeout=60)
            try:
                info["canonicalLiveOid"] = json.loads(live.stdout)["object"]["sha"] if not live.returncode else None
            except (ValueError, KeyError, TypeError):
                info["canonicalLiveOid"] = None
        fingerprint = _retry_fingerprint(info, found[1], blocked_prs or []) if found else None
        retry = found[1].get("integration_retry", {}) if found else {}
        if (str(info.get("state") or "").upper() == "OPEN" and fingerprint
                and retry.get("fingerprint") == fingerprint and retry.get("reason") in HARD_RETRY_REASONS):
            # Queue discovery observes every open PR first; retain the actual
            # blocker instead of displaying an unchanged failure as progress.
            _observe_task(repo, str(info.get("headRefName") or ""), retry["reason"],
                          reason=retry["reason"], pr_number=number)
            return {"repo": repo, "number": number, "status": "deferred",
                    "reason": retry["reason"], "retry_suppressed": True}
        result = _integrate_pr_once(repo, number, info, blocked_prs=blocked_prs)
        # Store the post-attempt local state: a rejected push can leave a valid
        # local candidate, which must not be replayed again on every timer tick.
        if found:
            path, _ = found
            payload = json.loads(path.read_text(encoding="utf-8"))
            if result.get("reason") in HARD_RETRY_REASONS:
                after = _retry_fingerprint(info, payload, blocked_prs or [])
                if after:
                    payload["integration_retry"] = {"fingerprint": after, "reason": result["reason"]}
            else:
                payload.pop("integration_retry", None)
            _atomic_json(path, payload)
        return result


def _integrate_pr_once(repo: str, number: int, info: dict[str, Any], *, blocked_prs: list[int] | None = None) -> dict[str, Any]:
    if not str(info.get("title") or "").startswith(PR_PREFIX):
        return {"repo": repo, "number": number, "status": "ignored"}
    _, reason = _authorized_pr_task(repo, number, info)
    if reason:
        return {"repo": repo, "number": number, "status": "deferred", "reason": reason}
    head_branch = str(info.get("headRefName") or "")
    head = str(info.get("headRefOid") or "")
    if str(info.get("state") or "").upper() == "MERGED":
        merge_commit = info.get("mergeCommit") or {}
        merge_sha = str(merge_commit.get("oid") or "") if isinstance(merge_commit, dict) else ""
        return {
            "repo": repo,
            "number": number,
            "status": "merged",
            "sha": merge_sha,
            "head_branch": head_branch,
            "head_sha": head,
            "already_merged": True,
        }
    repo_view = run(["gh", "repo", "view", repo, "--json", "defaultBranchRef"], timeout=120)
    if repo_view.returncode:
        return {"repo": repo, "number": number, "status": "deferred", "reason": "repo-read-failed"}
    try:
        repo_info = json.loads(repo_view.stdout)
        default_branch = str((repo_info.get("defaultBranchRef") or {}).get("name") or "")
    except Exception:
        default_branch = ""
    if not default_branch or str(info.get("baseRefName") or "") != default_branch:
        return {"repo": repo, "number": number, "status": "deferred", "reason": "wrong-base-branch"}
    if info.get("isDraft"):
        return {"repo": repo, "number": number, "status": "deferred", "reason": "draft"}
    if not head_branch.startswith(TASK_PREFIX):
        return {"repo": repo, "number": number, "status": "deferred", "reason": "non-task-branch"}
    dependency_reason = _dependency_reason(repo, str(info.get("body") or ""))
    if dependency_reason:
        return {"repo": repo, "number": number, "status": "deferred", "reason": dependency_reason}
    if not head:
        return {"repo": repo, "number": number, "status": "deferred", "reason": "head-missing"}
    independence_reason = _independence_reason(repo, head, default_branch, blocked_prs or [])
    if independence_reason:
        _observe_task(repo, head_branch, independence_reason, reason=independence_reason, pr_number=number)
        return {"repo": repo, "number": number, "status": "deferred", "reason": independence_reason}
    redacted = _redacted_source_policy(repo, number)
    bootstrap_task = _task_by_pr(repo, number)
    bootstrap = bool(bootstrap_task and private_bootstrap.authorization_path(bootstrap_task[0]).exists())
    if bootstrap and (not redacted or redacted["active"]):
        return {"repo": repo, "number": number, "status": "deferred", "reason": "private-bootstrap-policy-changed"}
    if redacted and not redacted["active"]:
        # A future target is never rebased/refreshed outside its approved
        # object inventory. Only this explicit task authorization can proceed.
        if str(info.get("mergeable") or "").upper() != "MERGEABLE":
            return {"repo": repo, "number": number, "status": "deferred", "reason": "mergeable-unknown"}
        return private_bootstrap.integrate(sys.modules[__name__], repo, number, default_branch,
                                           head, head_branch, redacted["github_id"])
    refreshed = _refresh_task_branch_to_latest_base(repo, head_branch, default_branch, head)
    if refreshed.get("status") == "refreshed":
        _observe_task(repo, head_branch, "rebasing", reason="branch-refreshed", pr_number=number)
        return {"repo": repo, "number": number, "status": "deferred", "reason": "branch-refreshed"}
    if refreshed.get("status") == "deferred":
        refresh_reason = str(refreshed.get("reason") or "branch-refresh-failed")
        _observe_task(repo, head_branch, refresh_reason, reason=refresh_reason, pr_number=number)
        return {"repo": repo, "number": number, "status": "deferred", "reason": refresh_reason}
    allowed, check_reason = _check_rollup_allows_merge(info.get("statusCheckRollup"))
    if not allowed:
        _observe_task(repo, head_branch, check_reason, reason=check_reason, pr_number=number)
        return {"repo": repo, "number": number, "status": "deferred", "reason": check_reason}
    mergeable = str(info.get("mergeable") or "").upper()
    if mergeable != "MERGEABLE":
        merge_reason = f"mergeable-{mergeable.lower() or 'unknown'}"
        _observe_task(repo, head_branch, "merge-wait", reason=merge_reason, pr_number=number)
        return {"repo": repo, "number": number, "status": "deferred", "reason": merge_reason}
    _observe_task(repo, head_branch, "integrating", pr_number=number)
    if redacted:
        return _redacted_fast_forward_pr(repo, number, default_branch, head, head_branch, expected_repository_id=redacted["github_id"])
    merged = run(
        ["gh", "api", "--method", "PUT", f"repos/{repo}/pulls/{number}/merge",
         "-f", f"sha={head}", "-f", "merge_method=merge"],
        timeout=180,
    )
    if merged.returncode:
        _observe_task(repo, head_branch, "merge-race-or-failure", reason="merge-race-or-failure", pr_number=number)
        return {"repo": repo, "number": number, "status": "deferred", "reason": "merge-race-or-failure"}
    try:
        payload = json.loads(merged.stdout)
    except json.JSONDecodeError:
        payload = {}
    if not payload.get("merged"):
        return {"repo": repo, "number": number, "status": "deferred", "reason": str(payload.get("message") or "merge-failed")}
    return {
        "repo": repo,
        "number": number,
        "status": "merged",
        "sha": payload.get("sha"),
        "head_branch": head_branch,
        "head_sha": head,
    }


def _retry_pending_catalog_publications() -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    if not STATE_ROOT.is_dir():
        return results
    for path in sorted(STATE_ROOT.glob("*/tasks/*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        prepared = payload.get("catalog_prepared")
        if payload.get("status") != "catalog-pending" or not isinstance(prepared, dict):
            continue
        publication = command_catalog_bridge.publish(prepared)
        item = {
            "repo": payload.get("repo"),
            "number": payload.get("pr_number"),
            "status": "catalog-retry",
            "command_catalog": publication,
        }
        if publication.get("status") in {"pass", "not-applicable"}:
            item["cleanup"] = cleanup_task_after_merge(
                str(payload.get("repo") or ""),
                str(payload.get("branch") or ""),
                expected_head=str(payload.get("integrated_head") or "") or None,
                merge_sha=str(payload.get("merge_sha") or "") or None,
            )
            item["status"] = "merged"
        results.append(item)
    return results


def process_ready_prs(owner: str) -> dict[str, Any]:
    results: list[dict[str, Any]] = _retry_pending_catalog_publications()
    blocked_prs: dict[str, list[int]] = {}
    discovered = discover_ready_prs(owner)
    repo_sizes: dict[str, int] = {}
    repo_positions: dict[str, int] = {}
    for item in discovered:
        key = str(item["repo"]).lower()
        repo_sizes[key] = repo_sizes.get(key, 0) + 1
    for item in discovered:
        repo_key = str(item["repo"]).lower()
        repo_positions[repo_key] = repo_positions.get(repo_key, 0) + 1
        position = repo_positions[repo_key]
        size = repo_sizes[repo_key]
        try:
            found = _task_by_pr(str(item["repo"]), int(item["number"]))
        except RuntimeError:
            results.append({**item, "status": "ignored", "reason": "task-identity-ambiguous"})
            continue
        if found is None or found[1].get("status") not in {"queued", "ready"}:
            results.append({**item, "status": "ignored", "reason": "task-not-queued"})
            continue
        info, reason = _read_integration_pr(str(item["repo"]), int(item["number"]))
        if reason is None:
            found, reason = _authorized_pr_task(str(item["repo"]), int(item["number"]), info)
        if reason:
            # Unowned/fork PRs must neither observe tasks nor block their queue.
            results.append({**item, "status": "ignored", "reason": reason})
            continue
        branch = str(found[1].get("branch") or "") if found else ""
        catalog: dict[str, Any] | None = None
        bootstrap = bool(found and private_bootstrap.authorization_path(found[0]).exists())
        if found and not bootstrap:
            worktree = Path(str(found[1].get("worktree") or ""))
            try:
                source_commit = _ok(worktree, "rev-parse", "HEAD")
                catalog = command_catalog_bridge.prepare(worktree, str(item["repo"]), source_commit)
            except (OSError, RuntimeError, subprocess.SubprocessError, ValueError):
                catalog = {"status": "blocked", "reason": "catalog-prepare-error"}
            if catalog.get("status") == "blocked":
                reason = str(catalog.get("reason") or "catalog-prepare-failed")
                if branch:
                    _observe_task(item["repo"], branch, "catalog-blocked", reason=reason, pr_number=item["number"])
                blocked_prs.setdefault(repo_key, []).append(int(item["number"]))
                results.append({"repo": item["repo"], "number": item["number"], "status": "deferred", "reason": reason})
                continue
        if branch:
            _observe_task(item["repo"], branch, "queued", pr_number=item["number"], pr_url=str(item.get("url") or ""), queue_position=position, queue_size=size)
        result = integrate_pr(item["repo"], item["number"], blocked_prs=blocked_prs.get(repo_key, []))
        bootstrap = bootstrap or bool(result.get("private_bootstrap"))
        if result.get("status") == "merged" and result.get("head_branch"):
            if catalog is not None:
                catalog["merge_sha"] = result.get("sha")
            publication = ({"status": "not-applicable", "reason": "private-bootstrap"} if bootstrap
                           else command_catalog_bridge.publish(catalog or {"status": "not-applicable"}))
            result["command_catalog"] = publication
            if publication.get("status") not in {"pass", "not-applicable"}:
                if branch:
                    _observe_task(item["repo"], branch, "catalog-pending", reason=str(publication.get("reason") or "catalog-pending"), pr_number=item["number"])
                if found:
                    pending_payload = json.loads(found[0].read_text(encoding="utf-8"))
                    pending_payload["status"] = "catalog-pending"
                    pending_payload["catalog_prepared"] = catalog
                    pending_payload["merge_sha"] = result.get("sha")
                    pending_payload["integrated_head"] = result.get("head_sha")
                    pending_payload["integration_state"] = "catalog-pending"
                    pending_payload["integration_reason"] = str(publication.get("reason") or "catalog-pending")
                    pending_payload["integration_observed_at"] = _iso_now()
                    _atomic_json(found[0], pending_payload)
                result["catalog_pending"] = True
                blocked_prs.setdefault(repo_key, []).append(int(item["number"]))
                results.append(result)
                continue
            if bootstrap:
                # Preserve the reviewed future checkout/task inventory for the
                # cutover owner; do not resolve it through active canonical routing.
                with RepoLock(str(item["repo"])):
                    payload = json.loads(found[0].read_text(encoding="utf-8"))
                    payload.update(status="merged", integration_state="merged",
                                   merge_sha=result.get("sha"), integrated_head=result.get("head_sha"))
                    _atomic_json(found[0], payload)
                result["cleanup"] = {"status": "preserved", "reason": "private-bootstrap"}
                results.append(result)
                continue
            result["cleanup"] = cleanup_task_after_merge(
                str(result["repo"]),
                str(result["head_branch"]),
                expected_head=str(result.get("head_sha") or "") or None,
                merge_sha=str(result.get("sha") or "") or None,
            )
        else:
            blocked_prs.setdefault(repo_key, []).append(int(item["number"]))
        results.append(result)
    return {
        "found": len(results),
        "merged": sum(1 for item in results if item.get("status") == "merged"),
        "deferred": sum(1 for item in results if item.get("status") == "deferred"),
        "results": results,
    }


def wait_task_merged(
    repo: Path,
    task_id: str,
    *,
    timeout: float = 900.0,
    poll_seconds: float = 10.0,
) -> dict[str, Any]:
    """Compatibility observer; workers never perform canonical integration."""
    import time
    repo = repo.expanduser().resolve()
    payload = finish_task(repo, task_id)
    if payload.get("status") == "merged":
        return {
            **payload,
            "no_op": payload.get("integration") == "no-op",
        }
    deadline = time.monotonic() + timeout
    while True:
        current = json.loads(_task_record(repo, task_id).read_text(encoding="utf-8"))
        if current.get("status") == "merged":
            return current
        if time.monotonic() >= deadline:
            raise RuntimeError("single-writer integration timeout")
        time.sleep(max(1.0, poll_seconds))


def start_roadmap_task(
    repo_slug: str,
    project_id: str | int | None,
    task_id: str,
    *,
    actor: str = "codex",
) -> dict[str, Any]:
    raise RuntimeError("C3 is retired; start the project issue with repo-task start")
    repo = resolve_repo_path(repo_slug, project_id)
    if repo is None:
        raise RuntimeError(f"canonical worktree not found for {repo_slug}")
    payload = start_task(repo, task_id, actor)
    payload["roadmap_prompt_id"] = _safe_task_id(task_id)
    _atomic_json(_task_record(repo, task_id), payload)
    return payload


def pending_roadmap_completions() -> list[dict[str, Any]]:
    """Return merged roadmap-backed tasks whose terminal PASS has not been queued yet."""
    if not STATE_ROOT.is_dir():
        return []
    pending: list[dict[str, Any]] = []
    for path in sorted(STATE_ROOT.glob("*/tasks/*.json")):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        task_id = str(payload.get("task_id") or "")
        if payload.get("status") != "merged" or not re.fullmatch(r"\d{6}", task_id):
            continue
        # Only tasks explicitly created through roadmap_start are allowed to
        # drive roadmap completion. Actor=codex is not sufficient: ordinary or
        # historical Codex task records must never synthesize terminal roadmap
        # requests for unrelated six-digit IDs.
        is_roadmap = str(payload.get("roadmap_prompt_id") or "") == task_id
        if not is_roadmap or payload.get("roadmap_completion_queued_at") or payload.get("roadmap_completion_deferred"):
            continue
        pending.append(payload)
    return pending


def defer_roadmap_completion(task_id: str, reason: str | None = None) -> dict[str, Any]:
    found = _find_task_record_any(task_id)
    if found is None:
        raise RuntimeError(f"unknown task: {task_id}")
    path, payload = found
    if str(payload.get("roadmap_prompt_id") or "") != str(payload.get("task_id") or ""):
        raise RuntimeError(f"task is not roadmap-backed: {task_id}")
    normalized_reason = reason.strip() if reason and reason.strip() else None
    if payload.get("roadmap_completion_deferred"):
        if payload.get("roadmap_completion_defer_reason") != normalized_reason:
            raise RuntimeError(f"roadmap completion already deferred with a different reason: {task_id}")
        return payload
    if payload.get("roadmap_completion_queued_at"):
        raise RuntimeError(f"roadmap completion already queued: {task_id}")
    payload["roadmap_completion_deferred"] = True
    payload["roadmap_completion_defer_reason"] = normalized_reason
    _atomic_json(path, payload)
    return payload


def release_roadmap_completion(task_id: str) -> dict[str, Any]:
    found = _find_task_record_any(task_id)
    if found is None:
        raise RuntimeError(f"unknown task: {task_id}")
    path, payload = found
    if str(payload.get("roadmap_prompt_id") or "") != str(payload.get("task_id") or ""):
        raise RuntimeError(f"task is not roadmap-backed: {task_id}")
    payload.pop("roadmap_completion_deferred", None)
    payload.pop("roadmap_completion_defer_reason", None)
    _atomic_json(path, payload)
    return payload


def mark_roadmap_completion_queued(task_id: str) -> dict[str, Any]:
    found = _find_task_record_any(task_id)
    if found is None:
        raise RuntimeError(f"unknown task: {task_id}")
    path, payload = found
    payload["roadmap_completion_queued_at"] = _iso_now()
    _atomic_json(path, payload)
    return payload


def finish_task_any(task_id: str, repo: str | None = None, *,
                    test_commands: list[list[str]] | None = None) -> dict[str, Any]:
    found = _find_task_record_any(task_id, repo)
    if found is None:
        return {"status": "no-task-record", "task_id": _safe_task_id(task_id)}
    _, payload = found
    return finish_task(Path(str(payload["repo_path"])), task_id, test_commands=test_commands)


def wait_task_any(task_id: str, *, timeout: float = 900.0, repo: str | None = None) -> dict[str, Any]:
    found = _find_task_record_any(task_id, repo)
    if found is None:
        return {"status": "no-task-record", "task_id": _safe_task_id(task_id)}
    _, payload = found
    return wait_task_merged(Path(str(payload["repo_path"])), task_id, timeout=timeout)


def _print_start(payload: dict[str, Any]) -> None:
    print(payload["worktree"])


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Per-repository single-writer task helper.")
    sub = parser.add_subparsers(dest="command", required=True)
    start = sub.add_parser("start")
    start.add_argument("--repo", type=Path, required=True)
    start.add_argument("--task-id", required=True)
    start.add_argument("--actor", default="agent")
    roadmap_start = sub.add_parser("start-roadmap")
    roadmap_start.add_argument("--repo-slug", required=True)
    roadmap_start.add_argument("--project-id")
    roadmap_start.add_argument("--task-id", required=True)
    roadmap_start.add_argument("--actor", default="codex")
    finish = sub.add_parser("finish")
    finish.add_argument("--repo", type=Path, required=True)
    finish.add_argument("--task-id", required=True)
    finish.add_argument("--test-command", action="append", default=[],
                        help="JSON argv array for a local validation; repeat for multiple checks")
    finish_any = sub.add_parser("finish-any")
    finish_any.add_argument("--task-id", required=True)
    finish_any.add_argument("--repo")
    finish_any.add_argument("--test-command", action="append", default=[])
    status_any = sub.add_parser("status-any")
    status_any.add_argument("--task-id", required=True)
    status_any.add_argument("--repo")
    retire = sub.add_parser("retire-superseded")
    retire.add_argument("--repo", type=Path, required=True)
    retire.add_argument("--task-id", required=True)
    retire.add_argument("--terminal-evidence", required=True)
    defer_completion = sub.add_parser("defer-roadmap-completion")
    defer_completion.add_argument("--task-id", required=True)
    defer_completion.add_argument("--reason")
    release_completion = sub.add_parser("release-roadmap-completion")
    release_completion.add_argument("--task-id", required=True)
    status_all = sub.add_parser("status-all")
    status_all.add_argument("--roadmap-only", action="store_true")
    heartbeat = sub.add_parser("heartbeat")
    heartbeat.add_argument("--repo", type=Path, required=True)
    heartbeat.add_argument("--task-id", required=True)
    wait = sub.add_parser("wait")
    wait.add_argument("--repo", type=Path, required=True)
    wait.add_argument("--task-id", required=True)
    wait.add_argument("--timeout", type=float, default=900.0)
    wait_any = sub.add_parser("wait-any")
    wait_any.add_argument("--task-id", required=True)
    wait_any.add_argument("--repo")
    wait_any.add_argument("--timeout", type=float, default=900.0)
    guard = sub.add_parser("guard")
    guard.add_argument("--repo", type=Path, required=True)
    guard.add_argument("--branch")
    authorize = sub.add_parser("authorize-private-bootstrap")
    authorize.add_argument("--repo", type=Path, required=True)
    authorize.add_argument("--task-id", required=True)
    authorize.add_argument("--cutover-plan", type=Path, required=True)
    authorize.add_argument("--expected-head", required=True)
    authorize.add_argument("--ci-run-id", type=int, required=True)
    authorize.add_argument("--ci-workflow", required=True)
    revoke = sub.add_parser("revoke-private-bootstrap")
    revoke.add_argument("--repo", type=Path, required=True)
    revoke.add_argument("--task-id", required=True)
    archive = sub.add_parser("archive-worktree", help="privately preserve and retire an explicitly reviewed inactive checkout")
    archive.add_argument("--repo", type=Path, required=True)
    archive.add_argument("--review-file", type=Path, required=True)
    process = sub.add_parser("process")
    process.add_argument("--owner", default="gernalix")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "start":
            payload = start_task(args.repo, args.task_id, args.actor)
            _print_start(payload)
        elif args.command == "start-roadmap":
            payload = start_roadmap_task(
                args.repo_slug,
                args.project_id,
                args.task_id,
                actor=args.actor,
            )
            _print_start(payload)
        elif args.command == "finish":
            tests = [json.loads(item) for item in args.test_command]
            payload = finish_task(args.repo, args.task_id, test_commands=tests)
            print(json.dumps({"status": payload.get("status"), "integration": payload.get("integration"),
                              "merge_sha": payload.get("merge_sha"),
                              "reason": payload.get("integration_reason")}, sort_keys=True))
            return 0 if payload.get("status") == "merged" else 2
        elif args.command == "finish-any":
            tests = [json.loads(item) for item in args.test_command]
            payload = finish_task_any(args.task_id, args.repo, test_commands=tests)
            print(json.dumps(payload, sort_keys=True))
            return 0 if payload.get("status") in {"merged", "no-task-record"} else 2
        elif args.command == "status-any":
            print(json.dumps(task_status_any(args.task_id, args.repo), sort_keys=True))
        elif args.command == "retire-superseded":
            print(json.dumps(retire_superseded_task(args.repo, args.task_id,
                                                    args.terminal_evidence), sort_keys=True))
        elif args.command == "defer-roadmap-completion":
            print(json.dumps(defer_roadmap_completion(args.task_id, args.reason), sort_keys=True))
        elif args.command == "release-roadmap-completion":
            print(json.dumps(release_roadmap_completion(args.task_id), sort_keys=True))
        elif args.command == "status-all":
            print(json.dumps({"tasks": all_task_statuses(roadmap_only=args.roadmap_only)}, sort_keys=True))
        elif args.command == "heartbeat":
            payload = heartbeat_task(args.repo, args.task_id)
            print(payload["lease_expires_at"])
        elif args.command == "wait":
            payload = wait_task_merged(args.repo, args.task_id, timeout=args.timeout)
            print(payload.get("sha") or "merged")
        elif args.command == "wait-any":
            payload = wait_task_any(args.task_id, timeout=args.timeout, repo=args.repo)
            print(payload.get("sha") or payload.get("status") or "merged")
        elif args.command == "guard":
            print(json.dumps(ensure_guard(args.repo, args.branch), sort_keys=True))
        elif args.command == "authorize-private-bootstrap":
            try:
                payload = private_bootstrap.authorize(sys.modules[__name__], args.repo, args.task_id,
                    args.cutover_plan, args.expected_head, args.ci_run_id, args.ci_workflow)
            except Exception:
                raise ValueError("private bootstrap authorization failed") from None
            print(json.dumps(payload, sort_keys=True))
        elif args.command == "revoke-private-bootstrap":
            with RepoLock(_repo_slug(args.repo)):
                private_bootstrap.authorization_path(_task_record(args.repo, args.task_id)).unlink(missing_ok=True)
            print('{"status": "revoked"}')
        elif args.command == "archive-worktree":
            from repo_gc import archive_reviewed_worktree
            print(json.dumps(archive_reviewed_worktree(args.repo,args.review_file),sort_keys=True))
        elif args.command == "process":
            print(json.dumps({"status": "disabled", "reason": "PR queue retired; use local finish"}, sort_keys=True))
            return 2
        return 0
    except Exception as exc:
        print(f"repo-task: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
