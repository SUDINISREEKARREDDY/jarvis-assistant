"""Locks and task ownership on the event loop (design §10.1, §10.3, revisions 6–8).

* ``KeyedGate``: a non-waiting check-and-set lock per key. Used as the
  per-conversation lock (``ConversationGate``: held by an open session on that
  conversation, or by a rename/delete job) and as the per-session turn lock
  (held while a reply is generated or a save decision runs). It only runs on
  the event-loop thread and asserts that, so nothing interleaves between the
  check and the set.
* ``TurnRunner``: chat turns and save decisions run as their own tasks with a
  strong reference, so a client disconnect (handler cancelled) never cancels
  them; shutdown drains them.
* ``run_owned``: rename/delete hold the conversation lock until their database
  job has finished, even if the request is cancelled.
"""
from __future__ import annotations

import asyncio
import logging
import threading
from typing import Any, Callable, Dict, Optional, Set

from backend.errors import APIError, api_error

log = logging.getLogger("jarvis.concurrency")


class KeyedGate:
    def __init__(self) -> None:
        self._holders: Dict[str, str] = {}
        self._loop_tid = threading.get_ident()           # created on the event loop

    def _assert_loop_thread(self) -> None:
        if threading.get_ident() != self._loop_tid:
            raise AssertionError("must be called on the event-loop thread")

    def try_acquire(self, key: str, kind: str) -> bool:
        self._assert_loop_thread()
        if key in self._holders:
            return False
        self._holders[key] = kind
        return True

    def release(self, key: str, kind: str) -> None:
        self._assert_loop_thread()
        held = self._holders.pop(key, None)
        if held != kind:
            raise AssertionError("released a lock that was not held with this kind")

    def held(self, key: str) -> Optional[str]:
        self._assert_loop_thread()
        return self._holders.get(key)

    def __len__(self) -> int:
        return len(self._holders)


ConversationGate = KeyedGate
SessionLocks = KeyedGate


class TurnRunner:
    def __init__(self) -> None:
        self._tasks: Set[asyncio.Task] = set()
        self._orphaned: Set[asyncio.Task] = set()

    def start(self, coro: Any, name: str = "jarvis-turn") -> asyncio.Task:
        t = asyncio.create_task(coro, name=name)     # copies contextvars: logs keep the request ID
        self._tasks.add(t)                           # strong reference until it finishes
        t.add_done_callback(self._done)
        return t

    def mark_orphaned(self, t: asyncio.Task) -> None:
        if not t.done():
            self._orphaned.add(t)

    def _done(self, t: asyncio.Task) -> None:
        self._tasks.discard(t)
        orphan = t in self._orphaned
        self._orphaned.discard(t)
        if t.cancelled():
            log.warning("%s task cancelled", t.get_name())
            return
        exc = t.exception()                          # always collected: no "never retrieved"
        if orphan:
            log.info("%s finished after the client left: %s", t.get_name(),
                     "ok" if exc is None else type(exc).__name__)

    @property
    def active(self) -> int:
        return len(self._tasks)

    async def drain(self, timeout: float) -> None:
        if not self._tasks:
            return
        _done, pending = await asyncio.wait(set(self._tasks), timeout=timeout)
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)   # let their finally blocks run
            log.warning("cancelled %d task(s) at shutdown after %.0f s", len(pending), timeout)


async def run_owned(gate: KeyedGate, db: Any, cid: str, kind: str,
                    fn: Callable[..., Any], *args: Any) -> Any:
    """Run a rename/delete database job while holding the conversation lock.

    409 conversation_busy if the conversation is held (open session, turn, rename or delete).
    The lock is released by the database when the job has finished, never earlier, even if the
    request handler is cancelled."""
    if not gate.try_acquire(cid, kind):
        raise api_error("conversation_busy")
    try:
        owner = db.submit_owned(fn, *args, on_finished=lambda: gate.release(cid, kind))
    except BaseException:
        gate.release(cid, kind)                       # the job was never accepted
        raise
    return await asyncio.shield(owner)


__all__ = ["APIError", "ConversationGate", "KeyedGate", "SessionLocks", "TurnRunner", "run_owned"]
