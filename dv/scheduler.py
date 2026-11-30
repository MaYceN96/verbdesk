"""Bounded FIFO desktop admission plus a crash-released cross-process lock.

The service queue is FIFO. Separate local entry processes share an OS file lock;
OS arbitration across processes does not promise FIFO. Never release while an
upstream operation is still running, even if its client has disconnected.
"""
from __future__ import annotations
import os
import threading
import time
from collections import deque
from pathlib import Path
from .errors import VerbError


class DesktopQueue:
    def __init__(self, capacity=64, wait_seconds=30.0, lock_path=None):
        self.capacity = capacity
        self.wait_seconds = wait_seconds
        self.path = Path(lock_path or Path(os.environ.get('LOCALAPPDATA', str(Path.home()))) / 'desktop-verbs' / 'desktop.lock')
        self._cv = threading.Condition()
        self._waiting = deque()
        self._owner = None
        self._depth = 0
        self._file = None
        self._stats = {'admitted': 0, 'rejected': 0, 'cancelled': 0, 'timed_out': 0,
                       'wait_seconds_total': 0.0, 'held_seconds_total': 0.0}
        self._held_since = None

    def acquire(self, blocking=True, timeout: float=-1, cancel=None):
        ident = threading.get_ident()
        started = time.monotonic()
        deadline = time.monotonic() + (self.wait_seconds if timeout < 0 else timeout)
        ticket = object()
        with self._cv:
            if self._owner == ident:
                self._depth += 1
                return True
            if len(self._waiting) >= self.capacity:
                self._stats['rejected'] += 1
                raise VerbError('denied', 'desktop queue full', retry_after_ms=500)
            self._waiting.append(ticket)
        file = None
        try:
            while True:
                with self._cv:
                    if cancel is not None and cancel.is_set():
                        self._stats['cancelled'] += 1
                        raise VerbError('denied', 'desktop request cancelled')
                    if self._waiting[0] is ticket and self._owner is None:
                        self.path.parent.mkdir(parents=True, exist_ok=True)
                        if file is None:
                            file = self.path.open('a+b')
                            if file.seek(0, 2) == 0:
                                file.write(b'0'); file.flush()
                        file.seek(0)
                        try:
                            if os.name == 'nt':
                                import msvcrt
                                msvcrt.locking(file.fileno(), msvcrt.LK_NBLCK, 1)
                            else:
                                import fcntl
                                fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        except OSError:
                            pass
                        else:
                            self._waiting.popleft()
                            self._owner, self._depth, self._file = ident, 1, file
                            self._held_since = time.monotonic()
                            self._stats['admitted'] += 1
                            self._stats['wait_seconds_total'] += self._held_since - started
                            file = None
                            return True
                    if not blocking or time.monotonic() >= deadline:
                        self._stats['timed_out'] += 1
                        return False
                    self._cv.wait(min(.05, max(0, deadline-time.monotonic())))
        finally:
            if file is not None:
                file.close()
            with self._cv:
                if ticket in self._waiting:
                    self._waiting.remove(ticket)
                self._cv.notify_all()

    def release(self):
        with self._cv:
            if self._owner != threading.get_ident():
                raise RuntimeError('desktop lease is owned by another thread')
            self._depth -= 1
            if self._depth:
                return
            self._file.close()  # OS releases lock also on process death
            self._stats['held_seconds_total'] += time.monotonic() - (self._held_since or time.monotonic())
            self._held_since = None
            self._file = None
            self._owner = None
            self._cv.notify_all()

    def __enter__(self):
        if not self.acquire():
            raise VerbError('timeout', 'desktop queue wait timed out')
        return self

    def __exit__(self, *exc):
        self.release()

    def describe(self):
        with self._cv:
            return {'active': self._owner is not None, 'waiting': len(self._waiting),
                    'capacity': self.capacity, 'wait_seconds': self.wait_seconds,
                    'active_seconds': round(time.monotonic() - self._held_since, 3) if self._held_since else 0,
                    **self._stats}


# One queue per process; all processes use the same per-user OS lock.
DESKTOP_QUEUE = DesktopQueue()
# Everything that can observe/mutate provider snapshot state or foreground goes
# through the lease. Metadata-only requests and gateway shell bypass it.
INDEPENDENT_VERBS = frozenset({'provider.install', 'provider.health', 'permissions', 'skills'})
