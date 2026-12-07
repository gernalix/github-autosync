# Repository entrypoint

Read `project-capsule.yaml` for repository identity, scope, verification commands, runtime components, and safety boundaries. The detailed operating contract is in `README.md`.

## Core boundaries

- `github-autosync` synchronizes only its explicit managed repository allowlist. Do not expand it implicitly. Manual reconcile cannot override the [inactive-source exclusions](docs/AUDIT_MODE.md).
- Keep canonical branches protected. Use isolated `task/*` worktrees and `repo-task` for repository changes; `repo-task finish` verifies and integrates the candidate locally on Fedora.
- C3 is a frozen archive; ordinary project Git operations have no C3 lifecycle dependency. Preserve its historical database and worktrees.
- Preserve user work and external state. Do not stash, reset, force-pull, or force-push.
- Treat systemd installation, deployment, and forced network reconciliation as operational actions; use the documented commands only when explicitly required.
