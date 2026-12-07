# Audit-only autosync: scope, cutover and recovery

**Status: source candidate.** No installed units, worktrees, vault state,
service enablement or deployment schedules are changed by this patch.

## Choose a command

| Need | Use |
| --- | --- |
| Check locally cached Git drift | `python3 github_autosync.py audit` from the reviewed checkout. |
| Check the autosync checkout and main timer without repairing either | `python3 runtime_watchdog.py --audit-only` from the reviewed checkout. |
| Finish work you own | The existing `repo-task finish` and `mv-git-finalize --project SLUG` procedures. Neither depends on these timers. |
| Intentionally perform a broad reconcile | Existing `github-reconcile`, separately requested. It still mutates eligible repositories; `GITHUB_AUTOSYNC_MODE=audit github-reconcile` instead audits only the scoped managed inventory. |

Audit compares the exact origin in each local checkout and its cached tracking
branch. It reports dirty/ahead/behind, branch mismatch or missing evidence; it
does not fetch or prove current GitHub state. It does not recursively inspect
submodule worktrees. It skips source IDs with external writers.
An `attention` report is a successful observation, not an instruction to repair.
A malformed mode fails closed. Unlike the older simulation switch
`--dry-run`, the audit path does not enter discovery, install, lock/state
writes, registration, deploy, repair or activity mirror.

The following exact GitHub remotes are excluded from both periodic mutation and
manual `github-reconcile` selection, including local checkout discovery,
MegaVault fallback audits and deployment:

- `gernalix/chrome-codex-switcher`;
- `gernalix/codex-roadmap`;
- `gernalix/datasette5`;
- `gernalix/chatgpt-browser-support-clean`, the source remote for MegaVault
  slug `chatgpt-rdc-supervisor` (R0106).

This does not delete or archive any checkout or alter an installed legacy unit.
There is no flag that reactivates these remotes in generic reconcile.
Historical files remain available for explicit inspection. Any repair or
recovery of an excluded project requires a separately reviewed project-specific
operation, not a bypass of this exclusion.

## Optional cutover of both timers

Only under a separate operational authorization:

1. Record the current installed unit and drop-in versions, enabled/active states,
   current autosync SHA and installed Workflowy runtime baseline privately.
   Preserve existing overrides, repo fingerprints and deploy-state ledgers.
2. Pause **both** timers and wait for any active oneshots to exit normally.
   Review the source, then place the exact verified audit-capable revision at
   the existing canonical checkout via the authorized local integration flow.
3. Put the candidate [drop-in](../systemd/audit-candidate/90-audit-only.conf)
   at `~/.config/systemd/user/<unit>.d/90-audit-only.conf` for both
   `github-autosync.service` and `github-autosync-watchdog.service`.
   Inspect merged unit definitions and conflicts before `daemon-reload`.
   The drop-in keeps the existing ExecStart commands while selecting audit
   and removing write exceptions. It also restricts sockets to local Unix IPC.
4. Verify the effective setting for both units, then run each service once
   and require `mode=audit` from both. Confirm only local probes occurred and
   no installs, Git mutations, repairs or deploys were reported. On failure,
   keep timers paused; do not make unsupported claims about a successful cutover.
5. Restore only the timers that were active before the maintenance window and
   verify their next audit records. Check Fedora System Monitor's separate
   heartbeat and report parsing after the switch; audit exit zero alone does
   not attest a delivered heartbeat or fresh upstream data.

To reverse **the mode** on the audit-capable source, pause both timers, restore
or remove only the two new drop-ins, reload and verify the merged definitions,
then explicitly restore previously authorized mutation and timer states.
The inactive-source deny list remains present. Do not roll back to source that
ignores audit mode or lacks the deny list with either timer running.

## Keep the still-used deploy contract

As long as both services are in audit mode, neither runs a deploy. The only
eligible post-sync contract in this source is `workflowy-importer`.
It copies the reviewed `deploy/systemd/*.{service,timer,path}` definitions,
reloads the user manager, enables the bridge and restarts it. Its state is
independent from the Git fingerprint; never clear deploy state to force a run.
The former switcher `install.sh` contract is retired and must not be copied
into an executor or replacement timer.

For an explicitly authorized Workflowy update, the executor completes local
tests and normal Git finalization, then the runtime owner verifies the
canonical SHA and reviews the affected unit definitions. Record the previously
loaded source revision, unit definitions/overrides and enablement; verify the
private data/cache recovery path without copying secrets into Git. Run the
existing `python3 deploy_runtime.py` from that verified Workflowy checkout
only after approval. Verify the bridge health and the intended entrypoint
without running a live data mutation as a smoke test. Record deployed SHA
and evidence privately; don't manufacture an autosync deployment receipt.

If it fails, stop and inspect before retry. Restore the previous verified
runtime source and saved unit definitions/drop-ins using the Workflowy owner's
controlled rollback, reload the manager and restore the prior enablement
and running state. Do not reset user Git work, reenable obsolete timers,
restore an entire data directory, or overwrite new captures. Verify the
restored bridge separately. If switching audit mode back later, compare the
prior auto-deploy ledger against the actual installed Workflowy revision
first so a stale ledger cannot trigger a surprise redeployment.
