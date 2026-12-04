"""Database job futures, owner tasks, release ordering and accounting (revisions 6–8)."""
import asyncio
import concurrent.futures
import gc
import sqlite3
import threading
import warnings

import pytest

from backend.config import Settings
from backend.storage.database import Database, StorageUnavailable
from p1_support import db_path_in, other_process_can_lock

pytestmark = pytest.mark.anyio


async def _db(path=None):
    db = Database(Settings(db_path=path))
    await db.start()
    return db


async def wait_until(cond, timeout=5.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while not cond():
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("condition not reached")
        await asyncio.sleep(0.005)


def held(event: threading.Event, entered: threading.Event = None, log=None, name="job", result=None,
         raise_exc=None):
    def job(c):
        if entered is not None:
            entered.set()
        assert event.wait(10)
        if log is not None:
            log.append(name)
        if raise_exc is not None:
            raise raise_exc
        return result
    return job


async def through_shield(awaitable):
    """How callers wait on owner tasks: through asyncio.shield."""
    return await asyncio.shield(awaitable)


def _capture_loop_errors():
    errors = []
    asyncio.get_running_loop().set_exception_handler(lambda loop, ctx: errors.append(ctx))
    return errors


async def test_submit_returns_loop_bound_future():
    db = await _db()
    try:
        f = db.submit(lambda c: 42)
        assert isinstance(f, asyncio.Future) and f.get_loop() is asyncio.get_running_loop()
        assert await f == 42
        with pytest.raises(ZeroDivisionError):
            await db.run(lambda c: 1 / 0)
    finally:
        await db.close()


async def test_owned_release_when_job_completes_before_awaitable():
    db = await _db()
    loop_tid = threading.get_ident()
    try:
        real_wrap = asyncio.wrap_future

        def wrap_after_completion(cf, loop):
            cf.result()                                   # the job is finished before the awaitable exists
            return real_wrap(cf, loop=loop)
        db._wrap_future = wrap_after_completion
        for _ in range(1000):
            order, tids = [], []
            owner = db.submit_owned(lambda c: 7, on_finished=lambda: (order.append("release"),
                                                                       tids.append(threading.get_ident())))
            assert await asyncio.shield(owner) == 7
            order.append("resumed")
            assert order == ["release", "resumed"] and tids == [loop_tid]
    finally:
        db._wrap_future = asyncio.wrap_future
        await db.close()


async def test_owned_release_job_completes_after_awaitable():
    db = await _db()
    ev, order = threading.Event(), []
    try:
        owner = db.submit_owned(held(ev, result=1), on_finished=lambda: order.append("release"))
        waiter = asyncio.create_task(through_shield(owner))
        await asyncio.sleep(0.05)
        assert order == []
        ev.set()
        assert await waiter == 1
        order.append("resumed")
        assert order == ["release", "resumed"]
    finally:
        ev.set()
        await db.close()


async def test_owned_release_on_job_exception():
    db = await _db()
    order = []
    try:
        owner = db.submit_owned(lambda c: 1 / 0, on_finished=lambda: order.append("release"))
        with pytest.raises(ZeroDivisionError):
            await asyncio.shield(owner)
        order.append("resumed")
        assert order == ["release", "resumed"]
    finally:
        await db.close()


async def test_caller_cancelled_owner_continues():
    db = await _db()
    ev, releases, tids = threading.Event(), [], []
    try:
        owner = db.submit_owned(held(ev, result=3), on_finished=lambda: (releases.append(1),
                                                                          tids.append(threading.get_ident())))
        caller = asyncio.create_task(through_shield(owner))
        await asyncio.sleep(0.02)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        assert releases == []
        ev.set()
        assert await owner == 3
        assert releases == [1] and tids == [threading.get_ident()]
    finally:
        ev.set()
        await db.close()


async def test_owner_cancel_while_queued_defers_release():
    db = await _db()
    gate0, ev1, log, order = threading.Event(), threading.Event(), [], []
    errors = _capture_loop_errors()
    try:
        blocker = db.submit(held(gate0, log=log, name="J0"))
        owner = db.submit_owned(held(ev1, log=log, name="J1"), on_finished=lambda: order.append("release"))
        await asyncio.sleep(0.02)
        owner.cancel()
        await asyncio.sleep(0.02)
        assert order == [] and log == [] and len(db._outstanding) == 2 and len(db._unreleased) == 1
        assert owner not in db._owners                               # owner gone, job still tracked
        ev1.set()
        gate0.set()
        await blocker
        await db._released_idle.wait()
        assert log == ["J0", "J1"] and order == ["release"]
        gc.collect()
        assert errors == []
    finally:
        gate0.set(); ev1.set()
        await db.close()


async def test_owner_cancel_while_running_defers_release_and_consumes_exception():
    db = await _db()
    ev, entered, order = threading.Event(), threading.Event(), []
    errors = _capture_loop_errors()
    try:
        owner = db.submit_owned(held(ev, entered, raise_exc=RuntimeError("late")),
                                on_finished=lambda: order.append("release"))
        await wait_until(entered.is_set)
        owner.cancel()
        await asyncio.sleep(0.02)
        assert order == []
        ev.set()
        await db._released_idle.wait()
        await db._idle.wait()
        assert order == ["release"]
        gc.collect()
        await asyncio.sleep(0)
        assert errors == []
    finally:
        ev.set()
        await db.close()


async def test_release_callback_failure_contained(jarvis_logs):
    db = await _db()

    def bad_release():
        raise ValueError("secret detail")
    owner = db.submit_owned(lambda c: 1, on_finished=bad_release)
    assert await asyncio.shield(owner) == 1
    assert not db._unreleased and db._released_idle.is_set()
    await db.close()
    assert "release callback failed: ValueError" in jarvis_logs.text
    assert "secret detail" not in jarvis_logs.text


async def test_unowned_cancel_before_start():
    db = await _db()
    gate0, ran = threading.Event(), []
    try:
        blocker = db.submit(held(gate0))
        f = db.submit(lambda c: ran.append(1))
        f.cancel()
        await asyncio.sleep(0.01)          # cancellation reaches the queued job on the next loop turn
        gate0.set()
        await blocker
        await db._idle.wait()
        assert ran == [] and db._accepted == db._settled
    finally:
        gate0.set()
        await db.close()


async def test_unowned_cancel_after_start_job_still_finishes_before_close():
    db = await _db()
    ev, entered, log = threading.Event(), threading.Event(), []
    real_final = db._final_close
    db._final_close = lambda: (log.append("final"), real_final())[1]
    f = db.submit(held(ev, entered, log=log, name="J1"))
    await wait_until(entered.is_set)
    f.cancel()
    closer = asyncio.create_task(db.close())
    await asyncio.sleep(0.05)
    assert not closer.done()
    ev.set()
    await closer
    assert log == ["J1", "final"]


async def test_submit_requires_loop_thread():
    db = await _db()
    try:
        with pytest.raises(AssertionError, match="event-loop thread"):
            await db.run(lambda c: db.submit(lambda c2: None))
    finally:
        await db.close()


async def test_submit_after_closing_is_rejected():
    db = await _db()
    gate0 = threading.Event()
    blocker = db.submit(held(gate0))
    closer = asyncio.create_task(db.close())
    await asyncio.sleep(0.02)
    with pytest.raises(StorageUnavailable):
        db.submit(lambda c: None)
    with pytest.raises(StorageUnavailable):
        db.submit_owned(lambda c: None, on_finished=lambda: None)
    gate0.set()
    await blocker
    await closer


async def test_submit_failure_rolls_back_counter(tmp_path):
    path = db_path_in(tmp_path)
    db = await _db(path)
    real = db._executor.submit
    fail = {"next": True}

    def flaky(*a, **k):
        if fail["next"]:
            fail["next"] = False
            raise RuntimeError("cannot schedule new futures")
        return real(*a, **k)
    db._executor.submit = flaky
    releases = []
    with pytest.raises(StorageUnavailable):
        db.submit(lambda c: 1)
    fail["next"] = True
    with pytest.raises(StorageUnavailable):
        db.submit_owned(lambda c: 1, on_finished=lambda: releases.append(1))
    assert db._accepted == db._settled == 0
    assert not db._outstanding and not db._unreleased
    assert db._idle.is_set() and db._released_idle.is_set() and releases == []
    assert await db.run(lambda c: "recovered") == "recovered"
    await db.close()
    assert not db.lock_retained and other_process_can_lock(path + ".lock")


async def test_submit_failure_between_accepted_jobs(tmp_path):
    path = db_path_in(tmp_path)
    db = await _db(path)
    ev = threading.Event()
    j1 = db.submit(held(ev, result=1))
    real = db._executor.submit
    db._executor.submit = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x"))
    with pytest.raises(StorageUnavailable):
        db.submit(lambda c: 2)
    db._executor.submit = real
    j3 = db.submit(lambda c: 3)
    ev.set()
    assert (await j1, await j3) == (1, 3)
    assert db._accepted == db._settled == 2
    await db.close()
    assert other_process_can_lock(path + ".lock")


async def test_counter_never_exceeds_accepted():
    db = await _db()
    real = db._cf_done
    violations = []

    def checked(job):
        with db._count_lock:
            if db._settled + 1 > db._accepted:
                violations.append((db._settled, db._accepted))
        real(job)
    db._cf_done = checked
    await asyncio.gather(*[db.run(lambda c: None) for _ in range(1000)])
    await db.close()
    assert violations == [] and db._accepted == db._settled == 1000


# ------------------------------------------- S4 fix: tracking follows the underlying job
async def test_cancelled_wrapper_keeps_running_job_outstanding():
    db = await _db()
    gate, entered = threading.Event(), threading.Event()
    try:
        f = db.submit(held(gate, entered, result="done"))
        job = next(iter(db._outstanding))
        await wait_until(entered.is_set)
        f.cancel()
        await asyncio.sleep(0.05)
        assert f.cancelled() and job.cf.running() and not job.cf.cancelled()
        assert len(db._outstanding) == 1 and not db._idle.is_set()      # still tracked
        assert (db._accepted, db._settled) == (1, 0)
        gate.set()
        await db._idle.wait()
        assert job.cf.result() == "done"
        assert (db._accepted, db._settled) == (1, 1) and not db._outstanding
    finally:
        gate.set()
        await db.close()


async def test_close_waits_for_cancelled_running_job_before_queueing_final_close():
    db = await _db()
    gate, entered, order = threading.Event(), threading.Event(), []
    real_final = db._final_close

    def final():
        order.append(("final_close", db._conn is not None))
        real_final()
    db._final_close = final

    def job(c):
        entered.set()
        assert gate.wait(10)
        c.execute("SELECT 1")
        order.append("job_finished_using_conn")
    f = db.submit(job)
    await wait_until(entered.is_set)
    f.cancel()
    closer = asyncio.create_task(db.close())
    await asyncio.sleep(0.05)
    assert not closer.done() and not db._idle.is_set()
    assert db._executor._work_queue.qsize() == 0          # final close NOT queued yet
    gate.set()
    await closer
    assert order == ["job_finished_using_conn", ("final_close", True)]
    assert db._conn_closed and db._accepted == db._settled == 1


def _counting_cf_done(db):
    calls = {}
    real = db._cf_done

    def counted(job):
        calls[job] = calls.get(job, 0) + 1           # keyed by the object: ids can be reused
        real(job)
    db._cf_done = counted
    return calls


def _complete_before_registration(db):
    """Make executor.submit return only once the job has finished, so every
    done-callback is registered on an already-complete future."""
    real = db._executor.submit

    def submit_and_wait(*a, **k):
        cf = real(*a, **k)
        concurrent.futures.wait([cf])
        return cf
    db._executor.submit = submit_and_wait
    return real


@pytest.mark.parametrize("already_done", [False, True])
async def test_settled_exactly_once_for_every_outcome(already_done):
    db = await _db()
    calls = _counting_cf_done(db)
    try:
        if already_done:
            _complete_before_registration(db)
        # success and worker exception, unowned and owned
        assert await db.run(lambda c: 1) == 1
        with pytest.raises(ZeroDivisionError):
            await db.run(lambda c: 1 / 0)
        releases = []
        assert await asyncio.shield(db.submit_owned(lambda c: 2, on_finished=lambda: releases.append(1))) == 2
        with pytest.raises(ZeroDivisionError):
            await asyncio.shield(db.submit_owned(lambda c: 1 / 0, on_finished=lambda: releases.append(1)))
        assert releases == [1, 1]
        await db._idle.wait()
        assert set(calls.values()) == {1} and len(calls) == 4
        assert db._accepted == db._settled == 4 and not db._outstanding
    finally:
        await db.close()


async def test_settled_exactly_once_for_cancellations():
    db = await _db()
    calls = _counting_cf_done(db)
    gate0, gate1, entered1 = threading.Event(), threading.Event(), threading.Event()
    ran = []
    try:
        blocker = db.submit(held(gate0))                              # occupies the worker
        queued = db.submit(lambda c: ran.append("queued"))
        queued.cancel()                                               # cancelled before it starts
        await asyncio.sleep(0.02)
        gate0.set()
        await blocker
        running = db.submit(held(gate1, entered1))
        await wait_until(entered1.is_set)
        running.cancel()                                              # wrapper cancelled while running
        await asyncio.sleep(0.02)
        assert not db._idle.is_set() and len(db._outstanding) == 1
        gate1.set()
        await db._idle.wait()
        assert ran == [] and set(calls.values()) == {1} and len(calls) == 3
        assert db._accepted == db._settled == 3
    finally:
        gate0.set(); gate1.set()
        await db.close()


async def test_idle_never_set_while_any_worker_job_runs():
    db = await _db()
    gate, entered = threading.Event(), threading.Event()
    observed = []
    try:
        owner = db.submit_owned(held(gate, entered), on_finished=lambda: None)
        f = db.submit(lambda c: None)                                 # queued behind it
        await wait_until(entered.is_set)
        owner.cancel()
        f.cancel()
        for _ in range(10):
            await asyncio.sleep(0.005)
            observed.append(db._idle.is_set())
        assert observed == [False] * 10
        gate.set()
        await db._idle.wait()
        await db._released_idle.wait()
        assert db._accepted == db._settled == 2
    finally:
        gate.set()
        await db.close()


async def test_job_settled_runs_on_loop_thread():
    db = await _db()
    loop_tid, tids = threading.get_ident(), []
    real = db._job_settled
    db._job_settled = lambda job: (tids.append(threading.get_ident()), real(job))
    try:
        await db.run(lambda c: None)
        with pytest.raises(ZeroDivisionError):
            await db.run(lambda c: 1 / 0)
        gate = threading.Event()
        blocker = db.submit(held(gate))
        q = db.submit(lambda c: None)
        q.cancel()                                                    # settled from the loop thread
        await asyncio.sleep(0.02)
        gate.set()
        await blocker
        await db._idle.wait()
        assert len(tids) == 4 and set(tids) == {loop_tid}
    finally:
        await db.close()


def test_cf_done_after_event_loop_closed_is_safe(jarvis_logs):
    db = Database(Settings())
    closed = asyncio.new_event_loop()
    closed.close()
    db._loop = closed
    db._accepted = 1
    job = object()
    db._cf_done(job)                                                  # must not raise
    assert db._settled == 1
    db._executor.shutdown(wait=True)


# ------------------------------------------- Finding 2 + owner cancelled before its first step
def _fail_owner_task_once(monkeypatch, db, exc):
    """Make loop.create_task raise once, only for the database's owner task."""
    loop = db._loop
    real = loop.create_task
    armed = {"on": True}

    def create_task(coro, *a, **k):
        if armed["on"] and k.get("name") == "jarvis-db-owner":
            armed["on"] = False
            raise exc
        return real(coro, *a, **k)
    monkeypatch.setattr(loop, "create_task", create_task)


def _recorder():
    order, tids = [], []

    def on_finished():
        order.append("release")
        tids.append(threading.get_ident())
    return order, tids, on_finished


def _no_never_awaited(caught):
    return not [w for w in caught if "never awaited" in str(w.message)]


async def _assert_clean_shutdown(db, errors):
    await asyncio.wait_for(db.close(), 5)                         # must not hang
    assert not db._unreleased and not db._outstanding and db._accepted == db._settled
    gc.collect()
    await asyncio.sleep(0)
    assert errors == []


async def test_owner_task_creation_failure_job_queued(monkeypatch):
    db = await _db()
    errors = _capture_loop_errors()
    gate0 = threading.Event()
    order, tids, on_finished = _recorder()
    blocker = db.submit(held(gate0))
    _fail_owner_task_once(monkeypatch, db, RuntimeError("no task"))
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        fut = db.submit_owned(lambda c: (order.append("job"), 5)[1], on_finished=on_finished)
        gc.collect()
    assert _no_never_awaited(caught)
    await asyncio.sleep(0.02)
    assert order == [] and len(db._unreleased) == 1                # queued: nothing released yet
    gate0.set()
    await blocker
    assert await fut == 5
    order.append("resumed")
    assert order == ["job", "release", "resumed"] and tids == [threading.get_ident()]
    await _assert_clean_shutdown(db, errors)


async def test_owner_task_creation_failure_job_running(monkeypatch):
    db = await _db()
    errors = _capture_loop_errors()
    gate, entered = threading.Event(), threading.Event()
    order, tids, on_finished = _recorder()
    _fail_owner_task_once(monkeypatch, db, RuntimeError("no task"))
    fut = db.submit_owned(held(gate, entered, log=order, name="job", result=6), on_finished=on_finished)
    await wait_until(entered.is_set)
    await asyncio.sleep(0.02)
    assert order == []                                             # running: nothing released yet
    gate.set()
    assert await fut == 6
    order.append("resumed")
    assert order == ["job", "release", "resumed"] and tids == [threading.get_ident()]
    await _assert_clean_shutdown(db, errors)


async def test_owner_task_creation_failure_worker_raises(monkeypatch):
    db = await _db()
    errors = _capture_loop_errors()
    order, tids, on_finished = _recorder()

    def failing(c):
        c.execute("BEGIN IMMEDIATE")
        c.execute("INSERT INTO conversations VALUES (?, 't', 1, 1)", ("e" * 32,))
        raise ValueError("worker failed")
    _fail_owner_task_once(monkeypatch, db, RuntimeError("no task"))
    fut = db.submit_owned(failing, on_finished=on_finished)
    with pytest.raises(ValueError):
        await fut
    order.append("caller saw exception")
    assert order == ["release", "caller saw exception"] and tids == [threading.get_ident()]
    assert await db.run(lambda c: c.execute("SELECT count(*) FROM conversations").fetchone()[0]) == 0
    await _assert_clean_shutdown(db, errors)


async def test_owner_task_creation_failure_keyboardinterrupt(monkeypatch):
    db = await _db()
    errors = _capture_loop_errors()
    gate, entered = threading.Event(), threading.Event()
    order, tids, on_finished = _recorder()
    _fail_owner_task_once(monkeypatch, db, KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):                         # not swallowed
        db.submit_owned(held(gate, entered, log=order, name="job"), on_finished=on_finished)
    await wait_until(entered.is_set)
    assert order == []                                             # database still owns the release
    gate.set()
    await db._released_idle.wait()
    assert order == ["job", "release"] and tids == [threading.get_ident()]
    await _assert_clean_shutdown(db, errors)


async def test_fallback_caller_cancel_does_not_release_early(monkeypatch):
    db = await _db()
    errors = _capture_loop_errors()
    gate, entered = threading.Event(), threading.Event()
    order, tids, on_finished = _recorder()
    _fail_owner_task_once(monkeypatch, db, RuntimeError("no task"))
    fut = db.submit_owned(held(gate, entered, log=order, name="job"), on_finished=on_finished)
    caller = asyncio.create_task(through_shield(fut))
    await wait_until(entered.is_set)
    caller.cancel()
    fut.cancel()                                                   # even cancelling the returned future
    with pytest.raises(asyncio.CancelledError):
        await caller
    await asyncio.sleep(0.02)
    assert order == [] and len(db._unreleased) == 1                # job still running: no release
    gate.set()
    await db._released_idle.wait()
    assert order == ["job", "release"] and tids == [threading.get_ident()]
    await _assert_clean_shutdown(db, errors)


async def test_submit_owned_failure_before_acceptance_caller_owns_release():
    db = await _db()
    releases = []
    real = db._executor.submit

    def failing(*a, **k):
        raise RuntimeError("cannot schedule new futures")
    db._executor.submit = failing
    try:
        with pytest.raises(StorageUnavailable):                    # ⇔ not accepted
            db.submit_owned(lambda c: 1, on_finished=lambda: releases.append(1))
    finally:
        db._executor.submit = real
    assert releases == [] and not db._unreleased and not db._owners
    assert db._accepted == db._settled == 0
    await asyncio.wait_for(db.close(), 5)


def test_submit_owned_refuses_on_closed_loop():
    db = Database(Settings())
    closed = asyncio.new_event_loop()
    closed.close()
    db._loop, db._loop_tid = closed, threading.get_ident()
    with pytest.raises(StorageUnavailable):
        db.submit_owned(lambda c: 1, on_finished=lambda: None)
    assert db._accepted == 0 and not db._unreleased
    db._executor.shutdown(wait=True)


async def test_owner_cancelled_before_first_step_job_queued():
    db = await _db()
    errors = _capture_loop_errors()
    gate0 = threading.Event()
    order, tids, on_finished = _recorder()
    blocker = db.submit(held(gate0))
    owner = db.submit_owned(lambda c: order.append("job"), on_finished=on_finished)
    owner.cancel()                                                 # before the task's first step
    await asyncio.sleep(0.02)
    assert owner.cancelled() and order == [] and len(db._unreleased) == 1
    gate0.set()
    await blocker
    await db._released_idle.wait()
    assert order == ["job", "release"] and tids == [threading.get_ident()]
    await _assert_clean_shutdown(db, errors)


async def test_owner_cancelled_before_first_step_job_completed():
    db = await _db()
    errors = _capture_loop_errors()
    order, tids, on_finished = _recorder()
    owner = db.submit_owned(lambda c: order.append("job"), on_finished=on_finished)
    owner.cancel()                                                 # before the task's first step
    job = next(iter(db._unreleased))
    concurrent.futures.wait([job.cf])                              # the job finishes first
    assert order == ["job"]
    await db._released_idle.wait()
    assert owner.cancelled() and order == ["job", "release"] and tids == [threading.get_ident()]
    await _assert_clean_shutdown(db, errors)


async def test_owner_cancelled_after_start_releases_exactly_once():
    db = await _db()
    errors = _capture_loop_errors()
    gate, entered = threading.Event(), threading.Event()
    calls = []
    real_release = db._release
    db._release = lambda job: (calls.append(job), real_release(job))[1]
    order, tids, on_finished = _recorder()
    owner = db.submit_owned(held(gate, entered), on_finished=on_finished)
    await wait_until(entered.is_set)
    await asyncio.sleep(0)                                         # owner has started
    owner.cancel()
    await asyncio.sleep(0.02)
    assert order == []
    gate.set()
    await db._released_idle.wait()
    await asyncio.sleep(0.02)
    assert order == ["release"] and tids == [threading.get_ident()]
    assert len(calls) == 2                                         # _own and _owner_done both asked...
    await _assert_clean_shutdown(db, errors)                       # ...but on_finished ran once


async def test_owned_normal_paths_unchanged():
    db = await _db()
    order = []
    owner = db.submit_owned(lambda c: 1, on_finished=lambda: order.append("release"))
    assert isinstance(owner, asyncio.Task)                         # normal path still returns the owner task
    assert await asyncio.shield(owner) == 1
    order.append("resumed")
    assert order == ["release", "resumed"] and not db._owners
    await asyncio.wait_for(db.close(), 5)
