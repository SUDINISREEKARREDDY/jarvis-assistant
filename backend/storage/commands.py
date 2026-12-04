"""Maintenance commands for ``python -m backend`` (design §4.6–§4.8, §5.5).

--check-db            read-only report (the database file is read through a descriptor and
                      checked in memory; nothing is created, written or chmod-ed)
--backup-db           consistent backup (takes the instance lock; never migrates)
--restore-backup PATH restore a backup (JARVIS must be stopped)
--recover-restore     finish or undo a restore that was interrupted
--init-new-db         create a new database although backups of an old one exist
--repair-incomplete   remove only unanswered final user messages, after a verified backup
                      (never migrates)
"""
from __future__ import annotations

import asyncio
import os
import sys
from typing import Callable, List, TextIO

from backend.config import Settings
from backend.storage import acl
from backend.storage import repositories as repo
from backend.storage.backup import (BACKUP_NAME_RE, PRE_RESTORE_RE, BackupError, existing_data_evidence,
                                    read_verified_file, recover_restore, restore_backup)
from backend.storage.database import Database
from backend.storage.files import (DataDir, StorageStartupError, inspect_name, inspect_stat, lock_is_held,
                                   name_stat)
from backend.storage.migrations import MIGRATIONS
from backend.storage.restore_marker import (MARKER_NAME, RECOVER_HINT, RESTORE_TEMP_RE,
                                            InterruptedRestoreError, marker_present)

Confirm = Callable[[str], bool]


def tty_confirm(word: str) -> Confirm:
    def ask(question: str) -> bool:
        if not sys.stdin.isatty():
            return False
        answer = input(f"{question}\nType '{word}' to continue: ")
        return answer.strip() == word
    return ask


def check_db(settings: Settings, out: TextIO) -> int:
    """0 = ok, 1 = problem, 4 = ACL present, 5 = ACL undetermined.

    Never changes anything: nothing is created, locked, written or chmod-ed."""
    out.write(f"database: {settings.db_path}\n")
    data = DataDir(settings.db_path)
    try:
        data.open_readonly()
        if data.fd is None:
            out.write("status: no database yet (no data folder yet)\nbackups: 0\n")
            return 0
        return _report(settings, data, out)
    except StorageStartupError as e:
        out.write(f"error: {e}\n")
        return 1
    except OSError as e:                                  # e.g. a folder without search permission
        out.write(f"error: the data folder can't be inspected ({type(e).__name__})\n")
        return 1
    finally:
        data.close()


def _report(settings: Settings, data: DataDir, out: TextIO) -> int:
    code = 0
    if lock_is_held(data.fd, data.db_name + ".lock"):
        out.write("note: JARVIS appears to be running; results may be unreliable\n")
    problems = inspect_stat(os.fstat(data.fd), "dir", "data directory")
    problems += inspect_name(data.fd, "backups", "dir", "data/backups")
    for name in data.db_file_names + (data.db_name + ".lock", MARKER_NAME):
        problems += inspect_name(data.fd, name, "file", f"data/{name}")
    if marker_present(data.fd):
        problems.append(RECOVER_HINT)

    if name_stat(data.fd, data.db_name) is None:
        out.write("status: no database yet\n")
        evidence = existing_data_evidence(data)
        if evidence:
            problems.append(f"the database file is missing, but the data folder has {', '.join(evidence)}; "
                            f"JARVIS will refuse to start with an empty database (use --restore-backup PATH "
                            f"or --init-new-db)")
        else:
            out.write("fresh database: allowed (JARVIS will create it at the first start)\n")
    else:
        if name_stat(data.fd, data.db_name + "-wal") is not None:
            out.write("note: a WAL file exists (JARVIS may be running); results reflect the main file\n")
        if name_stat(data.fd, data.db_name + "-journal") is not None:
            out.write("note: a rollback journal exists (an interrupted write); SQLite handles it at the "
                      "next start\n")
        try:
            verified, _ = read_verified_file(data.fd, data.db_name, max_bytes=settings.max_backup_bytes,
                                             max_version=len(MIGRATIONS))
            out.write(f"application_id: 1246910035\nuser_version: {verified.user_version}\n"
                      f"integrity: ok\npending migrations: {len(MIGRATIONS) - verified.user_version}\n")
        except (BackupError, OSError) as e:
            out.write(f"error: {e if isinstance(e, BackupError) else type(e).__name__}\n")
            code = 1

    entries = sorted(os.listdir(data.backups_fd)) if data.backups_fd is not None else []
    backups = [n for n in entries if BACKUP_NAME_RE.match(n)]
    folders = [n for n in entries if PRE_RESTORE_RE.match(n)]
    out.write(f"backups: {len(backups)}\npre-restore folders: {len(folders)}\n")
    for names, kind in ((backups, "file"), (folders, "dir")):
        for name in names:
            problems += inspect_name(data.backups_fd, name, kind, f"data/backups/{name}")
    for name in sorted(n for n in os.listdir(data.fd) if RESTORE_TEMP_RE.match(n)):
        out.write(f"note: leftover restore temp file (a full copy of a database): data/{name}\n")
    for problem in problems:
        out.write(f"problem: {problem}\n")

    names = [n for n in data.db_file_names + (data.db_name + ".lock", MARKER_NAME, "backups")
             if name_stat(data.fd, n) is not None]
    results = acl.check_acls(os.path.dirname(data.path), [os.path.basename(data.path)])
    results += acl.check_acls(data.path, names)
    if data.backups_fd is not None:
        results += acl.check_acls(data.backups_path, backups + folders)
    for r in results:
        if r.status == "none":
            continue
        detail = (f"PRESENT ({r.entries} entries; inherit flags: {'yes' if r.inherit else 'no'})"
                  if r.status == "present" else f"unknown ({r.reason})")
        out.write(f"acl {r.name}: {detail}\n")
    acl_code = acl.exit_code(results)
    out.write("acl: none\n" if acl_code == 0 else "")
    return 1 if code or problems else acl_code


async def _with_db(settings: Settings, fn):
    """Maintenance mode: never creates or migrates anything."""
    db = Database(settings, maintenance=True)
    await db.start()
    try:
        return await fn(db)
    finally:
        await db.close()


def backup_db(settings: Settings, out: TextIO) -> int:
    from backend.storage.backup import make_backup

    async def go(db: Database):
        return await db.run(lambda c: make_backup(c, db.data, max_bytes=settings.max_backup_bytes,
                                                  keep=settings.backup_keep))
    try:
        name = asyncio.run(_with_db(settings, go))
    except (StorageStartupError, BackupError) as e:
        out.write(f"backup failed: {e}\n")
        return 1
    out.write(f"backup written: {name}\n")
    return 0


def _reporter(out: TextIO) -> Callable[[str], None]:
    def report(text: str) -> None:
        out.write(text + "\n")
        out.flush()                 # a held SIGTERM may end the process right after this
    return report


def restore_db(settings: Settings, src: str, confirm: Confirm, out: TextIO) -> int:
    """The outcome is printed before the instance lock is released (Clarification 3)."""
    try:
        return restore_backup(settings.db_path, src, max_bytes=settings.max_backup_bytes,
                              confirm=confirm, report=_reporter(out)).code
    except StorageStartupError as e:
        out.write(f"restore failed: {e}; nothing changed\n")
        return 1


def recover_db(settings: Settings, confirm: Confirm, out: TextIO) -> int:
    """0 = done or nothing to do, 1 = refused or failed safely, 2 = manual attention needed."""
    try:
        return recover_restore(settings.db_path, max_bytes=settings.max_backup_bytes, confirm=confirm,
                               report=_reporter(out)).code
    except StorageStartupError as e:
        out.write(f"recovery refused: {e}; nothing changed\n")
        return 1


def init_new_db(settings: Settings, confirm: Confirm, out: TextIO) -> int:
    """Create a new database although old backups exist. Backups are never touched."""
    data = DataDir(settings.db_path)
    try:
        data.open_readonly()
        evidence: List[str] = []
        if data.fd is not None:
            if marker_present(data.fd):
                raise InterruptedRestoreError()
            if name_stat(data.fd, data.db_name) is not None:
                raise StorageStartupError("a database already exists")
            evidence = existing_data_evidence(data)
    except StorageStartupError as e:
        out.write(f"refused: {e}; nothing changed\n")
        return 1
    finally:
        data.close()
    kept = f" The data folder has {', '.join(evidence)}; none of it will be changed." if evidence else ""
    if not confirm(f"Create a new, empty database at {settings.db_path}?{kept}"):
        out.write("cancelled; nothing changed\n")
        return 1

    async def go() -> int:
        db = Database(settings, allow_fresh_database=True)
        await db.start()
        await db.close()
        return db.user_version
    try:
        version = asyncio.run(go())
    except StorageStartupError as e:
        out.write(f"refused: {e}\n")
        return 1
    out.write(f"new database created (version {version})\n")
    return 0


def repair_incomplete(settings: Settings, confirm: Confirm, out: TextIO,
                      before_begin_hook=None) -> int:
    return asyncio.run(repair_incomplete_async(settings, confirm, out, before_begin_hook))


async def repair_incomplete_async(settings: Settings, confirm: Confirm, out: TextIO,
                                  before_begin_hook=None) -> int:
    from backend.storage.backup import make_backup

    async def go(db: Database) -> int:
        if db.user_version != len(db.migrations):
            out.write(f"repair refused: the database is at version {db.user_version}, but this JARVIS uses "
                      f"version {len(db.migrations)}. Start JARVIS once to migrate it, then run the repair "
                      f"again; nothing was changed\n")
            return 1
        violations = await db.run(repo.alternation_violations)
        if violations:
            out.write("refused: irregular conversations need manual review:\n")
            for cid, kind in violations:
                out.write(f"  {cid} {kind}\n")
            return 1
        targets = await db.run(repo.list_incomplete)
        if not targets:
            out.write("nothing to repair\n")
            return 0
        out.write("conversations ending with an unanswered message:\n")
        for cid, count in targets:
            out.write(f"  {cid} ({count} messages)\n")
        try:
            name = await db.run(lambda c: make_backup(c, db.data, max_bytes=settings.max_backup_bytes,
                                                      keep=settings.backup_keep))
            verified, _ = read_verified_file(db.data.backups_fd, name,
                                             max_bytes=settings.max_backup_bytes,
                                             max_version=len(MIGRATIONS), want_messages_digest=True,
                                             expect=name.identity)      # the file just published
        except (BackupError, OSError) as e:
            out.write(f"refused: backup failed ({e if isinstance(e, BackupError) else type(e).__name__});"
                      " nothing was changed\n")
            return 1
        out.write(f"backup: {name}\n")
        if not confirm(f"Remove the unanswered final message from {len(targets)} conversation(s)?"):
            out.write("cancelled; nothing was changed\n")
            return 1
        try:
            n = await db.run(repo.repair_incomplete, verified.digest, db.user_version,
                             before_begin_hook)
        except repo.RepairRefused as e:
            out.write(f"repair failed: {e.reason}; nothing was changed; backup: {name}\n")
            for cid, kind in e.details:
                out.write(f"  {cid} {kind}\n")
            return 1
        db.submit_cleanup(repo.checkpoint_truncate, reason="repair")
        out.write(f"repaired {n} conversation(s); backup: {name}\n")
        return 0
    try:
        return await _with_db(settings, go)
    except StorageStartupError as e:
        out.write(f"repair refused: {e}\n")
        return 1
