"""Local-only autosync event storage. The existing journal remains append-only."""
from __future__ import annotations

import argparse
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import sqlite3
import stat
import sys

from activity_journal import ACTIVITY_LOG_FILE, _normalize_activity_event
from autosync_errors import AutosyncError


DEFAULT_STATE = Path.home() / ".local/state/codex-github-autosync"
DEFAULT_STORAGE = Path.home() / ".local/share/github-autosync/archive"
DATABASE = "private-archive.sqlite"
SCHEMA = """
CREATE TABLE events (
    event_id TEXT PRIMARY KEY, timestamp TEXT NOT NULL, action TEXT NOT NULL,
    event_json TEXT NOT NULL
) WITHOUT ROWID;
CREATE INDEX by_timestamp ON events(timestamp);
CREATE TABLE journal (
    line INTEGER PRIMARY KEY, event_id TEXT NOT NULL REFERENCES events(event_id),
    original BLOB NOT NULL
);
CREATE TABLE history (
    partition TEXT PRIMARY KEY, payload BLOB NOT NULL, checksum BLOB NOT NULL
) WITHOUT ROWID;
PRAGMA application_id=1195463473;
PRAGMA user_version=1;
"""


def storage(state: Path) -> Path:
    return DEFAULT_STORAGE if state == DEFAULT_STATE else state / "archive"


def guard(path, *, directory=False, create=False):
    if path != path.resolve() or any(os.path.lexists(p / ".git") for p in (path, *path.parents)):
        raise AutosyncError("activity_storage_path")
    if create:
        if directory:
            path.mkdir(mode=0o700, parents=True, exist_ok=True)
        else:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
    info = path.lstat()
    if (info.st_uid != os.getuid() or
            (directory and (not stat.S_ISDIR(info.st_mode) or stat.S_IMODE(info.st_mode) != 0o700)) or
            (not directory and (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1
                                or stat.S_IMODE(info.st_mode) != 0o600))):
        raise AutosyncError("activity_storage_permissions")


@contextmanager
def connect(state: Path, *, readonly=False):
    root = storage(state)
    guard(root, directory=True, create=not readonly)
    path = root / DATABASE
    initialize = not readonly and not os.path.lexists(path)
    guard(path, create=initialize)
    for suffix in ("-wal", "-shm", "-journal"):
        extra = Path(str(path) + suffix)
        if os.path.lexists(extra):
            guard(extra)
    mode = "ro" if readonly else "rw"
    with closing(sqlite3.connect(path.as_uri() + "?mode=" + mode, uri=True)) as db:
        db.execute("PRAGMA foreign_keys=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        if initialize:
            db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA + "COMMIT;")
        if db.execute("PRAGMA user_version").fetchone() != (1,) or \
                db.execute("PRAGMA application_id").fetchone() != (1195463473,):
            raise AutosyncError("activity_schema_unknown")
        yield db


def normalize(row, index):
    try:
        text = row.decode("utf-8").rstrip("\r\n")
        event = json.loads(text)
        if not isinstance(event, dict):
            raise ValueError
        event = _normalize_activity_event(event, line_number=index, raw_line=text)
        return (event["event_id"], event["timestamp"], event["action"],
                json.dumps(event, sort_keys=True, separators=(",", ":"), allow_nan=False))
    except (ValueError, KeyError, TypeError, OverflowError) as exc:
        raise AutosyncError("activity_data_invalid_event") from exc


def remember(db, event):
    saved = db.execute("SELECT event_json FROM events WHERE event_id=?", (event[0],)).fetchone()
    if saved is not None:
        if saved[0] != event[3]:
            raise AutosyncError("activity_event_conflict")
        return
    db.execute("INSERT INTO events VALUES (?,?,?,?)", event)


def rows(state):
    log = state / ACTIVITY_LOG_FILE
    guard(log)
    raw = log.read_bytes()
    if raw and not raw.endswith(b"\n"):
        raise AutosyncError("activity_data_partial_record")
    return raw.splitlines(keepends=True)


def sync(db, state):
    lines = rows(state)
    count = 0
    for number, content in db.execute("SELECT line,original FROM journal ORDER BY line"):
        if number != count or number >= len(lines) or lines[number] != content:
            raise AutosyncError("activity_log_prefix_changed")
        count += 1
    for index in range(count, len(lines)):
        event = normalize(lines[index], index)
        remember(db, event)
        db.execute("INSERT INTO journal VALUES (?,?,?)", (index, event[0], lines[index]))
    return len(lines) - count


def archive_activity(state: Path, *, enabled: bool) -> str:
    if not enabled:
        return "disabled"
    if not os.path.lexists(state / ACTIVITY_LOG_FILE):
        return "unchanged"
    try:
        with connect(state) as db, db:
            db.execute("BEGIN IMMEDIATE")
            added = sync(db, state)
            return f"archived:{added}" if added else "unchanged"
    except (OSError, sqlite3.Error) as exc:
        raise AutosyncError("activity_archive_failed") from exc


def partitions(checkout):
    base = checkout / "activity"
    if not base.is_dir() or base.resolve() != base:
        raise AutosyncError("activity_history_directory")
    for item in sorted(base.rglob("*")):
        mode = item.lstat().st_mode
        if stat.S_ISDIR(mode):
            continue
        name = item.relative_to(base).as_posix()
        if not stat.S_ISREG(mode) or not re.fullmatch(r"(\d{4})/(\d{2})/\1-\2-\d{2}\.jsonl", name):
            raise AutosyncError("activity_history_member")
        yield name, item.read_bytes()


def verify(db, state, checkout=None):
    if db.execute("PRAGMA integrity_check").fetchall() != [("ok",)] or \
            db.execute("PRAGMA foreign_key_check").fetchone():
        raise AutosyncError("activity_archive_integrity")
    journal = rows(state)
    current = db.execute("SELECT original FROM journal ORDER BY line")
    if [row[0] for row in current] != journal:
        raise AutosyncError("activity_journal_comparison")
    expected = {}
    for name, raw, digest in db.execute("SELECT * FROM history"):
        if hashlib.sha256(raw).digest() != digest:
            raise AutosyncError("activity_history_comparison")
        expected[name] = raw
    if checkout is not None and dict(partitions(checkout)) != expected:
        raise AutosyncError("activity_history_comparison")
    return db.execute("SELECT COUNT(*) FROM events").fetchone()[0]


def migrate(state: Path, checkout: Path):
    """Import earlier day files once. Never modify, clean, fetch or push the old checkout."""
    with connect(state) as db:
        backups = storage(state) / "backups"
        guard(backups, directory=True, create=True)
        backup = backups / "initial.sqlite"
        if os.path.lexists(backup):
            raise AutosyncError("activity_backup_exists")
        with db:
            db.execute("BEGIN IMMEDIATE")
            if db.execute("SELECT 1 FROM history").fetchone():
                raise AutosyncError("activity_history_exists")
            sync(db, state)
            for name, raw in partitions(checkout):
                db.execute("INSERT INTO history VALUES (?,?,?)", (name, raw, hashlib.sha256(raw).digest()))
                for index, row in enumerate(raw.splitlines()):
                    remember(db, normalize(row, index))
            if not db.execute("SELECT 1 FROM history").fetchone():
                raise AutosyncError("activity_empty_history")
            count = verify(db, state, checkout)
        guard(backup, create=True)
        with closing(sqlite3.connect(backup)) as copy:
            db.backup(copy)
            if verify(copy, state, checkout) != count:
                raise AutosyncError("activity_backup_comparison")
        return count


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, default=DEFAULT_STATE)
    command = parser.add_mutually_exclusive_group(required=True)
    command.add_argument("--import-history", type=Path)
    command.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    state = args.state_dir.expanduser().absolute()
    try:
        if args.import_history:
            count = migrate(state, args.import_history.expanduser().absolute())
        else:
            with connect(state, readonly=True) as db:
                count = verify(db, state)
        print(f"OK events={count}")
        return 0
    except (AutosyncError, OSError, sqlite3.Error, ValueError) as exc:
        print(f"ERROR category={type(exc).__name__}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
