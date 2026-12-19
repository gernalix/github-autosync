#!/usr/bin/env python3
"""Independent user-level recovery loop for github-autosync runtime."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import subprocess
import time
from typing import Any

import local_drift
import systemd_runtime
from systemd_runtime import WatchdogLock

REPO = Path.home() / "projects" / "github-autosync"
STATE_DIR = Path.home() / ".local" / "state" / "codex-github-autosync"
CANONICAL_BRANCH = "main"


def run(cmd: list[str], cwd: Path | None = None, *, timeout: int = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=cwd,
        text=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
        timeout=timeout,
    )


TIMER = "github-autosync.timer"
SERVICE = "github-autosync.service"
RECOVERY_WINDOW = 3600
# Leave nine minutes for the normal oneshot, and six for the next local check.
STALE_AFTER = 4140
FIELDS = ("Id,LoadState,UnitFileState,ActiveState,SubState,Result,Type,Triggers,"
          "ActiveEnterTimestamp,LastTriggerUSec,ExecMainExitTimestamp,"
          "NextElapseUSecRealtime,NeedDaemonReload")


def _manager(*args: str) -> str:
    result = run(["systemctl", "--user", *args], timeout=25)
    if result.returncode:
        raise RuntimeError("local-manager-failed")
    return result.stdout


def _snapshot() -> tuple[dict[str, str], dict[str, str]]:
    raw = _manager("show", "--timestamp=unix", "--property=" + FIELDS, TIMER, SERVICE)
    states = {}
    for block in raw.strip().split("\n\n"):
        unit = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        states[unit.get("Id")] = unit
    if set(states) != {TIMER, SERVICE}:
        raise RuntimeError("local-state-unavailable")
    return states[TIMER], states[SERVICE]


def _epoch(unit: dict[str, str], key: str) -> int:
    stamp = unit.get(key, "")
    if not stamp:
        return 0
    if not stamp.startswith("@") or not stamp[1:].isdigit():
        raise RuntimeError("invalid-local-timestamp")
    return int(stamp[1:])


def _require_checkout() -> None:
    # Only needed before a repair. No fetch, no network-capable Git helper.
    check = local_drift.inspect_checkout(
        REPO, "https://github.com/gernalix/github-autosync", CANONICAL_BRANCH,
    )
    if check.get("status") != "current":
        raise RuntimeError("checkout-not-current")


def _recover_service(reason: str, now: int, last_exit: int) -> str:
    marker = STATE_DIR / "last-local-recovery"
    if marker.is_file():
        last = marker.read_text(encoding="ascii").strip()
        if not last.isdigit():
            raise RuntimeError("invalid-recovery-marker")
        if now - int(last) < RECOVERY_WINDOW or (last_exit and int(last) >= last_exit):
            return "recovery-already-requested"
    _require_checkout()
    # Do not race a regular run or a fresh successful exit.
    timer, unit = _snapshot()
    if (any(v.get("NeedDaemonReload") != "no" for v in (timer, unit))
            or timer.get("ActiveState") != "active" or unit.get("ActiveState") not in {"inactive", "failed"}
            or _epoch(timer, "NextElapseUSecRealtime") - now < 120
            or _epoch(unit, "ExecMainExitTimestamp") != last_exit):
        return "state-changed"
    # Reserve the bounded attempt before enqueueing, including uncertain responses.
    tmp = marker.with_suffix(".tmp")
    tmp.write_text(str(now), encoding="ascii")
    tmp.replace(marker)
    _manager("start", "--no-block", SERVICE)
    return reason


def _local_check(actions: list[str]) -> str:
    plan = systemd_runtime.changes()
    if plan:
        _require_checkout()
        # Explicit masks are a stop request, never install over them.
        for unit in systemd_runtime.UNITS:
            if (systemd_runtime.TARGET / unit).is_symlink():
                raise RuntimeError("unit-link-or-mask")
        changed = systemd_runtime.refresh()
        if changed:
            actions.append("restore-units")
            _manager("daemon-reload")
            actions.append("reload")
    timer, service = _snapshot()
    # A previous repair may have restored a missing file just before exiting.
    # A staged drop-in alone also sets NeedDaemonReload. Its writer owns activation.
    states = {(v.get("LoadState"), v.get("NeedDaemonReload")) for v in (timer, service)}
    if ("reload" not in actions and ("not-found", "yes") in states
            and states <= {("loaded", "no"), ("not-found", "yes")}):
        _require_checkout()
        _manager("daemon-reload")
        actions.append("reload")
        timer, service = _snapshot()
    pending = any(v.get("NeedDaemonReload") == "yes" for v in (timer, service))
    if ((pending and "reload" in actions)
            or any(v.get("LoadState") != "loaded" or v.get("NeedDaemonReload") not in {"no", "yes"}
                   for v in (timer, service))
            or timer.get("Triggers") != SERVICE or service.get("Type") != "oneshot"):
        raise RuntimeError("unexpected-unit-definition")
    enabled = timer.get("UnitFileState")
    state = timer.get("ActiveState")
    if enabled not in {"enabled", "enabled-runtime", "disabled"}:
        raise RuntimeError("timer-not-repairable")
    if state in {"activating", "deactivating", "reloading"}:
        return "transition"
    if state not in {"active", "inactive", "failed"}:
        raise RuntimeError("unknown-timer-state")
    if enabled == "disabled" or state != "active":
        if pending:
            raise RuntimeError("timer-recovery-awaiting-reload")
        _require_checkout()
        if enabled == "disabled":
            _manager("enable", "--now", TIMER)
            actions.append("enable-timer")
        else:
            _manager("start", TIMER)
            actions.append("start-timer")
        timer, service = _snapshot()
        if timer.get("ActiveState") != "active" or timer.get("UnitFileState") not in {"enabled", "enabled-runtime"}:
            raise RuntimeError("timer-recovery-unconfirmed")
        # Persistent timers may already have enqueued a missed run.
        return "timer-restored"

    if service.get("ActiveState") in {"active", "activating", "deactivating", "reloading"}:
        return "already-running"
    if service.get("ActiveState") not in {"inactive", "failed"}:
        raise RuntimeError("unknown-service-state")
    now = int(time.time())
    due = _epoch(timer, "NextElapseUSecRealtime")
    if not due or due < now - 60:
        if pending:
            raise RuntimeError("timer-recovery-awaiting-reload")
        _require_checkout()
        _manager("restart", TIMER)
        actions.append("rearm-timer")
        timer, _ = _snapshot()
        if timer.get("ActiveState") != "active" or _epoch(timer, "NextElapseUSecRealtime") <= now:
            raise RuntimeError("timer-rearm-unconfirmed")
        return "timer-rearmed"
    if due - now < 120:
        return "regular-run-imminent"

    result = service.get("Result")
    last_exit = _epoch(service, "ExecMainExitTimestamp")
    if result in {"signal", "timeout", "core-dump", "oom-kill", "resources"}:
        reason = "recover-abnormal-termination"
    elif result != "success" or service.get("ActiveState") == "failed":
        # Exit-code includes access and quota failures. Keep their evidence
        # and let the next ordinary tick retry, without querying the provider.
        return "failed-awaiting-scheduled-retry"
    else:
        trigger = _epoch(timer, "LastTriggerUSec")
        reference = last_exit or _epoch(timer, "ActiveEnterTimestamp")
        if not reference:
            raise RuntimeError("no-local-time-reference")
        if now - reference <= STALE_AFTER or (trigger and now - trigger < 600):
            return "reload-pending" if pending else "healthy"
        reason = "recover-missed-run"
    if pending:
        raise RuntimeError("service-recovery-awaiting-reload")
    outcome = _recover_service(reason, now, last_exit)
    if outcome == reason:
        actions.append("start-service")
    return outcome


def repair() -> dict[str, Any]:
    actions: list[str] = []
    try:
        reason = _local_check(actions)
        status = "ok"
    except RuntimeError as err:
        reason, status = str(err), "blocked"
    except (OSError, ValueError, subprocess.TimeoutExpired):
        reason, status = "local-check-failed", "blocked"
    return {"status": status, "reason": reason, "actions": actions,
            "install": {"status": "ok" if "restore-units" in actions else "skipped"},
            "kick": {"status": "ok" if "start-service" in actions else "skipped"}}


def audit() -> dict[str, Any]:
    checkout = local_drift.inspect_checkout(
        REPO, "https://github.com/gernalix/github-autosync", CANONICAL_BRANCH,
    )
    timer = {}
    for key, command in (("enabled", "is-enabled"), ("active", "is-active")):
        try:
            result = run(["systemctl", "--user", command, "github-autosync.timer"], timeout=30)
        except (OSError, subprocess.TimeoutExpired):
            timer[key] = "unknown"
            continue
        state = result.stdout.strip()
        timer[key] = state if state in {"enabled", "enabled-runtime", "disabled",
                                        "masked", "active", "inactive", "failed"} else "unknown"
    current = (checkout["status"] == "current" and timer.get("enabled") in
               {"enabled", "enabled-runtime"} and timer.get("active") == "active")
    return {"mode": "audit", "status": "current" if current else "attention",
            "checkout": checkout, "timer": timer, "freshness": "cached-local-refs", "mutation": False}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Repair github-autosync user runtime independently of the main timer.")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--repair", action="store_true")
    mode.add_argument("--audit-only", action="store_true")
    args = parser.parse_args(argv)
    try:
        audit_only = local_drift.audit_requested(args.audit_only)
    except ValueError as exc:
        parser.error(str(exc))
    if audit_only:
        print(json.dumps(audit(), sort_keys=True))
        return 0
    try:
        with WatchdogLock(STATE_DIR / "runtime-watchdog.lock"):
            result = repair()
    except BlockingIOError:
        result = {"status": "locked", "blockers": []}
    print(json.dumps(result, sort_keys=True))
    return 2 if result.get("status") == "blocked" else 0


if __name__ == "__main__":
    raise SystemExit(main())
