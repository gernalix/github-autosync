# github-autosync

Dedicated Fedora-side synchronizer for a fixed allowlist of repositories owned by `gernalix`.

## Start here

- [Read-only drift and watchdog audit](docs/AUDIT_MODE.md) for a check that
  cannot sync or repair. The optional timer cutover has not been applied.
- [Finish your own task](#parallel-chatgptcodex-work) for isolated worktrees,
  local tests and deliberate finalization.
- [Manual reconcile](#one-command-global-reconcile) only for authorized
  broad reconciliation.

## Managed repositories

The service manages **only** these repositories:

- `gernalix/vm_oracle`
- `gernalix/MegaVault`
- `gernalix/fedora-system-monitor`
- `gernalix/github-autosync`
- `gernalix/workflowy-importer`
- `gernalix/codex-usage-monitor`
- `gernalix/fedora-t7-backup`
- `gernalix/amici_fb`
- `gernalix/salute`
- `gernalix/oracle-uptime-kuma`
- `gernalix/workflowy-import`

The periodic mutation allowlist is separate from broader manual discovery. The [inactive-source exclusions](docs/AUDIT_MODE.md) apply even to manual reconcile and existing local checkouts.

## One-command global reconcile

Install the global command once:

```bash
cd ~/projects/github-autosync
python3 install_global_command.py
```

Then reconcile everything relevant with one command:

```bash
github-reconcile
```

This forces a fresh network reconciliation instead of relying on the normal fingerprint fast path. It covers every non-archived GitHub repository already represented by an active MegaVault worktree, already present under `~/projects/<repo>`, or included in the normal autosync allowlist. Exact inactive-source exclusions and separate-writer rules still apply.

Canonical branches are protected by one local writer per repository.
Each task works in a separate Git worktree and publishes its task branch as a
durable checkpoint. When local checks pass, `repo-task finish` integrates the
result directly through ordinary Git commands on Fedora. It does not create
pull requests, wait for GitHub Actions or use a separate integration queue.
The old `repo-integrator.timer` is retired and disabled.

A failed test, merge conflict or concurrent remote change leaves the task
branch and its worktree intact. GitHub is a Git remote, not an executor.
Existing PRs must be transferred individually with verified source commits;
none is silently closed or deleted.

## Parallel ChatGPT/Codex work

Create an isolated task worktree:

```bash
repo-task start --repo ~/projects/PersonalHub --task-id local-change --actor codex
```

Edit and test in that worktree. To finish, pass the commands that must succeed
on the **combined candidate** (not merely on the source branch):

```bash
repo-task finish --repo ~/projects/PersonalHub --task-id local-change \
  --test-command '["python3","-m","unittest","discover","-s","tests","-q"]'
```

Repeat `--test-command` to require several independent validations. The tool
checkpoints and pushes the task branch first; a missing/failed check returns
BLOCKED, not a successful merge. If the canonical checkout contains unrelated
work or has a Git operation in progress, the task checkpoint is still published
and verified; only integration is blocked. Resume the same task ID after its
owner has resolved the canonical checkout, without touching peer worktrees.
A no-change task finishes without empty
commits or PRs. It uses a Git lock and an exact authorized canonical update,
followed by a normal push and remote SHA readback.

Repositories whose canonical branch is intentionally owned by a dedicated local service are excluded from the generic writer. Currently `gernalix/activity-watch-data` is owned by `activity-watch-uploader`, and `gernalix/codex-usage` is owned by the Fedora `codex-usage-publisher`: `github-reconcile` removes only its own generic reference hook (restoring any pre-existing hook) and leaves those checkouts untouched. This prevents the autosync writer from racing or blocking the service that is authoritative for each data repository.

These publisher repositories also stay outside the fallback worktree audit when scoped GitHub discovery omits them. `gernalix/PersonalHub` uses its explicit local workflow and is excluded from both periodic sync and `github-reconcile`.

The scheduled and manual writers try the existing `repo-task` lock for one
checkout at a time. For MegaVault they also try the lock shared by the
canonical updater and database writers. If another writer owns either lock,
the affected checkout is reported as `writer_busy`, its previous fingerprint
and deployment receipt are preserved, and other repositories can continue.
A busy MegaVault destination defers new registrations too. Locks cover the
local audit, reconciliation and runtime deployment. They are released before
any independent registration task acquires its own lock. The hourly calendar
avoids typical inventory windows. The locks handle changes in timing.

Optional forms:

```bash
github-reconcile --dry-run
```

Historical private-bootstrap procedures previously depended on GitHub
Actions checks and PRs. They are **retired**, not executable as the current
workflow. No Actions runner or GitHub PR integrator may be re-enabled.

### Project backlog and integration

Project GitHub Issues (or the project's Git backlog) own pending work. Local
task-state is created only when a task starts. C3 is a frozen archive: the
local finish command does not mutate its lifecycle or start C3 workers.
`start-roadmap` rejects permanently; use ordinary `repo-task start`.

## Responsibilities

- start one paginated GitHub repository listing per ordinary run and immediately filter it to the managed allowlist;
- persist a compact fingerprint only for managed repositories in `/home/daniele/.local/state/codex-github-autosync/repo-state.json`;
- clone a missing managed repository into its MegaVault canonical worktree when one is registered, otherwise under `/home/daniele/projects/<repo>`;
- fetch/update a managed repository when its GitHub metadata fingerprint changes;
- perform a lightweight **local-only audit** even when the remote fingerprint is unchanged, so dirty worktrees and local commits are not hidden by the remote fast path;
- protect canonical branches with a local reference guard and integrate isolated branches on Fedora only after local tests;
- recover a rejected clean push with one evidence-producing fetch, then retry or rebase-and-push only when the new relation makes that safe;
- append every successful automatic repository mutation (`clone`, fast-forward `pull`, `push`) to a durable JSONL activity ledger;
- skip network reconciliation for unchanged, clean, synchronized repositories;
- never stash, hard-reset, force-pull or force-push user work; unresolved semantic conflicts remain deferred for review;
- register genuinely new managed repositories in MegaVault when its worktree is clean and synchronized;
- expose truthful machine-readable states: `ok`, `partial`, `deferred`, `error`, or `locked`;
- deploy an allowlisted local runtime only when its deployed inputs change and retry failures on later runs;
- report health only through the existing Uptime Kuma Push monitor; this service sends no Telegram notifications;
- run hourly at `*:42:55` from the existing persistent user timer.

The periodic path no longer uses `ghorg --fetch-all`. `ghorg` can still be used manually for bootstrap/recovery, but it is not part of the steady-state timer.

### Runtime deployment after sync

The SHA in `runtime-deploy-state.json` records the last successful deployment.
The first installation still runs the allowlisted command. Later Workflowy
runs compare that SHA directly with the checked-out HEAD using local Git
objects. Changes to `src/workflowy_importer/`, `deploy_runtime.py`, installed
service, timer or path units under `deploy/systemd/`, build requirements,
dependencies or entry points trigger deployment. Deletions and renames count.
Documentation, tests, example files and version metadata alone leave the
running bridge and receipt intact. The summary counts these decisions as
`runtime_unchanged`. Missing comparison evidence blocks deployment. A later
documentation commit cannot conceal a previously failed runtime update.

Current deploy contracts:

- `gernalix/workflowy-importer` → `python3 deploy_runtime.py`; personal Workflowy bridge only. No roadmap sync or C3 control units are installed or started.
- Chrome Codex Switcher deployment is retired; autosync no longer invokes its installer.
- PersonalHub consolidation deployment is retired. Synchronization must not reinstall or launch its former watcher; Android delivery remains an explicit project operation.

A deploy failure is surfaced as `runtime_deploy_failed` and does not advance the deploy-state SHA. The ordinary repository fingerprint may still advance because Git synchronization itself succeeded; the next timer run therefore retries only the deployment step.

## Change detection and local audit

The scheduled job reads the repository list over REST. An access denial
or rate limit stops scheduled discovery immediately. Other failure classes
can fall back to GraphQL.
When both reads fail with a temporary transport error, the job waits five seconds and tries
one final REST read for at most 20 seconds within the original four-minute discovery budget.
Invalid replies never trigger the third attempt. A failed discovery
keeps exit code 75 and records only fixed diagnostic labels in the service log. Sync begins
only after a successful read. The forced manual path keeps its original two reads.

The fallback uses

```bash
gh repo list gernalix --limit 1000 --json name,url,defaultBranchRef,pushedAt,isArchived
```

The result is filtered immediately to the allowlist. The fingerprint uses remote URL, default branch, `pushedAt`, and archived state.

For changed metadata the periodic path counts its branch checks in
`ref_probes`. It can skip a redundant fetch only when the exact branch
advertised by the current `ls-remote`, HEAD and the configured tracking
commit all agree. See `matching_fetches_skipped` for the count. Missing
or different refs keep the normal fetch and recovery checks. A forced
manual reconciliation retains full fetches. No proof is cached for another
consumer. Fedora External Updater independently checks the published branch
at library update time. The MegaVault inventory runs against separate mirrors.

If a managed repository's fingerprint changed, that repository enters the network Git reconciliation path. If the fingerprint is unchanged, `github-autosync` still checks the selected local worktree without fetching: origin, branch/upstream, dirty state, and the already-known ahead/behind relation are inspected. This catches local-only changes such as commits created by Codex. A clean ahead-only checkout can therefore be pushed even though GitHub's `pushedAt` has not changed yet.

An unchanged, clean, synchronized checkout is counted as `audited_unchanged` and then `skipped_unchanged`: it avoids `git fetch`/pull while remaining visible to the local safety audit.

`codex-roadmap` is now excluded from generic reconcile. Its historical guarded recovery code remains source only; it is not periodic maintenance.

## Git safety policy

For a managed repository selected as remotely changed:

- **missing**: clone it directly into the canonical MegaVault worktree when known, otherwise `/home/daniele/projects/<repo>`;
- **clean + behind only**: fetch that repository and fast-forward with `git merge --ff-only @{u}`;
- **clean + ahead only**: normal `git push`, never `--force`; if that push loses a remote race, fetch once, inspect the new relation, and perform at most one evidence-based recovery attempt;
- **clean + push-race divergence**: rebase onto the freshly fetched upstream and retry once; on any rebase conflict, abort the rebase and defer instead of guessing;
- **clean + synced**: no mutation;
- **dirty non-roadmap**, **pre-existing divergence**, **detached**, **no upstream**, **wrong origin**, or failed relation check: no destructive recovery; report it as deferred/error as appropriate.

When a branch has no upstream, normal execution fetches that repository once, checks for `origin/<local-branch>`, configures the matching upstream when available, and reuses that fetch instead of immediately fetching again. The old `--dry-run` can still contact GitHub; its fallback worktree inspection may repair a missing upstream. Use [audit mode](docs/AUDIT_MODE.md) for a non-mutating check.

For an unchanged remote fingerprint, the lightweight audit does not fetch every repository. It may safely push a clean ahead-only checkout against the already-known upstream ref; Git still rejects a non-fast-forward remote race.

## Status semantics

The final JSON distinguishes outcomes explicitly:

- `status=ok`: all expected phases completed and there are no unresolved issues;
- `status=partial`: useful work completed, but at least one repository/MegaVault action was deferred;
- `status=deferred`: nothing needed could be safely completed because expected conditions were deferred;
- `status=error`: a real operational failure; exit code is non-zero;
- `status=locked`: another autosync run owns the lock; exit code remains zero.

Useful counters include `audited_unchanged`, `skipped_unchanged`, `auto_pushed`, `updated`, `pushed`, `cloned`, and `deferred`.

Expected MegaVault conditions such as `deferred_dirty` and `deferred_not_synced` therefore never appear as a false `ok`, while remaining exit-code 0 so the timer does not treat a safe defer as a service crash.

## Activity audit log

Successful automatic mutations are written outside every Git worktree to avoid recursive self-commits:

```text
/home/daniele/.local/state/codex-github-autosync/activity.jsonl
```

Each JSONL row records the UTC timestamp, action, repository, branch, project ID when known, worktree, and a short detail. The ledger currently records `clone`, fast-forward `pull`, and `push`. Read-only audits, no-op checks, and fetches that do not change the checkout are intentionally not logged as mutations.


### Private Git mirror

The local ledger is also mirrored to the dedicated private repository `gernalix/github-autosync-data`. It is deliberately **not** part of `ALLOWED_REPOSITORIES`: its own infrastructure push must not generate another autosync event and recursively feed itself.

The service-owned checkout lives at:

```text
/home/daniele/.local/state/codex-github-autosync/github-autosync-data
```

Events are stored as daily JSONL files:

```text
activity/YYYY/MM/YYYY-MM-DD.jsonl
```

Each event has `schema_version=1` and a unique `event_id`. Legacy local rows without an ID receive a deterministic synthetic ID during export. One timer execution creates at most one data commit/push, even if it produced multiple events or touched multiple daily files.

Mirror progress is persisted in:

```text
/home/daniele/.local/state/codex-github-autosync/activity-data-state.json
```

The cursor advances only after the remote push is verified. A crash after commit, after push, or before cursor persistence is therefore recoverable without duplicate rows: an ahead-only data checkout is pushed on the next run and already-exported `event_id` values are de-duplicated before the cursor advances.

The local ledger remains the immediate recovery source; the private repository is the durable, remotely accessible history. Use `--no-data-mirror` only for tests or manual diagnostics.

## Runtime

Canonical Fedora checkout:

```text
/home/daniele/projects/github-autosync
```

User units:

```text
github-autosync.service
github-autosync.timer
github-autosync-watchdog.service
github-autosync-watchdog.timer
```

Install or update the global command and user timer with `python3 install_systemd.py`.
The hourly calendar timer has `Persistent=true`. Systemd coalesces ticks while
the oneshot service is already running. A process lock also excludes manual runs.
The timer deliberately executes the lightweight fingerprint/audit `run` path, not
the forced `reconcile-all` path, so routine heartbeats do not require a full network
reconciliation of every repository. The Fedora System Monitor now owns the Uptime Kuma heartbeat for this timer.
Autosync does not send its own Kuma heartbeat or require a Push URL. Inspect the
Monitor's separate result/freshness evidence for delivery and service health; a
source check or completed repository reconciliation is not proof of a delivered
heartbeat. Repository findings remain visible in the synchronizer's own structured
result rather than being reported as a second health transport.

### Local recovery and hourly rollout

The independent watchdog checks the four managed files and reads the user
manager once, five minutes after the previous check completes. It uses local
sockets only. A healthy check has empty `actions`, with no Git, network,
installer, service start or manager reload. Before repairing a fault it
requires a clean canonical checkout matching the cached upstream. A mask,
ambiguous state or uncertain checkout blocks repairs. The watchdog and
installer share the same local lock. The ordinary bootstrap uses the same
file comparison and only requests a scoped refresh on drift.

Missing or stale managed files are restored selectively. The watchdog reloads
the manager after this repair or when an installed definition is still missing
from the manager, with a pending reload only on missing units. For loaded units,
`NeedDaemonReload=yes` alone can mean that another writer has staged a
drop-in. A healthy check reports `reload-pending` and leaves activation to
that writer. A simultaneous fault that requires a start or restart is reported
as blocked until the writer reloads. The next local check resumes recovery.
A disabled or stopped primary timer can be restored and verified. A timer
missing its next tick is rearmed.
An abnormal process termination or a missed run older than 69 minutes may
cause one nonblocking start after a second state check. Attempts are limited
to one per hour and suppressed on an active or imminent run. An exit-code
failure, including an access denial, stays visible until the ordinary retry.
Opt-in audit mode remains read-only. See [cutover and restore](docs/AUDIT_MODE.md#optional-cutover-of-both-timers).

1. Before lengthening the interval, verify that Fedora System Monitor uses
   4,500 seconds for this job and still rejects failures. Keep its Kuma
   heartbeat cadence independent of the 3,600-second job interval.
2. Record the canonical revision, previous unit files, timer overrides and
   enablement. After local integration run `python3 install_systemd.py --units-only`
   in the canonical checkout. This refreshes changed files without reinstalling
   global commands or changing enablement. Only the exact historical five-minute
   override `github-autosync.timer.d/70-system-lightening.conf` is retired,
   retaining a sibling `.conf.before-hourly` copy. Other overrides remain intact.
3. Check the effective calendar, both enabled timers, the next scheduled
   result, the watchdog actions, the monitor age and persisted Kuma samples.
   The ordinary target is 24 daily runs. Persistent catch-up, clock changes
   and confirmed fault recovery can change the observed count.
4. To roll back, integrate a reviewed inverse patch through `repo-task`,
   restore only the saved units and retired override after checking for
   concurrent changes, reload the manager once and verify both timers.
   Restore the previous freshness limit only after confirming the old
   schedule and a fresh success. Keep all task, credential and deployment state.

`github-reconcile` remains the manual forced `reconcile-all` command. It prints a
short Italian summary. `--json` emits the full machine-readable result; an unresolved
repository returns exit code 2 after the other repositories have been processed.

The canonical checkout is never a worker workspace. Agent changes belong in `repo-task` worktrees. Completed task branches are checked and integrated locally using the per-repository lock; unresolved conflicts remain as preserved task branches. C3 remains a frozen archive; no mutation writer is required.

## Verification

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v
python3 github_autosync.py audit
python3 runtime_watchdog.py --audit-only
systemctl --user status github-autosync.timer --no-pager
systemctl --user list-timers github-autosync.timer --all --no-pager
```

Regression coverage verifies that unchanged repositories are still locally audited, local ahead-only commits can reach the auto-push path, dirty unchanged worktrees are not silently skipped, a missing canonical worktree is cloned at the canonical path, dry-run upstream probing avoids fetch/mutation, upstream repair does not immediately duplicate its fetch, unmanaged repositories remain ignored, and the existing dirty/diverged safety rules remain intact.

## Project release number

Root `NV.txt` owns the project release number. Interactive CLI invocations show
its NV before human output; `--json`, redirected output and services retain their
output contract. Missing or inconsistent source shows `NV unavailable`. Ordinary
commits retain NV; deliberate releases increment once and reconcile the integrated
SHA with MegaVault. Initial adoption preserves the existing registry version 1.

### Reviewed worktree preservation

`repo-task archive-worktree --repo PATH --review-file REVIEW.json` handles an
explicitly reviewed inactive checkout. The input binds its HEAD, canonical SHA,
index and complete file fingerprint, disposition, replacement commit and actual
chat UUID. The owner verifies a private full Git bundle, index/working patches
and a compressed archive of all working files (including ignored artifacts),
then moves the complete original directory into the private preservation folder.
Only its missing Git registration is removed; data files are retained. Stale
reviews, changed files/index, live owner states, locks and C3 roadmap ownership
fail closed. Archival receipts are recovery evidence, not a lifecycle registry.
Numeric task IDs alone no longer identify C3: only positive modern merged-PR or
explicit supersession evidence permits terminal collection; actual C3 markers
remain protected.

The MegaVault finalizer has a scoped alternative for ordinary, locally
integrated ChatGPT Web tasks: the owner accepts the exact registered task ID
instead of a Codex chat UUID. This requires a live scope guard, an unambiguous
`chatgpt-web` owner with positive local integration evidence, unchanged
source SHA and verified canonical ancestry. It archives only that task's
clean checkout and validates its preservation receipt before collecting its
refs; a ref-only remainder is preserved as a verified bundle. It cannot use
this provenance for unrelated, active, superseded, PR-based or retired C2/C3
work. The explicit chat-UUID review contract is unchanged.

An explicit MegaVault review can preserve an integrated, clean Git checkout
inside a retired C2 directory. It additionally binds `retirement_sha256` to the
existing retirement marker, verifies its execution units are inactive both before
preservation and before moving the original, and requires the live project scope
guard. Unpublished local changes must be integrated first. This exception never
opens or updates historical C3 databases, never starts retired services and does
not enable periodic legacy garbage collection. Full original files and Git
history remain in private preservation; the retired checkout registration alone
is removed.

A retired source whose registration points to a separate self-contained clone
requires explicit `independent_git_fingerprint` and `independent_registered_head`
values. The explicit retired-source namespaces include the historical task-state,
C2 document, alert and two standalone probe checkouts. Every such checkout still
requires the Codex Roadmap project scope, cutoff, inactive runtime and exact review;
current task owners remain protected even inside an old directory.
A stale registration can differ from the clone HEAD only when its exact
commit is also preserved among the clone refs; both are checked before the move.
The owner checks
its origin, registered HEAD, all refs, configuration fingerprint and historical
cutoff, rejects alternate object storage and partial clones, and verifies an
all-refs bundle before preserving the entire original `.git` directory. The
fingerprint is checked again before moving the source; normal identity mismatch
protection remains in place for every other checkout.

A merged task's rebased original tip can be collected only after reviewed
`patch-equivalent` archival: GC checks the exact receipt/review, preserved
original directory, verified bundle and current `git cherry` result. A remote
tip may be that same original or the record's exact integrated head with proven
ancestry. Recreated worktrees, changed tips or missing recovery evidence remain
blocked. Archived originals and bundles are never deleted by terminal GC. A later local
tip may also be collected after its exact source is privately preserved and
integrated independently. The remote must still match the task's original
integrated receipt and be an ancestor of current main; any unexpected remote
tip remains blocked. This never changes a task's terminal disposition.

For a merged Codex Desktop checkout previously archived from
`~/.codex/worktrees/<session>/<repo>`, scoped terminal cleanup with a chat UUID
can collect only its task refs. The task must prove a local fast-forward to
`main` at the exact recorded tip. The original directory, review, receipt and
verified bundle must still be in private preservation. A ref-only bundle is
insufficient. The owner rechecks the live canonical tip, branch, worktree
registrations and absence of the original path before each deletion. It never
removes a Desktop checkout. Periodic collection cannot use this path.

The older Codex writer layout under `~/.codex/worktrees/<repository>/<task>`
requires the same scoped review and private archive. The owner additionally
checks the exact repository and task directory names, Codex actor UUID,
isolated task record, candidate SHA and successful local test receipts. The
recorded `main` or `master` must match the canonical branch. Before deleting
each ref the owner checks the live default branch name and SHA together.
A changed default, even at the same commit, preserves the remaining refs.

The Python single-writer APIs used by MegaVault purification accept an optional
`scope_guard` callback on task start/finish, terminal cleanup and reviewed
worktree archival. They invoke it inside the existing repository lock before
mutating Git or task data; GC also rechecks immediately before deletion.
MegaVault owns the callback's live registry/root/origin authorization. The
callback is not a new allowlist, executor or lifecycle owner. Existing callers
without this callback retain their own authorization contract.

Historical PR failure fingerprints remain readable but are no longer consumed by an automatic PR integrator. Current local tests and canonical Git refs determine the result.


### GitHub credentials from 1Password

The synchronizer and the task writer run GitHub CLI through the Fedora user
reader `~/.local/bin/op-credential`. Each call requests only `GITHUB_TOKEN`
from `FEDORA_GITHUB_ENV` as `GH_TOKEN` for `/usr/bin/gh`. The reader owns
protected reuse and refresh. Neither the worker nor its repository stores
a copy. The scoped environment removes inherited tokens, session variables
and debug flags. CLI calls target github.com and its API. An access error
ends the listing without a second provider or a transport retry.

For a service with a dedicated profile, use its assigned reference as
`OP_GITHUB_REFERENCE`. Use the same reference for CLI, private bootstrap and
regular HTTPS. For the default profile, review the unit configuration from
the canonical checkout without requesting a credential.

```bash
python3 -B -c 'from github_credentials import service_git_dropin; print(service_git_dropin(), end="")'
```

`service_git_dropin(reference)` renders a service-local drop-in. Install it
as `90-1password-git.conf` only after verifying the reader on the target.
Preserve scheduling and resource overrides, and any consumer-specific
request filters. The unit installer leaves these drop-ins in place.
`git_credential_helper(reference)` returns only the helper for callers with
their own configuration. Git passes requests over its private
[credential protocol](https://git-scm.com/docs/gitcredentials#_custom_helpers).
Only `get` for HTTPS on github.com invokes the reader. The helper discards
`store` and `erase` locally. A rejected or failed lookup returns `quit=true`.
Interactive prompts are disabled. User Git configuration, SSH, personal CLI
commands, allowlists and integration protections retain their own policies.

Before switching, preserve each previous drop-in outside the active suffix.
Keep both services idle during replacement and coordinate one user manager
reload. Verify the parsed settings without printing credentials, the next
ordinary sync, its local watchdog and the freshness monitor. Keep the retired
integrator inactive. To recover, restore the matching reviewed source and
drop-ins together only if their reader still works. Otherwise leave the
operation blocked and repair the assigned reader. Never activate a fallback,
manually replay a sync just for testing or expose a token in logs.

### Explicit retired Codex Roadmap source preservation

Automatic legacy GC remains frozen. An explicit `superseded` archival review
with the exact retirement-marker hash can preserve the retired project-51
sources without claiming they were merged or changing historical task records.
The owner verifies the canonical C2/C3 retirement declaration, all marker units
and C3 inactivity, historical checkout/owner identity, and no process using the
source. Unintegrated sources newer than the completed 2026-10-05 retirement
package are rejected. Complete original directories, index/working patches,
verified archives and Git bundles remain private and recoverable. Marker,
unit and process checks repeat immediately before moving the original.
The same explicit verifier is available to reviewed exact-ref retirement;
ordinary active owners, open PRs and unexpected ref updates remain protected.


A reviewed closed-source retirement can recognize a later local history only
when the provider still reports the exact original head recorded by the task,
both original and local commits are independently integrated in current main,
and their complete source trees are identical. The receipt records both heads;
it preserves the CLOSED/superseded outcome and never fabricates a merged PR.

## Procedura per agenti

1. **Prepara.** Apri `AGENTS.md` e `project-capsule.yaml` nella radice; verifica con `git status --short --branch` e `git rev-parse HEAD` quale sorgente stai leggendo.
2. **Esegui.** Risolvi repository e ramo canonico nell'allowlist del writer. Usa un piano Git in sola lettura per distinguere disallineamento, lavoro attivo e storico integrato. Per la raccolta richiedi commit esatto, prova di integrazione e ricevuta di preservazione quando prevista. Verifica SHA del remoto, checkout e proprietario dopo l'operazione.
3. **Valida.** Per una modifica esegui `mv-workflow plan --base origin/<ramo-canonico>` e `mv-workflow check --mapped --base origin/<ramo-canonico>` da quel worktree. Sostituisci `<ramo-canonico>` con il ramo indicato dal progetto. Se il piano segnala un percorso senza verifica, esegui il controllo pertinente definito nella capsula e registra il motivo della scelta. Per una regressione generale usa `mv-workflow check --select test_full`.
4. **Registra.** Registra SHA, comando, exit code e prova osservata. Usa `PASS_LOCAL` per i controlli riusciti su Fedora. Riporta a parte il riscontro operativo eventualmente richiesto e il punto esatto da cui riprendere in caso di blocco.
