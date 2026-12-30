"""Per-session event log: dialogs, downloads, file choosers, popups and crashes, in order."""

import asyncio
import time
import weakref
from collections import deque
from dataclasses import dataclass
from itertools import islice
from uuid import uuid4


class _Subscribers:
    """Each registration owns one slot, even for the same callable."""

    def __init__(self):
        self._slots = {}

    def add(self, callback):
        token = object()
        self._slots[token] = callback
        owner = weakref.ref(self)

        def release():
            if (current := owner()) is not None:
                current._slots.pop(token, None)

        return release

    def __iter__(self):
        return iter(tuple(self._slots.values()))


@dataclass(frozen=True)
class DownloadEvent:
    """A session observation. Pair starts and finishes by download_id, never by filename."""
    seq: int
    time: float
    download_id: str
    source: str
    state: str
    tab: int | None
    filename: str | None
    url: str | None
    received_bytes: int | None
    path: str | None


@dataclass(frozen=True, slots=True)
class FileRequest:
    """One intercepted file question. The page supplies accept as an untrusted hint."""
    request_id: str
    stream_id: str
    seq: int
    target_id: str | None
    tab: int | None
    multiple: bool
    directory: bool
    accept: str


@dataclass(frozen=True, slots=True)
class Observation:
    """Metadata only. Page content and local file paths stay out of the stream."""
    seq: int
    observed_at: float
    event_time: float | None
    type: str
    target_id: str | None
    tab: int | None
    state: str | None
    download_id: str | None


@dataclass(frozen=True, slots=True)
class ObservationBatch:
    stream_id: str
    cursor: int
    missed: int
    terminal: str | None
    items: tuple[Observation, ...]


class EventLog:
    def __init__(self, maxlen=500, *, start=0):
        self._items = deque(maxlen=maxlen)
        self._observations = deque(maxlen=maxlen)
        self._seq = start
        self._start = start
        self._waiters = {}
        self._ignored_kind = None
        self._oldest_cursor = start
        self.stream_id = uuid4().hex
        self.terminal = None

    @property
    def last(self):
        return self._seq

    def _wake(self, kind=None):
        if not self._waiters:
            return
        evicted_through = self.last - len(self._observations)
        # After a wake, every remaining reader ignores this kind until it loses
        # history. Cancellations can only move the oldest cursor forward.
        if kind is not None and kind == self._ignored_kind and evicted_through <= self._oldest_cursor:
            return
        self._ignored_kind = kind
        self._oldest_cursor = self.last
        for fut, (kinds, cursor) in tuple(self._waiters.items()):
            # A gap is observable even when the triggering event is filtered out.
            if kind is not None and kinds and cursor >= evicted_through and kind not in kinds:
                self._oldest_cursor = min(self._oldest_cursor, cursor)
                continue
            del self._waiters[fut]
            if not fut.done():
                fut.set_result(None)

    def _record(self, kind, *, tab=None, target_id=None, state=None, download_id=None, event_time=None):
        if self.terminal is not None:
            return
        self._seq += 1
        observed_at = time.time()
        self._observations.append(Observation(
            self._seq, observed_at, event_time, kind,
            target_id if isinstance(target_id, str) else None,
            tab if type(tab) is int else None,
            state if isinstance(state, str) else None,
            download_id if isinstance(download_id, str) else None,
        ))
        self._wake(kind)
        return observed_at

    def emit(self, type, **data):
        observed = self._record(type, tab=data.get("tab"), target_id=data.get("target_id"),
                                state=data.get("state"), download_id=data.get("download_id"))
        if observed is None:
            return data
        event = {"seq": self._seq, "time": round(observed, 3), "type": type, **data}
        self._items.append(event)
        return event

    def since(self, seq=0, types=None):
        return [e for e in self._items if e["seq"] > seq and (not types or e["type"] in types)]

    async def _wait(self, remaining, kinds=None, cursor=0):
        fut = asyncio.get_running_loop().create_future()
        self._ignored_kind = None
        self._waiters[fut] = (kinds, cursor)
        try:
            # wait_for can swallow cancellation on Python 3.10 when emit
            # completes the future in the same loop turn (CPython #86296).
            await asyncio.wait({fut}, timeout=remaining)
        finally:
            self._waiters.pop(fut, None)
            fut.cancel()

    async def wait(self, seq=0, types=None, timeout=30.0):
        """Return retained matches after seq, or [] on timeout or end of stream."""
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            found = self.since(seq, types)
            remaining = deadline - loop.time()
            if found or remaining <= 0 or self.terminal is not None:
                return found
            await self._wait(remaining)

    async def read(self, *, after=0, stream_id=None, types=None, timeout=0.0) -> ObservationBatch:
        """Read immutable metadata after a cursor. Loss and shutdown bypass the type filter."""
        if stream_id is not None and stream_id != self.stream_id:
            raise ValueError("different event stream; refresh session state and start a new cursor")
        if type(after) is not int or (after != 0 and not self._start <= after <= self.last):
            raise ValueError("after must be an integer cursor in this stream")
        if type(timeout) not in (int, float) or not 0 <= timeout < float("inf"):
            raise ValueError("timeout must be finite and nonnegative")
        if types is not None and (not isinstance(types, (list, tuple, set, frozenset))
                                  or not all(isinstance(kind, str) for kind in types)):
            raise ValueError("types must be a collection of event names")
        kinds = frozenset(types or ())
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        while True:
            pending = self.last - max(after, self._start)
            missed = max(0, pending - len(self._observations))
            # Unlike legacy rows, observations have contiguous sequence numbers.
            items: tuple[Observation, ...]
            if not pending:
                items = ()
            elif pending >= len(self._observations):
                items = tuple(self._observations)
            else:
                items = tuple(islice(reversed(self._observations), pending))[::-1]
            if kinds:
                items = tuple(e for e in items if e.type in kinds)
            remaining = deadline - loop.time()
            if items or missed or remaining <= 0 or self.terminal is not None:
                return ObservationBatch(self.stream_id, self.last, missed, self.terminal, items)
            await self._wait(remaining, kinds, max(after, self._start))

    def finish(self, reason):
        if self.terminal is None:
            self.terminal = reason
            self._wake()

    def clear(self):
        self._items.clear()
        self._observations.clear()
        self._wake()
