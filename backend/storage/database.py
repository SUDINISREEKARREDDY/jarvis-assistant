"""SQLite on a single worker thread (design §4, revisions 6–8).

* One ThreadPoolExecutor(max_workers=1) thread owns the only connection for its
  whole life (check_same_thread=True). The event loop never runs SQLite.
* Every accepted job is tracked (``_outstanding``, ``_accepted``/``_settled``)
  independently of the asyncio tasks that wait for it.
* ``submit_owned`` jobs carry a release callback (conversation lock, chat slot)
  that runs on the event loop, exactly once, after the job has finished and
  before any caller awaiting the owner task resumes.
* ``close()`` waits for every accepted job and every release, runs a final
  close job on the owning thread, always shuts the worker down, and releases
  the instance lock only once the connection is closed and the worker has
  exited. Otherwise the lock is kept until the process exits.
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import logging
import os
import sqlite3
import threading
import urllib.parse
from dataclasses import dataclass, field
from typing import Any, Callable, Optional, Sequence, Set, TypeVar

from backend.config import Settings
from backend.storage import migrations as mig
from backend.storage.files import (DataDir, Identity, InstanceLock, MissingDataError,
                                   StorageStartupError, check_existing_file, identity,
                                   name_has_identity, name_stat)
from backend.storage.restore_marker import InterruptedRestoreError, marker_present

log = logging.getLogger("jarvis.storage")
T = TypeVar("T")


class StorageUnavailable(RuntimeError):
    """Storage can't take the operation now (closing, or a submission failure). → 503"""


class CloseError(RuntimeError):
    pass


class FatalShutdownError(RuntimeError):
    pass


class DatabaseLockedError(StorageStartupError):
    """Another program held a lock on the database for longer than busy_timeout.
    Not corruption: no restore is needed."""

    def __init__(self) -> None:
        super().__init__(
            "the database is locked by another program (for example the sqlite3 command-line "
            "tool). Close it and start JARVIS again; the database is not damaged and no restore "
            "is needed")


_SQLITE_BUSY, _SQLITE_LOCKED, _SQLITE_CANTOPEN = 5, 6, 14


def _primary_code(e: Optional[BaseException]) -> Optional[int]:
    code = getattr(e, "sqlite_errorcode", None)
    return None if code is None else code & 0xFF          # extended codes → primary code


def _is_busy(e: Optional[BaseException]) -> bool:
    return isinstance(e, sqlite3.OperationalError) and _primary_code(e) in (_SQLITE_BUSY,
                                                                          _SQLITE_LOCKED)


def _rw_uri(path: str) -> str:
    """file: URI that opens an EXISTING file read-write and never creates one.
    The path is percent-encoded so spaces, '%', '&' etc. are taken literally."""
    return "file:" + urllib.parse.quote(path, safe="/") + "?mode=rw"


@dataclass(eq=False)
class _Job:
    cf: concurrent.futures.Future
    on_finished: Optional[Callable[[], None]] = None
    wrapped: Optional[asyncio.Future] = None
    released: bool = False


def _consume(f: asyncio.Future) -> None:
    """Mark a future's exception as retrieved. Never raises."""
    try:
        if not f.cancelled():
            f.exception()
    except Exception:
        pass


def _default_backup(db: "Database") -> None:
    """Pre-migration backup (worker thread). Must reach its commit point before migrating,
    and must still be there afterwards: without it, the migration does not run."""
    from backend.storage.backup import BackupError, make_backup
    name = make_backup(db._conn, db.data, max_bytes=db.settings.max_backup_bytes,
                       keep=db.settings.backup_keep)
    if not name_has_identity(db.data.backups_fd, name, name.identity):
        raise BackupError(f"the pre-migration backup {name} disappeared; nothing was migrated")
    log.info("pre-migration backup: %s", name)


_PRAGMAS = (
    ("foreign_keys", "ON", 1),
    ("synchronous", "FULL", 2),
    ("secure_delete", "ON", 1),
    ("trusted_schema", "OFF", 0),
    ("recursive_triggers", "OFF", 0),
    ("busy_timeout", "5000", 5000),
)


class Database:
    """``maintenance``: open an existing database for a maintenance command. Nothing is created
    (database, data folder, backups folder) and no migration or pre-migration backup runs.

    ``allow_fresh_database``: create a new database even though backups or pre-restore folders
    exist (``--init-new-db``). Normal startup refuses, because then a missing database is
    far more likely to be a loss than a first run."""

    def __init__(self, settings: Settings, *,
                 migrations: Sequence[mig.Migration] = mig.MIGRATIONS,
                 expected_objects: Optional[dict] = None,
                 backup: Optional[Callable[["Database"], None]] = None,
                 maintenance: bool = False, allow_fresh_database: bool = False) -> None:
        mig.validate_migrations(migrations)
        self.settings = settings
        self.maintenance = maintenance
        self.allow_fresh_database = allow_fresh_database
        self.in_memory = settings.db_path is None
        self.migrations = tuple(migrations)
        self.expected_objects = expected_objects if expected_objects is not None else (
            mig.EXPECTED_OBJECTS if self.migrations == mig.MIGRATIONS else None)
        if backup is None and not self.in_memory:
            backup = _default_backup
        self._backup_fn = backup
        self._executor = concurrent.futures.ThreadPoolExecutor(max_workers=1,
                                                               thread_name_prefix="jarvis-db")
        self._wrap_future = asyncio.wrap_future        # test seam
        self.data: Optional[DataDir] = None
        self.lock = InstanceLock()
        self._conn: Optional[sqlite3.Connection] = None
        self._owner_tid: Optional[int] = None
        self._worker_thread: Optional[threading.Thread] = None
        self._db_identity: Optional[Identity] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._loop_tid: Optional[int] = None
        self._outstanding: Set[_Job] = set()
        self._unreleased: Set[_Job] = set()
        self._owners: Set[asyncio.Task] = set()
        self._idle: Optional[asyncio.Event] = None
        self._released_idle: Optional[asyncio.Event] = None
        self._count_lock = threading.Lock()
        self._accepted = 0
        self._settled = 0
        self._closing = False
        self._close_task: Optional[asyncio.Task] = None
        self._conn_closed = False
        self._lock_retained = False
        self.user_version = 0
        self.incomplete_conversations = 0

    # ------------------------------------------------------------------ startup
    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        self._loop_tid = threading.get_ident()
        self._idle = asyncio.Event(); self._idle.set()
        self._released_idle = asyncio.Event(); self._released_idle.set()
        cf = self._executor.submit(self._startup)
        try:
            await asyncio.wrap_future(cf, loop=self._loop)
        except BaseException:
            await self._abort_startup()
            raise
        if self.in_memory:
            log.warning("persistence disabled: using an in-memory database")

    def _startup(self) -> None:                                 # worker thread
        self._owner_tid = threading.get_ident()
        self._worker_thread = threading.current_thread()
        try:
            self._startup_steps()
        except sqlite3.DatabaseError as e:
            if _is_busy(e):                                     # a lock, not corruption
                raise DatabaseLockedError() from None
            raise StorageStartupError(self._restore_hint(
                f"the database file is unreadable or corrupt ({type(e).__name__})")) from None

    def _startup_steps(self) -> None:                          # worker thread
        if self.in_memory:
            self._conn = sqlite3.connect(":memory:", isolation_level=None, check_same_thread=True)
            self._apply_pragmas(wal=False)
        else:
            try:
                self.data = DataDir(self.settings.db_path).open(create=not self.maintenance)
            except MissingDataError as e:
                raise MissingDataError(f"no database found: {e}") from None
            self.lock.acquire(self.data.fd, self.data.db_name + ".lock")
            if marker_present(self.data.fd):                    # before any file is created or opened
                raise InterruptedRestoreError()
            if name_stat(self.data.fd, self.data.db_name) is None:
                self._check_may_create()
            db_st, _, _, _ = self.data.check_db_files(create_db=not self.maintenance)
            if db_st is None:
                raise StorageStartupError("no database found")
            self._db_identity = identity(db_st)
            try:                                                # mode=rw: never creates a file
                busy_ms = next(e for n, _v, e in _PRAGMAS if n == "busy_timeout")
                self._conn = sqlite3.connect(_rw_uri(self.settings.db_path), uri=True,
                                             timeout=busy_ms / 1000, isolation_level=None,
                                             check_same_thread=True)
                self._conn.execute("PRAGMA schema_version").fetchone()   # force the open now
            except sqlite3.OperationalError as e:
                if _primary_code(e) == _SQLITE_CANTOPEN:
                    raise StorageStartupError(
                        "JARVIS could not open the existing database file; it may have "
                        "disappeared or become inaccessible. Check the data folder and start "
                        "JARVIS again") from None
                raise
            self._check_live_identity()
            self._apply_pragmas(wal=True)
        self._check_identity_and_migrate()
        if not self.in_memory:
            self._check_live_identity()
            self._check_sidecars()

    def _check_may_create(self) -> None:
        """The database file is missing. Create a new one only if this looks like a first run."""
        from backend.storage.backup import existing_data_evidence
        if self.maintenance:
            raise StorageStartupError("no database found")
        sidecars = [n for n in self.data.sidecar_names if name_stat(self.data.fd, n) is not None]
        if self.allow_fresh_database and sidecars:
            raise StorageStartupError(                          # SQLite would delete them
                f"{', '.join(sidecars)} exist(s) without a database and may hold unsaved changes; "
                f"move them out of {self.data.path} first")
        evidence = existing_data_evidence(self.data)
        if evidence and not self.allow_fresh_database:
            raise StorageStartupError(
                f"the database file is missing, but the data folder has {', '.join(evidence)}. JARVIS "
                f"will not start with an empty database. Either restore: python -m backend "
                f"--restore-backup PATH, or start fresh: python -m backend --init-new-db")

    def _apply_pragmas(self, *, wal: bool) -> None:
        c = self._conn
        for name, value, expected in _PRAGMAS:
            c.execute(f"PRAGMA {name} = {value}")
            got = c.execute(f"PRAGMA {name}").fetchone()[0]
            if got != expected:
                raise StorageStartupError(f"PRAGMA {name} did not take effect")
        if wal:
            mode = c.execute("PRAGMA journal_mode = WAL").fetchone()[0]
            if mode != "wal":
                raise StorageStartupError("the database could not use WAL mode")

    def _check_live_identity(self) -> None:
        """The file SQLite opened by path must be the file we checked (same inode),
        and its header must agree with what SQLite reports."""
        st = name_stat(self.data.fd, self.data.db_name)
        if st is None or identity(st) != self._db_identity:
            raise StorageStartupError("the database file changed while it was being opened")
        fd = os.open(self.data.db_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
                     dir_fd=self.data.fd)
        try:
            if identity(os.fstat(fd)) != self._db_identity:
                raise StorageStartupError("the database file changed while it was being opened")
            header = os.pread(fd, 100, 0)
        finally:
            os.close(fd)
        if len(header) == 100:
            app_id = int.from_bytes(header[68:72], "big")
            if app_id != self._conn.execute("PRAGMA application_id").fetchone()[0]:
                # In WAL mode the newest header may still be in the WAL; recheck after a checkpoint.
                self._conn.execute("PRAGMA wal_checkpoint(PASSIVE)")
                header = self._read_header()
                if int.from_bytes(header[68:72], "big") != self._conn.execute(
                        "PRAGMA application_id").fetchone()[0]:
                    raise StorageStartupError("the database header does not match")

    def _read_header(self) -> bytes:
        fd = os.open(self.data.db_name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC,
                     dir_fd=self.data.fd)
        try:
            return os.pread(fd, 100, 0)
        finally:
            os.close(fd)

    def _check_sidecars(self) -> None:
        for suffix in ("-wal", "-shm", "-journal"):
            check_existing_file(self.data.fd, self.data.db_name + suffix,
                                f"data/{self.data.db_name}{suffix}")

    def _check_identity_and_migrate(self) -> None:
        c = self._conn
        app_id = c.execute("PRAGMA application_id").fetchone()[0]
        user_version = c.execute("PRAGMA user_version").fetchone()[0]
        objects = c.execute("SELECT count(*) FROM sqlite_schema").fetchone()[0]
        if app_id == 0 and objects == 0 and user_version == 0:
            if self.maintenance:
                raise StorageStartupError("no database found (the database file is empty)")
        elif app_id != mig.APPLICATION_ID:
            raise StorageStartupError("not a JARVIS database")
        elif user_version == 0:
            raise StorageStartupError("the database identity is inconsistent")
        if user_version > len(self.migrations):
            raise StorageStartupError("the database was created by a newer JARVIS")
        if user_version > 0:
            if c.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
                raise StorageStartupError(self._restore_hint("integrity check failed"))
            if c.execute("PRAGMA foreign_key_check").fetchone() is not None:
                raise StorageStartupError(self._restore_hint("foreign key check failed"))
        try:
            mig.verify_ledger(c, self.migrations, user_version)
        except mig.MigrationError as e:
            raise StorageStartupError(str(e)) from None
        backup = (lambda: self._backup_fn(self)) if self._backup_fn else None
        try:
            new_version = (user_version if self.maintenance else
                           mig.run_migrations(c, self.migrations, user_version, backup))
        except mig.MigrationError as e:
            if _is_busy(e.__cause__):                           # rolled back; nothing changed
                raise DatabaseLockedError() from None
            raise StorageStartupError(str(e)) from None
        if new_version != user_version:
            if not self._quick_check_ok(c):
                raise StorageStartupError(
                    f"migration {new_version} applied; post-migration check failed")
        self.user_version = new_version
        if self.expected_objects is not None and new_version == len(self.migrations):
            found = mig.schema_objects(c)
            for kind, names in self.expected_objects.items():
                if found.get(kind, set()) != names:
                    raise StorageStartupError(f"unexpected database schema ({kind}s)")
        if new_version >= 1:
            self.incomplete_conversations = c.execute(
                "SELECT count(*) FROM conversations c WHERE (SELECT role FROM messages m "
                "WHERE m.conversation_id = c.id ORDER BY m.id DESC LIMIT 1) = 'user'").fetchone()[0]
            if self.incomplete_conversations:
                log.warning("%d conversation(s) end with an unanswered message; run "
                            "python -m backend --repair-incomplete", self.incomplete_conversations)

    def _quick_check_ok(self, c: sqlite3.Connection) -> bool:
        return c.execute("PRAGMA quick_check").fetchall() == [("ok",)]

    def _restore_hint(self, what: str) -> str:
        return f"{what}; restore a backup from data/backups with python -m backend --restore-backup"

    async def _abort_startup(self) -> None:
        # Always runs on the worker (which owns any connection); "no connection" counts as closed.
        try:
            close_cf = self._executor.submit(self._close_connection_quietly)
            await asyncio.wrap_future(close_cf, loop=self._loop)
        except BaseException as e:
            log.critical("could not close the database after a failed start: %s",
                         type(e).__name__)
        await self._shutdown_worker()
        self._finish_lock()

    def _close_connection_quietly(self) -> None:          # worker thread
        if self._conn is not None:
            if self._conn.in_transaction:
                self._conn.execute("ROLLBACK")
            self._conn.close()
            self._conn = None
        self._conn_closed = True

    # ------------------------------------------------------------------ jobs
    def _assert_loop_thread(self) -> None:
        if threading.get_ident() != self._loop_tid:
            raise AssertionError("must be called on the event-loop thread")

    @property
    def outstanding(self) -> int:
        return len(self._outstanding)

    def _invoke(self, fn: Callable[..., T], args: tuple) -> T:   # worker thread
        if threading.get_ident() != self._owner_tid:
            raise AssertionError("database job on the wrong thread")
        try:
            return fn(self._conn, *args)
        except BaseException:
            if self._conn is not None and self._conn.in_transaction:
                try:
                    self._conn.execute("ROLLBACK")
                except sqlite3.Error as e:
                    log.error("rollback failed: %s", type(e).__name__)
            raise

    def _accept(self, fn: Callable[..., Any], args: tuple,
                on_finished: Optional[Callable[[], None]] = None) -> _Job:
        self._assert_loop_thread()
        if self._closing:
            raise StorageUnavailable()
        with self._count_lock:
            self._accepted += 1
        try:
            cf = self._executor.submit(self._invoke, fn, args)
        except BaseException as e:
            with self._count_lock:
                self._accepted -= 1                          # nothing was accepted
            log.error("database job submission failed: %s", type(e).__name__)
            raise StorageUnavailable() from None
        # Accepted from here on: track the job before any further step.
        job = _Job(cf=cf, on_finished=on_finished)
        self._outstanding.add(job)
        self._idle.clear()
        if on_finished is not None:
            self._unreleased.add(job)
            self._released_idle.clear()
        # Tracking follows the underlying worker job, never the asyncio wrapper: cancelling
        # the wrapper cannot untrack a job that is still running.
        cf.add_done_callback(lambda f, j=job: self._cf_done(j))
        job.wrapped = self._wrap_future(cf, loop=self._loop)
        job.wrapped.add_done_callback(_consume)            # the wrapper only delivers the result
        return job

    def _cf_done(self, job: _Job) -> None:
        """Underlying job finished (completed, raised, or cancelled before it started).

        Runs exactly once per job, in whichever thread settled it (worker, cancelling
        thread, or immediately if already done). Loop-owned state is updated on the loop."""
        with self._count_lock:
            self._settled += 1
        try:
            self._loop.call_soon_threadsafe(self._job_settled, job)
        except RuntimeError:                                # event loop already closed
            log.debug("database job settled after the event loop closed")

    def _job_settled(self, job: _Job) -> None:                 # loop thread only
        self._outstanding.discard(job)
        if not self._outstanding:
            self._idle.set()

    def _release(self, job: _Job) -> None:                     # loop thread; at most once
        if job.released:
            return
        job.released = True
        try:
            job.on_finished()
        except Exception as e:
            log.error("release callback failed: %s", type(e).__name__)
        finally:
            self._unreleased.discard(job)
            if not self._unreleased:
                self._released_idle.set()

    def submit(self, fn: Callable[..., T], *args: Any) -> "asyncio.Future[T]":
        return self._accept(fn, args).wrapped

    async def run(self, fn: Callable[..., T], *args: Any) -> T:
        return await self.submit(fn, *args)

    def submit_owned(self, fn: Callable[..., T], *args: Any,
                     on_finished: Callable[[], None]) -> "asyncio.Future[T]":
        """Run ``fn`` on the worker; ``on_finished`` runs on the loop, exactly once, after the
        job has finished and before the awaiting caller resumes.

        Contract: StorageUnavailable is raised if and only if the job was NOT accepted (the
        caller still owns its lock/slot). In every other case the database owns the release.
        Callers await the returned future through asyncio.shield()."""
        self._assert_loop_thread()
        if self._loop.is_closed():                       # never accept without a loop to release on
            raise StorageUnavailable()
        job = self._accept(fn, args, on_finished)        # StorageUnavailable ⇔ not accepted
        coro = self._own(job)
        try:
            owner = self._loop.create_task(coro, name="jarvis-db-owner")
        except BaseException as e:
            coro.close()                                 # never started: no "never awaited" warning
            log.error("owner task could not be created: %s", type(e).__name__)
            self._release_after_job(job)                 # the database keeps ownership
            if not isinstance(e, Exception):
                raise                                    # KeyboardInterrupt / SystemExit propagate
            return asyncio.shield(job.wrapped)           # caller can't cancel the job's own future
        self._owners.add(owner)
        owner.add_done_callback(lambda t, j=job: self._owner_done(t, j))
        return owner

    def _release_after_job(self, job: _Job) -> None:   # loop thread
        """Release once the job has finished: now if it already has, otherwise when it does.
        An owned job's wrapper is never cancelled, so 'wrapper done' means 'job done'."""
        if job.released:
            return
        if job.wrapped.done():
            self._release(job)
        else:
            job.wrapped.add_done_callback(lambda f, j=job: self._release(j))

    async def _own(self, job: _Job) -> Any:
        try:
            result = await asyncio.shield(job.wrapped)
        except asyncio.CancelledError:
            if job.wrapped.done():
                self._release(job)
            else:                                              # never release before the job ends
                job.wrapped.add_done_callback(lambda f, j=job: self._release(j))
            raise
        except BaseException:
            self._release(job)
            raise
        self._release(job)                                     # before the awaiting caller resumes
        return result

    def _owner_done(self, t: asyncio.Task, job: _Job) -> None:   # loop thread
        self._owners.discard(t)
        if t.cancelled():
            # Also covers a task cancelled before its first step, when _own never ran.
            self._release_after_job(job)
        else:
            _consume(t)

    def submit_cleanup(self, fn: Callable[..., Any], *args: Any, reason: str) -> None:
        """Fire-and-forget maintenance (e.g. a WAL checkpoint after a delete). Never raises."""
        try:
            fut = self.submit(fn, *args)
        except StorageUnavailable:
            log.debug("cleanup skipped (%s): storage closing", reason)
            return

        def done(f: asyncio.Future) -> None:
            if f.cancelled():
                return
            exc = f.exception()
            if exc is not None:
                log.warning("cleanup failed (%s): %s", reason, type(exc).__name__)
            else:
                log.debug("cleanup done (%s): %r", reason, f.result())
        fut.add_done_callback(done)

    # ------------------------------------------------------------------ close
    async def close(self) -> None:
        self._assert_loop_thread()
        if self._close_task is None:
            self._close_task = self._loop.create_task(self._do_close())
        await asyncio.shield(self._close_task)

    async def _do_close(self) -> None:
        self._closing = True
        close_error: Optional[BaseException] = None
        try:
            await self._idle.wait()
            if self._owners:
                await asyncio.gather(*list(self._owners), return_exceptions=True)
            await self._released_idle.wait()
            close_cf = self._executor.submit(self._final_close)
            await asyncio.wrap_future(close_cf, loop=self._loop)
        except BaseException as e:
            close_error = e
            log.critical("database close failed: %s", type(e).__name__)
        finally:
            await self._shutdown_worker()
            self._finish_lock()
        if close_error is not None or self._lock_retained:
            raise FatalShutdownError("database shutdown incomplete") from close_error

    async def _shutdown_worker(self) -> None:
        try:
            await asyncio.to_thread(self._executor.shutdown, wait=True)
        except BaseException as e:
            log.critical("worker shutdown failed: %s", type(e).__name__)

    def _worker_exited(self) -> bool:
        return self._worker_thread is None or not self._worker_thread.is_alive()

    def _finish_lock(self) -> None:
        if self.data is not None:
            self.data.close()
        if not self.lock.held:
            return
        if self._conn_closed and self._worker_exited():
            self.lock.release()
        else:
            self._lock_retained = True
            log.critical("fatal shutdown error: connection_closed=%s worker_exited=%s; "
                         "instance lock retained until process exit",
                         self._conn_closed, self._worker_exited())

    def _final_close(self) -> None:                            # worker thread
        if threading.get_ident() != self._owner_tid:
            raise CloseError("close job on the wrong thread")
        with self._count_lock:
            if self._settled != self._accepted:
                raise CloseError("outstanding database jobs")
        if self._conn.in_transaction:
            self._conn.execute("ROLLBACK")
            log.error("open transaction rolled back at close")
        if not self.in_memory:
            try:
                self._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
            except sqlite3.Error as e:
                log.warning("checkpoint at close failed: %s", type(e).__name__)
        self._conn.close()
        self._conn = None
        self._conn_closed = True

    # ------------------------------------------------------------------ helpers
    @property
    def lock_retained(self) -> bool:
        return self._lock_retained

    @property
    def lock_path(self) -> Optional[str]:
        if self.in_memory:
            return None
        return self.settings.db_path + ".lock"
