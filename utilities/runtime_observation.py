#!/usr/bin/env python3
"""Bounded reuse of small immutable projections over stable file generations.

Callers provide the complete file dependency set and a loader that performs
the real domain verification. Only immutable, bounded result projections are
retained; claims, recipients, process liveness, and transition authority do not
belong in this cache.
"""

from __future__ import annotations

from collections import OrderedDict
from dataclasses import dataclass
import os
from pathlib import Path
import threading
import time
from typing import Callable, Hashable, Iterable, TypeVar
from contextlib import contextmanager
from contextvars import ContextVar
import copy
import functools
import sys
from collections.abc import Mapping


T = TypeVar("T")


def retained_size(value, limit=None):
    """Size one owned built-in projection graph, counting shared children once.

    Functions/modules referenced as policy identities do not own their globals.
    The traversal is bounded too: an oversized candidate stops at the limit.
    """
    seen, pending, total = set(), [value], 0
    while pending:
        item = pending.pop()
        if id(item) in seen:
            continue
        seen.add(id(item))
        total += sys.getsizeof(item)
        if limit is not None and total > limit:
            return total
        kind = type(item)
        if kind in (str, bytes, int, float, bool, type(None)):
            continue
        if kind is dict:
            pending.extend(item.keys())
            pending.extend(item.values())
            continue
        if kind in (list, tuple, set, frozenset):
            pending.extend(item)
            continue
        storage = getattr(kind, '_projection_storage', None)
        if isinstance(storage, property):
            # The accessor can return a temporary tuple of stored children.
            # Its container is not retained; only those real children are.
            pending.extend(storage.__get__(item, type(item)))
        elif isinstance(item, Mapping):
            pending.extend(item.keys())
            pending.extend(item.values())
            attributes = getattr(item, '__dict__', None)
            if attributes:
                pending.append(attributes)
        elif isinstance(item, (list, tuple, set, frozenset)):
            pending.extend(item)
            attributes = getattr(item, '__dict__', None)
            if attributes:
                pending.append(attributes)
    return total


# Equal strings of different parsed files, each held once (``share_text``). JSON shares a repeated key
# only inside one document, and thousands of kept records repeat the same keys, paths and states.
_SHARED_TEXT = {}
_SHARED_TEXT_ENTRIES = 1 << 16
_SHARED_TEXT_CHARS = 256


def _drop_unshared_text():
    """Forget the strings at most one kept value still uses; those gain nothing by being here."""
    # Five references are this table's (key, value) and this loop's (list, name, call).
    kept = {text: text for text in list(_SHARED_TEXT) if sys.getrefcount(text) > 6}
    _SHARED_TEXT.clear()
    if len(kept) <= _SHARED_TEXT_ENTRIES // 2:
        _SHARED_TEXT.update(kept)


def share_text(value):
    """The same parsed JSON value, its strings shared with the equal ones other kept values hold.

    For a value a cache is about to keep. Containers are new, so the caller must be their only owner.
    """
    if len(_SHARED_TEXT) >= _SHARED_TEXT_ENTRIES:
        _drop_unshared_text()
    share = _SHARED_TEXT.setdefault

    def walk(item):
        kind = type(item)
        if kind is str:
            return share(item, item) if len(item) <= _SHARED_TEXT_CHARS else item
        if kind is dict:
            return {share(key, key) if type(key) is str else key: walk(child) for key, child in item.items()}
        if kind is list:
            return [walk(child) for child in item]
        return item
    return walk(value)


class ProjectionCache(OrderedDict):
    """LRU ownership with entry and byte charges (exact or schema-derived)."""

    def __init__(self, max_entries=32, max_bytes=512 * 1024 * 1024):
        super().__init__()
        self.max_entries, self.max_bytes = max_entries, max_bytes
        self.weights, self.bytes = {}, 0
        self.admissions = self.evictions = self.rejections = 0

    def __setitem__(self, key, value):
        self.remember(key, value)

    def remember(self, key, value, *, weight=None):
        """Admit an exact graph weight or a caller's schema-derived charge."""
        self.pop(key, None)
        if weight is None:
            weight = retained_size((key, value), self.max_bytes)
        if weight > self.max_bytes:
            self.rejections += 1
            return
        super().__setitem__(key, value)
        self.weights[key] = weight
        self.bytes += weight
        self.admissions += 1
        while len(self) > self.max_entries or self.bytes > self.max_bytes:
            self.popitem(last=False)

    def pop(self, key, default=None):
        self.bytes -= self.weights.pop(key, 0)
        return super().pop(key, default)

    def __delitem__(self, key):
        super().__delitem__(key)
        self.bytes -= self.weights.pop(key)

    def popitem(self, last=True):
        key, value = super().popitem(last=last)
        self.bytes -= self.weights.pop(key)
        self.evictions += 1
        return key, value

    def clear(self):
        super().clear()
        self.weights.clear()
        self.bytes = 0


# The socket-owner looks one display reading shares (``collectors.codex.display_ownership_scope``).
DISPLAY_OWNERSHIP = ContextVar("display_ownership", default=None)

_PASS_READS = ContextVar("pass_observations", default=None)
_PASS_READ_BYTES = 768 * 1024


def observation_scope_active():
    return _PASS_READS.get() is not None


@contextmanager
def observation_read_scope():
    """Share fresh reads only within this pass, never across control operations."""
    if _PASS_READS.get() is not None:
        yield
        return
    token = _PASS_READS.set([OrderedDict(), 0])
    try:
        yield
    finally:
        _PASS_READS.reset(token)


def observe_once(reader=None, *, immutable=False):
    """Bound repeated passive reads to 4096 entries / 768 KiB per pass.

    Outside an explicit scope this is the original fresh reader. Exceptions
    remain fresh, and mutable results are never shared with another caller.
    """
    if reader is None:
        return lambda target: observe_once(target, immutable=immutable)
    clone = (lambda value: value) if immutable else copy.deepcopy
    @functools.wraps(reader)
    def read(*args, **kwargs):
        scope = _PASS_READS.get()
        if scope is None:
            return reader(*args, **kwargs)
        try:
            uid = os.geteuid() if hasattr(os, 'geteuid') else None
        except OSError:
            return reader(*args, **kwargs)
        key = (reader, uid, args, tuple(sorted(kwargs.items())))
        try:
            hash(key)
        except TypeError:
            return reader(*args, **kwargs)
        entries = scope[0]
        if key in entries:
            value, _weight = entries[key]
            entries.move_to_end(key)
            return clone(value)
        value = reader(*args, **kwargs)
        weight = retained_size((key, value), _PASS_READ_BYTES) + 128
        if weight <= _PASS_READ_BYTES:
            entries[key] = (clone(value), weight)
            scope[1] += weight
            while len(entries) > 4096 or scope[1] > _PASS_READ_BYTES:
                _key, (_value, removed) = entries.popitem(last=False)
                scope[1] -= removed
        return value
    return read


# A file written this recently may be written again within one tick of a coarse clock and keep its times.
_SETTLED_NS = 100_000_000
_DRAW = ContextVar("kept_reads_draw", default=None)


def path_generation(path):
    """``lstat`` identity of ``path`` (never followed), or None while it is absent.

    A same-size rewrite moves its times, a replacement its inode. Any other failure is raised."""
    try:
        info = os.lstat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    return (info.st_dev, info.st_ino, info.st_ctime_ns, info.st_mtime_ns, info.st_size, info.st_mode, info.st_uid)


class KeptReads:
    """What one long-lived display read, kept for its next draw while nothing it was read from changed.

    One draw is ``with kept.draw():``; inside it ``kept_read`` answers from here, and every other
    caller of the same readers reads as it always did. A draw keeps only what it asked for, so
    what is held is what the window shows. Values are shared: callers treat them as read-only."""

    def __init__(self):
        self._held, self._asked, self._once, self.lineage = {}, {}, {}, None
        self.failed = 0     # reads that failed (``failed_read``)

    @contextmanager
    def draw(self):
        if _DRAW.get() is not None:
            yield self
            return
        self._asked, self._once, self.lineage = {}, {}, None
        token = _DRAW.set(self)
        try:
            yield self
        finally:
            _DRAW.reset(token)
            self._held, self._asked, self._once, self.lineage = self._asked, {}, {}, None

    def once(self, key, producer):
        """``producer()`` once for this draw: a fact many of its reads share."""
        if key not in self._once:
            self._once[key] = producer()
        return self._once[key]

    def read(self, key, paths, loader, also=None, keep=None):
        began, failed = time.time_ns(), self.failed
        try:
            before = tuple(map(path_generation, paths))
        except OSError:
            return loader()
        held = self._asked.get(key) or self._held.get(key)
        if held is not None and held[0] == before and held[1] == also:
            self._asked[key] = held
            return held[2]
        self._asked.pop(key, None)
        self._held.pop(key, None)
        value = loader()
        # A reader that answers a failed read with nothing is asked again, though its file stands unchanged.
        if self.failed != failed or not (keep(value) if keep is not None else value is not None or not any(before)):
            return value
        try:
            settled = (before == tuple(map(path_generation, paths))
                       and all(item is None or max(item[2], item[3]) < began - _SETTLED_NS for item in before))
        except OSError:
            settled = False
        if settled:
            self._asked[key] = (before, also, value)
        return value


def current_draw():
    """The ``KeptReads`` whose draw is under way here, or None."""
    return _DRAW.get()


def failed_read():
    """Said by a reader that answers a read that failed as if nothing were there: no answer made from it is kept."""
    draw = _DRAW.get()
    if draw is not None:
        draw.failed += 1


def kept_read(key, paths, loader, *, also=None, keep=None):
    """``loader()``, or its last answer in this draw's window while ``paths`` (the whole of what it
    reads, absent ones too) and ``also`` (what else decides it) are the same. Outside a draw, a fresh read.
    ``keep(value)``: whether that answer may stand for them (else: any but None where one of them is there)."""
    draw = _DRAW.get()
    return loader() if draw is None else draw.read(key, paths, loader, also, keep)


def once_a_draw(key, producer):
    """``producer()``, shared within the draw under way; outside one, every call is fresh."""
    draw = _DRAW.get()
    return producer() if draw is None else draw.once(key, producer)


@dataclass(frozen=True)
class FileGeneration:
    path_identity: str
    resolved_path: str
    signature: tuple[int, int, int, int, int]


@dataclass(frozen=True)
class _Entry:
    generations: tuple[FileGeneration, ...]
    value: object
    weight: int
    expires_at: float | None


def file_generation(path: str | os.PathLike[str]) -> FileGeneration:
    """Return a generation that detects replacement and same-size rewrites."""
    candidate = Path(path).expanduser()
    identity = str(candidate.absolute())
    resolved = str(candidate.resolve(strict=True))
    info = candidate.stat()
    return FileGeneration(
        identity,
        resolved,
        (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns),
    )


def stable_read_bytes(path: str | os.PathLike[str], *, chunk_size: int = 1024 * 1024,
                      retries: int = 3) -> bytes:
    """Read one exact regular-file generation or raise without returning old bytes."""
    candidate = Path(path).expanduser()
    identity = str(candidate.absolute())
    flags = os.O_RDONLY | getattr(os, "O_CLOEXEC", 0)
    last_error = None
    for _attempt in range(max(1, retries)):
        fd = None
        try:
            before = file_generation(candidate)
            fd = os.open(candidate, flags)
            fd_before = os.fstat(fd)
            if (fd_before.st_dev, fd_before.st_ino, fd_before.st_size,
                    fd_before.st_mtime_ns, fd_before.st_ctime_ns) != before.signature:
                raise OSError("observation-file-changed-before-read")
            chunks = []
            size = 0
            while True:
                chunk = os.read(fd, chunk_size)
                if not chunk:
                    break
                chunks.append(chunk)
                size += len(chunk)
            fd_after = os.fstat(fd)
            after = file_generation(candidate)
            signature = (fd_after.st_dev, fd_after.st_ino, fd_after.st_size,
                         fd_after.st_mtime_ns, fd_after.st_ctime_ns)
            if (before != after or before.signature != signature
                    or size != before.signature[2]):
                raise OSError("observation-file-changed-during-read")
            return b"".join(chunks)
        except OSError as exc:
            last_error = exc
        finally:
            if fd is not None:
                os.close(fd)
    raise OSError(getattr(last_error, "errno", None),
                  f"could not read stable observation file: {identity}") from last_error


class ObservationContext:
    """Per-observer LRU for immutable projections tied to exact file generations."""

    def __init__(self, *, max_entries: int = 128, max_weight: int = 4 * 1024 * 1024):
        if max_entries < 1 or max_weight < 1:
            raise ValueError("observation-cache-bounds-invalid")
        self.max_entries = max_entries
        self.max_weight = max_weight
        self._entries: OrderedDict[Hashable, _Entry] = OrderedDict()
        self._states: OrderedDict[Hashable, tuple[object, float | None]] = OrderedDict()
        self._weight = 0
        self._lock = threading.RLock()
        self._metrics = {"hits": 0, "misses": 0, "invalidations": 0,
                         "loads": 0, "evictions": 0,
                         "state_hits": 0, "state_misses": 0, "state_evictions": 0}

    @staticmethod
    def _generations(paths: Iterable[str | os.PathLike[str]]) -> tuple[FileGeneration, ...]:
        return tuple(file_generation(path) for path in paths)

    def memoize(
        self,
        key: Hashable,
        dependencies: Iterable[str | os.PathLike[str]],
        loader: Callable[[], T],
        *,
        weight: int | Callable[[T], int] = 1,
        ttl: float | None = None,
    ) -> T:
        """Load a small immutable projection once per exact dependency generation.

        A failed stat or loader is never cached. Generations are checked both
        before and after the loader, so a concurrent replacement cannot publish
        a result under the old snapshot. ``weight`` is a caller-estimated bound
        on the retained projection.
        """
        if isinstance(weight, int) and (weight < 1 or weight > self.max_weight):
            raise ValueError("observation-projection-weight-invalid")
        paths = tuple(Path(path) for path in dependencies)
        try:
            before = self._generations(paths)
        except OSError:
            # A missing/unreadable dependency invalidates the old projection;
            # it must never survive a failed observation and become stale
            # success when this key is requested again.
            with self._lock:
                if key in self._entries:
                    self._drop(key)
                    self._metrics["invalidations"] += 1
            raise
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is not None:
                if (entry.generations == before
                        and (entry.expires_at is None or now < entry.expires_at)):
                    self._entries.move_to_end(key)
                    self._metrics["hits"] += 1
                    return entry.value  # type: ignore[return-value]
                self._drop(key)
                self._metrics["invalidations"] += 1
            self._metrics["misses"] += 1
            self._metrics["loads"] += 1

        value = loader()
        after = self._generations(paths)
        if before != after:
            with self._lock:
                self._drop(key)
                self._metrics["invalidations"] += 1
            raise OSError("observation-dependency-changed-during-read")

        retained_weight = weight(value) if callable(weight) else weight
        if retained_weight < 1 or retained_weight > self.max_weight:
            return value

        expires_at = None if ttl is None else time.monotonic() + max(0.0, ttl)
        with self._lock:
            self._drop(key)
            self._entries[key] = _Entry(after, value, retained_weight, expires_at)
            self._weight += retained_weight
            while (len(self._entries) > self.max_entries
                   or self._weight > self.max_weight):
                oldest = next(iter(self._entries))
                self._drop(oldest)
                self._metrics["evictions"] += 1
        return value

    def discard(self, key: Hashable) -> None:
        with self._lock:
            self._drop(key)

    def state(self, key: Hashable, factory: Callable[[], T], *, ttl: float = 3600.0) -> T:
        """Return bounded in-memory observer bookkeeping, never cached authority.

        This is for retry deadlines and diagnostic cadence across short
        checkpoints. Callers must re-observe all file/process/recipient
        authority before acting on the work.
        """
        now = time.monotonic()
        with self._lock:
            entry = self._states.get(key)
            if entry is not None and (entry[1] is None or now < entry[1]):
                self._states.move_to_end(key)
                self._metrics["state_hits"] += 1
                return entry[0]  # type: ignore[return-value]
            if entry is not None:
                self._states.pop(key, None)
            self._metrics["state_misses"] += 1
            value = factory()
            expires_at = None if ttl <= 0 else now + ttl
            self._states[key] = (value, expires_at)
            while len(self._states) > self.max_entries:
                self._states.popitem(last=False)
                self._metrics["state_evictions"] += 1
            return value

    def _drop(self, key: Hashable) -> None:
        entry = self._entries.pop(key, None)
        if entry is not None:
            self._weight -= entry.weight

    def metrics_snapshot(self) -> dict[str, int]:
        with self._lock:
            return {**self._metrics, "entries": len(self._entries),
                    "weight": self._weight}

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()
            self._states.clear()
            self._weight = 0
