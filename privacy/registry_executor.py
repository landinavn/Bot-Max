"""Bounded, priority-aware execution of local SQLite operations."""

import asyncio
from collections import deque
from concurrent.futures import Future
from functools import partial
import os
from threading import Condition, Lock, Thread

from .errors import RegistryUnavailable


class RegistryBusy(RegistryUnavailable):
    pass


class RegistryExecutor:
    def __init__(self, *, normal_limit=4, withdrawal_limit=4):
        self._limits = (normal_limit, withdrawal_limit)
        self._queues = (deque(), deque())
        self._ready = Condition()
        self._closing = False
        self._prioritizing = False
        self._thread = Thread(target=self._work, name='privacy-sqlite', daemon=True)
        self._thread.start()

    def submit(self, function, *args, priority=False, **kwargs):
        future = Future()
        with self._ready:
            queue = self._queues[priority]
            if self._closing or len(queue) >= self._limits[priority]:
                raise RegistryBusy('Privacy operation queue is unavailable.')
            queue.append((future, partial(function, *args, **kwargs)))
            self._ready.notify()
        return future

    async def run(self, function, *args, priority=False, **kwargs):
        future = asyncio.wrap_future(self.submit(function, *args, priority=priority, **kwargs))
        if not priority:
            return await future
        try:
            return await asyncio.shield(future)
        except asyncio.CancelledError:
            future.add_done_callback(lambda result: result.exception() if not result.cancelled() else None)
            raise

    def withdrawal_pending(self):
        with self._ready:
            return self._prioritizing or bool(self._queues[True])

    def _work(self):
        while True:
            with self._ready:
                self._ready.wait_for(lambda: any(self._queues) or self._closing)
                self._prioritizing = bool(self._queues[True])
                queue = self._queues[self._prioritizing]
                if not queue:
                    return
                future, function = queue.popleft()
            if future.set_running_or_notify_cancel():
                try:
                    future.set_result(function())
                except BaseException as error:
                    future.set_exception(error)
            with self._ready:
                self._prioritizing = False

    def close(self):
        with self._ready:
            self._closing = True
            self._ready.notify()
        self._thread.join()


_synthetic = None
_synthetic_lock = Lock()


async def run_synthetic(function, *args, **kwargs):
    global _synthetic
    with _synthetic_lock:
        if _synthetic is None:
            _synthetic = RegistryExecutor()
    return await _synthetic.run(function, *args, **kwargs)


def _reset_synthetic():
    global _synthetic, _synthetic_lock
    _synthetic = None
    _synthetic_lock = Lock()


os.register_at_fork(after_in_child=_reset_synthetic)
