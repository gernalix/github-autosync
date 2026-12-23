"""Pure repository allowlist, identity and fingerprinting policy.

Intentionally independent of subprocess, filesystem and autosync orchestration.
"""

from __future__ import annotations

import json
from typing import Any

import repo_single_writer


INDEPENDENT_CANONICAL_WRITER_REPOSITORIES = (
    repo_single_writer.INDEPENDENT_CANONICAL_WRITER_REPOSITORIES
)
LOCAL_ONLY_REMOTE = "https://github.com/gernalix/personalhub"


ALLOWED_REPOSITORIES = frozenset(
    {
        "gernalix/vm_oracle",
        "gernalix/MegaVault",
        "gernalix/fedora-system-monitor",
        "gernalix/github-autosync",
        "gernalix/workflowy-importer",
        "gernalix/codex-usage-monitor",
        "gernalix/fedora-t7-backup",
        "gernalix/amici_fb",
        "gernalix/salute",
        "gernalix/oracle-uptime-kuma",
        "gernalix/workflowy-import",
    }
)


# Registry slug chatgpt-rdc-supervisor (R0106) uses chatgpt-browser-support-clean.
# Exact GitHub owner/repository identities, not slugs, substrings or local paths.
INACTIVE_AUTOSYNC_REMOTES = frozenset({
    # Frozen data checkouts must stay outside manual reconciliation too.
    "https://github.com/gernalix/github-autosync-data",
    "https://github.com/gernalix/fedora-context-data",
    "https://github.com/gernalix/chrome-codex-switcher",
    "https://github.com/gernalix/codex-roadmap",
    "https://github.com/gernalix/datasette5",
    "https://github.com/gernalix/chatgpt-browser-support-clean",
})


def is_inactive_autosync_remote(url: str) -> bool:
    return normalize_remote(url) in INACTIVE_AUTOSYNC_REMOTES


def allowed_repo_key(owner: str, name: str) -> str:
    return f"{owner}/{name}"


def is_allowed_repo(owner: str, name: str) -> bool:
    return allowed_repo_key(owner, name) in ALLOWED_REPOSITORIES


def is_independent_canonical_writer_repo(owner: str, name: str) -> bool:
    key = allowed_repo_key(owner, name).lower()
    return any(key == repo.lower() for repo in INDEPENDENT_CANONICAL_WRITER_REPOSITORIES)


def is_local_only_remote(url: str) -> bool:
    return normalize_remote(url) == LOCAL_ONLY_REMOTE


def has_separate_writer(url: str) -> bool:
    normalized = normalize_remote(url)
    return normalized == LOCAL_ONLY_REMOTE or any(
        normalized == f"https://github.com/{repo.lower()}"
        for repo in INDEPENDENT_CANONICAL_WRITER_REPOSITORIES
    )


def github_remote_key(url: str) -> str | None:
    normalized = normalize_remote(url)
    prefix = "https://github.com/"
    if not normalized.startswith(prefix):
        return None
    parts = normalized.removeprefix(prefix).split("/")
    if len(parts) != 2:
        return None
    for allowed in ALLOWED_REPOSITORIES:
        owner, name = allowed.split("/", 1)
        if parts[0].lower() == owner.lower() and parts[1].lower() == name.lower():
            return allowed
    return None


def filter_allowed_repos(owner: str, repos: list[dict[str, str]]) -> list[dict[str, str]]:
    return [repo for repo in repos if is_allowed_repo(owner, repo["name"])]


def filter_allowed_inventory(inventory: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [entry for entry in inventory if github_remote_key(str(entry["remote_url"])) in ALLOWED_REPOSITORIES]


def repo_fingerprint(repo: dict[str, str]) -> str:
    return json.dumps(
        {
            "url": normalize_remote(repo["url"]),
            "default_branch": repo.get("default_branch") or "UNKNOWN",
            "pushed_at": repo.get("pushed_at") or "UNKNOWN",
            "archived": repo.get("archived") or "0",
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def normalize_remote(url: str) -> str:
    text = url.strip()
    if text.startswith("git@github.com:"):
        text = "https://github.com/" + text.removeprefix("git@github.com:")
    elif text.startswith("ssh://git@github.com/"):
        text = "https://github.com/" + text.removeprefix("ssh://git@github.com/")
    return text.rstrip("/").lower().removesuffix(".git")
