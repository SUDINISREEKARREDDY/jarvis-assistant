"""Database shutdown (revisions 7–8): ordering, owner thread, fail-safe instance lock."""
import asyncio
import sqlite3
import threading
import time

import pytest

from backend.config import Settings
from backend.storage.database import CloseError, Database, FatalShutdownError
from p1_support import db_path_in, other_process_can_lock
from test_db_futures import held, wait_until

pytestmark = pytest.mark.anyio


async def _db(path=None):
    db = Database(Settings(db_path=path))
    await db.start()
    return db


def _record_final(db, log, wait: threading.Event = None):
    real = db._final_close

    def wrapped():
        log.append(("final", threading.get_ident(), db._conn.in_transaction if db._conn else None))
        if wait is not None:
            assert wait.wait(10)
        return real()
    db._final_close = wrapped


async def test_close_awaits_final_close_job(tmp_path):
    path = db_path_in(tmp_path)
    db = await _db(path)
    ev, log = threading.Event(), []
    _record_final(db, log, wait=ev)
    closer = asyncio.create_task(db.close())
    await wait_until(lambda: log)
    await asyncio.sleep(0.05)
    assert not closer.done() and db._conn is not None
    assert not other_process_can_lock(path + ".lock")
    ev.set()
    await closer
    assert db._conn is None and db._conn_closed and other_process_can_lock(path + ".lock")


async def test_final_close_queued_after_accepted_jobs():
    db = await _db()
    gate, order = threading.Event(), []
    _record_final(db, order)
    j1 = db.submit(held(gate, log=order, name="J1"))
    j2 = db.submit(lambda c: order.append("J2"))
    j3 = db.submit(lambda c: order.append("J3"))
    closer = asyncio.create_task(db.close())
    await asyncio.sleep(0.02)
    assert db._executor._work_queue.qsize() == 2          # J2, J3 queued; final close not yet queued
    gate.set()
    await asyncio.gather(j1, j2, j3, closer)
    assert [o if isinstance(o, str) else o[0] for o in order] == ["J1", "J2", "J3", "final"]


async def test_connection_closed_on_owner_thread():
    db = await _db()
    tids, log = [], []
    tids.append(await db.run(lambda c: threading.get_ident()))
    _record_final(db, log)
    with pytest.raises(CloseError, match="wrong thread"):
        Database._final_close(db)                           # called on the loop thread: refused
    assert db._conn is not None
    await db.close()
    assert log[0][1] == db._owner_tid == tids[0]


async def test_close_is_idempotent():
    db = await _db()
    log = []
    _record_final(db, log)
    await asyncio.gather(db.close(), db.close())
    await db.close()
    assert len(log) == 1


async def test_cleanup_after_closing_is_skipped_quietly(jarvis_logs):
    db = await _db()
    gate = threading.Event()
    blocker = db.submit(held(gate))
    closer = asyncio.create_task(db.close())
    await asyncio.sleep(0.02)
    db.submit_cleanup(lambda c: None, reason="delete")      # must not raise
    gate.set()
    await blocker
    await closer
    assert "cleanup skipped (delete)" in jarvis_logs.text


async def test_open_transaction_rolled_back_at_close(tmp_path, jarvis_logs):
    path = db_path_in(tmp_path)
    db = await _db(path)
    await db.run(lambda c: (c.execute("BEGIN IMMEDIATE"),
                            c.execute("INSERT INTO conversations VALUES (?, 't', 1, 1)", ("a" * 32,))))
    await db.close()
    assert "open transaction rolled back at close" in jarvis_logs.text
    c = sqlite3.connect(path)
    assert c.execute("SELECT count(*) FROM conversations").fetchone()[0] == 0
    c.close()


async def test_close_never_blocks_loop():
    db = await _db()
    db.submit(lambda c: time.sleep(0.3))
    ticks = 0
    closer = asyncio.create_task(db.close())
    while not closer.done():
        await asyncio.sleep(0.01)
        ticks += 1
    await closer
    assert ticks >= 15


# ---------------------------------------------------------- fail-safe instance lock
async def _assert_lock_retained(db, path):
    assert db.lock_retained
    assert not db._worker_thread.is_alive()                 # worker shutdown was still awaited
    assert not other_process_can_lock(path + ".lock")


def _cleanup_retained(db):
    db.lock.release()                                       # test-only: free the fd


async def test_final_close_failure_retains_lock(tmp_path, jarvis_logs):
    path = db_path_in(tmp_path)
    db = await _db(path)

    def failing():
        raise CloseError("injected")
    db._final_close = failing
    with pytest.raises(FatalShutdownError):
        await db.close()
    try:
        assert not db._conn_closed and db._conn is not None
        await _assert_lock_retained(db, path)
        assert "instance lock retained" in jarvis_logs.text
    finally:
        _cleanup_retained(db)


async def test_count_mismatch_refuses_close_and_retains_lock(tmp_path):
    path = db_path_in(tmp_path)
    db = await _db(path)
    with db._count_lock:
        db._accepted += 1
    with pytest.raises(FatalShutdownError):
        await db.close()
    try:
        assert db._conn is not None and not db._conn_closed
        await _assert_lock_retained(db, path)
    finally:
        _cleanup_retained(db)


async def test_worker_alive_retains_lock(tmp_path):
    path = db_path_in(tmp_path)
    db = await _db(path)
    db._worker_exited = lambda: False
    with pytest.raises(FatalShutdownError):
        await db.close()
    try:
        assert db._conn_closed and db.lock_retained
        assert not other_process_can_lock(path + ".lock")
    finally:
        _cleanup_retained(db)


async def test_close_cancelled_before_final_close_retains_lock(tmp_path):
    path = db_path_in(tmp_path)
    db = await _db(path)
    gate = threading.Event()
    blocker = db.submit(held(gate))
    closer = asyncio.create_task(db.close())
    await asyncio.sleep(0.02)
    db._close_task.cancel()
    await asyncio.sleep(0.02)
    gate.set()
    await blocker
    with pytest.raises(FatalShutdownError):
        await closer
    try:
        assert not db._conn_closed
        await _assert_lock_retained(db, path)
    finally:
        _cleanup_retained(db)


async def test_successful_close_releases_lock_last(tmp_path):
    path = db_path_in(tmp_path)
    db = await _db(path)
    events = []
    real_release = db.lock.release

    def release():
        events.append(("release", db._conn_closed, db._worker_thread.is_alive()))
        real_release()
    db.lock.release = release
    await db.close()
    assert events == [("release", True, False)]
    assert other_process_can_lock(path + ".lock")


# ---------------------------------------------------------- owner cancellation + shutdown
def _insert_then_wait(gate, entered, seen, fail=False):
    def job(c):
        c.execute("BEGIN IMMEDIATE")
        c.execute("INSERT INTO conversations VALUES (?, 'kept', 1, 1)", ("b" * 32,))
        seen.append(c.in_transaction)
        entered.set()
        assert gate.wait(10)
        if fail:
            raise RuntimeError("fails after release")
        c.execute("COMMIT")
        seen.append("committed")
    return job


def _count_rows(path):
    c = sqlite3.connect(path)
    try:
        return c.execute("SELECT count(*) FROM conversations").fetchone()[0]
    finally:
        c.close()


async def test_owner_cancel_while_queued_then_shutdown_commits(tmp_path):
    path = db_path_in(tmp_path)
    db = await _db(path)
    gate0, gate1, entered, seen, order = (threading.Event(), threading.Event(), threading.Event(),
                                          [], [])
    _record_final(db, order)
    blocker = db.submit(held(gate0))
    owner = db.submit_owned(_insert_then_wait(gate1, entered, seen),
                            on_finished=lambda: order.append("release"))
    await asyncio.sleep(0.02)
    owner.cancel()
    closer = asyncio.create_task(db.close())
    await asyncio.sleep(0.05)
    assert not closer.done() and db._conn is not None and order == []
    gate1.set()
    gate0.set()
    await blocker
    await closer
    assert seen == [True, "committed"]
    assert [o if isinstance(o, str) else o[0] for o in order] == ["release", "final"]
    assert _count_rows(path) == 1 and other_process_can_lock(path + ".lock")


@pytest.mark.parametrize("fail", [False, True])
async def test_owner_cancel_while_running_then_shutdown(tmp_path, fail):
    path = db_path_in(tmp_path)
    db = await _db(path)
    gate, entered, seen, order = threading.Event(), threading.Event(), [], []
    _record_final(db, order)
    owner = db.submit_owned(_insert_then_wait(gate, entered, seen, fail=fail),
                            on_finished=lambda: order.append("release"))
    await wait_until(entered.is_set)
    owner.cancel()
    closer = asyncio.create_task(db.close())
    await asyncio.sleep(0.05)
    assert not closer.done() and db._conn is not None and seen == [True]
    gate.set()
    await closer
    names = [o if isinstance(o, str) else o[0] for o in order]
    assert names == ["release", "final"]
    final = [o for o in order if not isinstance(o, str)][0]
    assert final[2] is False                                   # no open transaction at final close
    assert _count_rows(path) == (0 if fail else 1)
