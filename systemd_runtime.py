"""Local unit file ownership, shared by installation and recovery."""
from __future__ import annotations

import fcntl
import os
from pathlib import Path
import tempfile

UNITS = ("github-autosync.service", "github-autosync.timer",
         "github-autosync-watchdog.service", "github-autosync-watchdog.timer")
SOURCE = Path(__file__).resolve().with_name("systemd")
TARGET = Path.home() / ".config/systemd/user"
LOCK = Path.home() / ".local/state/codex-github-autosync/runtime-watchdog.lock"
OLD_TIMER = Path("github-autosync.timer.d/70-system-lightening.conf")
OLD_CONTENT = b"[Timer]\nOnCalendar=\nOnCalendar=*-*-* *:0/5:00\n"


class WatchdogLock:
    def __init__(self, path: Path = LOCK):
        self.path = path

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = self.path.open("a", encoding="utf-8")
        try:
            fcntl.flock(self.handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BaseException:
            self.handle.close()
            raise
        return self

    def __exit__(self, *exc):
        self.handle.close()


def changes(target: Path = TARGET, source: Path = SOURCE) -> list[Path]:
    """Only retire the exact previous Fedora override. Leave other drop-ins alone."""
    plan = []
    for name in UNITS:
        src, dst = source / name, target / name
        if not src.is_file() or src.is_symlink() or dst.is_symlink():
            raise OSError("unsafe or missing managed unit")
        if not dst.is_file() or src.read_bytes() != dst.read_bytes():
            plan.append(Path(name))
    old = target / OLD_TIMER
    if not old.parent.is_symlink() and not old.is_symlink() and old.is_file() and old.read_bytes() == OLD_CONTENT:
        plan.append(OLD_TIMER)
    return plan


def refresh(target: Path = TARGET, source: Path = SOURCE) -> list[str]:
    """Atomically replace changed files only, while holding WatchdogLock."""
    plan = changes(target, source)
    if not plan:
        return []
    target.mkdir(parents=True, exist_ok=True)
    old = target / OLD_TIMER
    backup = old.with_suffix(".conf.before-hourly")
    if OLD_TIMER in plan and (backup.is_symlink() or (backup.exists() and backup.read_bytes() != OLD_CONTENT)):
        raise OSError("conflicting timer backup")
    for name in plan:
        dst = target / name
        if name == OLD_TIMER:
            if old.is_symlink() or old.read_bytes() != OLD_CONTENT:
                raise OSError("concurrent timer change")
            if not backup.exists():
                os.link(old, backup, follow_symlinks=False)
            if backup.read_bytes() != OLD_CONTENT:
                raise OSError("changed timer backup")
            old.unlink()
            continue
        with tempfile.NamedTemporaryFile(dir=target, delete=False) as handle:
            tmp = Path(handle.name)
            try:
                handle.write((source / name).read_bytes())
                handle.flush()
                os.fchmod(handle.fileno(), 0o644)
                os.fsync(handle.fileno())
                os.replace(tmp, dst)
            finally:
                tmp.unlink(missing_ok=True)
    return [str(n) for n in plan]
