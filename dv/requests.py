"""Thread-safe, bounded in-process request history; no worker threads.

Integration::

    store = RequestStore(max_records=256, ttl_seconds=300)
    record = store.create(caller, verb)      # detached dict; record['id']
    token = store.cancellation(record['id'], external=disconnected.is_set)
    # Pass token as App's _cancel. At actual admission (not HTTP dispatch):
    if token.mark_running():               # False means do not execute
        result = app.call(verb, _cancel=token)
        store.finish(record['id'], result)

``get(id, caller)``, ``cancel(id, caller)``, ``list(caller)`` and
``stats(caller)`` are caller-scoped. Missing AND foreign ids raise KeyError.
``mark_running``, ``finish`` and ``cancellation`` are trusted worker APIs.
CancellationToken offers Event-style set/is_set/wait (no clear), combines an
optional disconnect predicate, and latches cancellation. Polling or waiting
observes disconnects; this module starts no monitoring thread.

Queued cancellation is terminal and prevents admission. Running cancellation
only sets cancellation_requested: it never releases a lease or claims execution
stopped. finish uses result['ok'] to choose succeeded/failed even if cancellation
was requested. A worker that KNOWS nothing executed can pass executed=False;
only then may a cancelled running request finish as cancelled. Queued failures
can finish without admission. Terminal finish is idempotent; a queued cancelled
record may retain the first eventual result without changing its state/time.

Results and snapshots are deep-copied. Results must be deepcopy-compatible
receipt dictionaries. Timestamps are Unix seconds; durations and expiry use a
monotonic clock. queue_ms is time to admission (or queued completion), and
execution_ms is time from admission through completion. TTL begins at terminal
completion. All public store operations lazily evict expired terminal records;
capacity pressure evicts the oldest terminal record, never queued/running work.
Capacity bounds record count, not receipt bytes. Full active stores raise
RequestCapacityError. stats describes retained caller records, not lifetime
counters. The store does not own, acquire, or release scheduler leases.
"""
from __future__ import annotations

import copy
import math
import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable


TERMINAL_STATES = frozenset({'succeeded', 'failed', 'cancelled'})


class RequestCapacityError(RuntimeError):
    """All retained slots are occupied by active requests."""


@dataclass
class _Record:
    id: str
    caller: str
    verb: str
    created_at: float
    created_mono: float
    state: str = 'queued'
    started_at: float | None = None
    started_mono: float | None = None
    finished_at: float | None = None
    finished_mono: float | None = None
    result: dict[str, Any] | None = None
    cancel: threading.Event = field(default_factory=threading.Event)


class CancellationToken:
    """Event-compatible cancellation plus an atomic admission hook."""

    def __init__(self, store: RequestStore, request_id: str,
                 event: threading.Event, external: Callable[[], bool] | None):
        self._store, self._id, self._event = store, request_id, event
        self._external = external

    def set(self) -> None:
        self._store._cancel_token(self._id, self._event)

    def is_set(self) -> bool:
        if not self._event.is_set() and self._external is not None and self._external():
            self.set()
        return self._event.is_set()

    def wait(self, timeout: float | None = None) -> bool:
        if self._external is None:
            return self._event.wait(timeout)
        deadline = None if timeout is None else time.monotonic() + max(0, timeout)
        while not self.is_set():
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                return False
            self._event.wait(.05 if remaining is None else min(.05, remaining))
        return True

    def mark_running(self) -> bool:
        return False if self.is_set() else self._store.mark_running(self._id)


class RequestStore:
    def __init__(self, max_records: int = 256, ttl_seconds: float = 300, *,
                 clock: Callable[[], float] = time.monotonic,
                 wall_clock: Callable[[], float] = time.time):
        if isinstance(max_records, bool) or not isinstance(max_records, int) or max_records < 1:
            raise ValueError('max_records must be a positive integer')
        if not math.isfinite(ttl_seconds) or ttl_seconds < 0:
            raise ValueError('ttl_seconds must be finite and nonnegative')
        self.max_records, self.ttl_seconds = max_records, ttl_seconds
        self._clock, self._wall_clock = clock, wall_clock
        self._lock = threading.Lock()
        self._records: dict[str, _Record] = {}

    def _prune(self) -> None:
        now = self._clock()
        for rid, record in tuple(self._records.items()):
            if record.finished_mono is not None and now - record.finished_mono >= self.ttl_seconds:
                del self._records[rid]

    def _find(self, request_id: str, caller: str | None = None) -> _Record:
        record = self._records.get(request_id)
        if record is None or (caller is not None and record.caller != caller):
            raise KeyError(request_id)
        return record

    def _snapshot(self, record: _Record) -> dict[str, Any]:
        now = record.finished_mono if record.finished_mono is not None else self._clock()
        queued_end = record.started_mono if record.started_mono is not None else now
        return {'id': record.id, 'caller': record.caller, 'verb': record.verb,
                'state': record.state, 'cancellation_requested': record.cancel.is_set(),
                'created_at': record.created_at, 'started_at': record.started_at,
                'finished_at': record.finished_at,
                'queue_ms': max(0, (queued_end - record.created_mono) * 1000),
                'execution_ms': 0 if record.started_mono is None else max(0, (now - record.started_mono) * 1000),
                'result': copy.deepcopy(record.result)}

    def create(self, caller: str, verb: str) -> dict[str, Any]:
        if not isinstance(caller, str) or not caller or not isinstance(verb, str) or not verb:
            raise ValueError('caller and verb must be nonempty strings')
        with self._lock:
            self._prune()
            if len(self._records) >= self.max_records:
                terminal = [r for r in self._records.values() if r.finished_mono is not None]
                if not terminal:
                    raise RequestCapacityError('request capacity reached')
                del self._records[min(terminal, key=lambda r: r.finished_mono if r.finished_mono is not None else math.inf).id]
            record = _Record(uuid.uuid4().hex, caller, verb, self._wall_clock(), self._clock())
            self._records[record.id] = record
            return self._snapshot(record)

    def get(self, request_id: str, caller: str) -> dict[str, Any]:
        with self._lock:
            self._prune()
            # Never treat a caller-supplied None as the worker API bypass.
            record = self._find(request_id)
            if record.caller != caller:
                raise KeyError(request_id)
            return self._snapshot(record)

    def list(self, caller: str) -> list[dict[str, Any]]:
        with self._lock:
            self._prune()
            return [self._snapshot(r) for r in self._records.values() if r.caller == caller]

    def stats(self, caller: str) -> dict[str, int]:
        with self._lock:
            self._prune()
            counts: dict[str, int] = dict.fromkeys(('queued', 'running', 'succeeded', 'failed', 'cancelled'), 0)
            records = [r for r in self._records.values() if r.caller == caller]
            for record in records:
                counts[record.state] += 1
            return {'total': len(records), **counts,
                    'cancellation_requested': sum(r.cancel.is_set() for r in records)}

    def _complete(self, record: _Record, state: str) -> None:
        record.state = state
        record.finished_at, record.finished_mono = self._wall_clock(), self._clock()

    def _cancel(self, record: _Record) -> None:
        if record.state not in TERMINAL_STATES:
            record.cancel.set()
            if record.state == 'queued':
                self._complete(record, 'cancelled')

    def cancel(self, request_id: str, caller: str) -> dict[str, Any]:
        with self._lock:
            self._prune()
            record = self._find(request_id)
            if record.caller != caller:
                raise KeyError(request_id)
            self._cancel(record)
            return self._snapshot(record)

    def _cancel_token(self, request_id: str, event: threading.Event) -> None:
        with self._lock:
            self._prune()
            record = self._records.get(request_id)
            if record is not None:
                self._cancel(record)
            else:
                event.set()  # An evicted cancelled token must still prevent admission.

    def cancellation(self, request_id: str, external: Callable[[], bool] | None = None) -> CancellationToken:
        with self._lock:
            self._prune()
            record = self._find(request_id)
            return CancellationToken(self, request_id, record.cancel, external)

    def mark_running(self, request_id: str) -> bool:
        with self._lock:
            self._prune()
            record = self._find(request_id)
            if record.state != 'queued':
                return False
            record.state = 'running'
            record.started_at, record.started_mono = self._wall_clock(), self._clock()
            return True

    def finish(self, request_id: str, result: dict[str, Any], *,
               executed: bool | None = None) -> dict[str, Any]:
        retained = copy.deepcopy(result)
        with self._lock:
            self._prune()
            record = self._find(request_id)
            if record.state in TERMINAL_STATES:
                if record.state == 'cancelled' and record.result is None:
                    record.result = retained
                return self._snapshot(record)
            did_execute = record.started_mono is not None if executed is None else executed
            if did_execute and record.started_mono is None:
                raise ValueError('mark_running must precede execution')
            state = ('cancelled' if record.cancel.is_set() and not did_execute
                     else 'succeeded' if retained.get('ok') else 'failed')
            record.result = retained
            self._complete(record, state)
            return self._snapshot(record)
