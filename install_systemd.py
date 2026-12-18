#!/usr/bin/env python3
"""Install the existing user service as the sole periodic reconciler."""
from __future__ import annotations

import argparse
import getpass
import subprocess

import install_global_command
import systemd_runtime


def checked(*args: str) -> None:
    subprocess.run(args, check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--units-only", action="store_true", help="Refresh changed files without enabling or starting units")
    args = parser.parse_args()
    with systemd_runtime.WatchdogLock():
        changed = systemd_runtime.refresh()
        if changed:
            checked("systemctl", "--user", "daemon-reload")
    if args.units_only:
        print(f"Changed managed files: {len(changed)}")
        return 0
    install_global_command.main()
    for legacy in ("codex-github-autosync.timer",):
        subprocess.run(["systemctl", "--user", "disable", "--now", legacy],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    checked("systemctl", "--user", "enable", "--now", "github-autosync.timer")
    # Explicit installation must leave the retired PR integrator disabled.
    subprocess.run(["systemctl", "--user", "disable", "--now", "repo-integrator.timer"],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    checked("systemctl", "--user", "enable", "--now", "github-autosync-watchdog.timer")
    # Fedora permits an ordinary user to enable their own lingering when logind
    # policy allows it; leave the installed timer intact if policy rejects it.
    linger = subprocess.run(["loginctl", "enable-linger", getpass.getuser()],
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    print("github-autosync.timer + watchdog active; PR integrator disabled; linger " + ("enabled" if linger.returncode == 0 else "requires administrator"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
