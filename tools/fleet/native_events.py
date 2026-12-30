"""Read-only kernel notifications for the existing native display sources.

The listener blocks on descriptors, without a timer or periodic stat/proc read.
Notifications only mark a display read dirty; they establish no identity. Normal
complete collections remain the fallback when a source cannot be watched.
"""
from __future__ import annotations

import ctypes
import os
from pathlib import Path
import selectors
import struct
import threading

from .collectors.procscan import read_proc_start

_HEADER = struct.Struct('iIII')
# Modify/attrib, move/create/delete, directory loss. Not close-write: every write is a modify already, and a
# registry is opened for writing only to hold its lock, many times a minute, with nothing written.
_MASK = 0x00000FC6
_RESET = 0x0000CC00  # self-delete/move, overflow, ignored watch


class NativeDisplayEvents:
    def __init__(self):
        self._lock = threading.Lock()
        self._dirty = threading.Event()
        self._stopped = threading.Event()
        self.ready = threading.Event()
        # True once the last rebuild installed an inotify descriptor; a caller
        # that must not miss a local write keeps its own stat beat while False.
        self.available = False
        self._sources = None
        self._other = False  # something besides a stream changed since the last clear
        self._thread = None
        self._read = self._write = None
        controls = ()
        try:
            controls = os.pipe()
            for fd in controls:
                os.set_blocking(fd, False)
                os.set_inheritable(fd, False)
            self._read, self._write = controls
        except (AttributeError, OSError):
            for fd in controls:
                os.close(fd)
            self.ready.set()

    def configure(self, paths, patterns=(), processes=(), streams=()):
        """`streams` are the files among `paths` that are written all the time (`only_streams`)."""
        sources = (tuple(sorted(set(paths))), tuple(sorted(set(patterns))),
                   tuple(sorted(set(processes))), frozenset(streams))
        with self._lock:
            if self._stopped.is_set() or sources == self._sources:
                return
            self._sources = sources
            if self._read is None:
                return
            self.ready.clear()
            if self._thread is None:
                self._thread = threading.Thread(target=self._run,
                    name='fleet-native-events', daemon=True)
                self._thread.start()
        self._wake()

    def take_changed(self):
        changed = self._dirty.is_set()
        if changed:
            self._dirty.clear()
            self.only_streams()
        return changed

    def wait_changed(self, timeout):
        """Block until a source event (or the timeout); True and clear on an event."""
        if self._dirty.wait(timeout):
            self._dirty.clear()
            return True
        return False

    def only_streams(self):
        """After a change: whether everything that changed since the last call was a stream."""
        with self._lock:
            other, self._other = self._other, False
        return not other

    def _mark(self, other=True):
        with self._lock:
            self._other = self._other or other
        self._dirty.set()

    def _wake(self):
        with self._lock:
            if self._write is not None:
                try:
                    os.write(self._write, b'w')
                except OSError:
                    pass

    def stop(self, join_timeout=1.0):
        self._stopped.set()
        self._wake()
        thread = self._thread
        if thread is not None:
            thread.join(join_timeout)
        else:
            self._close_controls()

    def _close_controls(self):
        with self._lock:
            for name in ('_read', '_write'):
                fd = getattr(self, name)
                setattr(self, name, None)
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass

    @staticmethod
    def _drain(fd):
        while True:
            try:
                if not os.read(fd, 65536):
                    return
            except BlockingIOError:
                return

    @staticmethod
    def _directories(paths, patterns, streams=()):
        wanted = [(str(Path(path).parent), Path(path).name, False, path in streams) for path in paths]
        wanted.extend((directory, prefix, True, False) for directory, prefix in patterns)
        result = {}
        for directory, name, prefix, stream in wanted:
            try:
                requested = Path(directory)
                parent = requested
                while not parent.is_dir() and parent.parent != parent:
                    parent = parent.parent
                if parent != requested:
                    name, prefix = requested.relative_to(parent).parts[0], False
                result.setdefault(str(parent), set()).add((name, prefix, parent != requested, stream))
            except (OSError, ValueError, IndexError):
                continue
        return result

    def _rebuild(self, selector, sources):
        for key in list(selector.get_map().values()):
            if key.data != 'control':
                selector.unregister(key.fd)
                os.close(key.fd)
        paths, patterns, processes, streams = sources
        watched, event_fd = {}, None
        try:
            libc = ctypes.CDLL(None, use_errno=True)
            init = libc.inotify_init1
            init.argtypes, init.restype = (ctypes.c_int,), ctypes.c_int
            add = libc.inotify_add_watch
            add.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_uint32)
            add.restype = ctypes.c_int
            event_fd = init(os.O_NONBLOCK | os.O_CLOEXEC)
            if event_fd < 0:
                raise OSError('inotify unavailable')
            selector.register(event_fd, selectors.EVENT_READ, 'files')
            directories = self._directories(paths, patterns, streams)
            while directories:
                for directory, names in directories.items():
                    wd = add(event_fd, os.fsencode(directory), _MASK)
                    if wd >= 0:
                        watched.setdefault(wd, set()).update(names)
                # A directory made between that look and its watch sends no event: look again.
                latest = self._directories(paths, patterns, streams)
                if latest == directories:
                    break
                directories = latest
        except (AttributeError, OSError, ValueError):
            if event_fd is not None and event_fd >= 0:
                try:
                    selector.unregister(event_fd)
                except KeyError:
                    pass
                os.close(event_fd)
            event_fd = None
        for pid, birth in processes:
            fd = None
            try:
                fd = os.pidfd_open(pid)
                if read_proc_start(pid) != birth:
                    os.close(fd)
                    continue
                selector.register(fd, selectors.EVENT_READ, 'process')
            except (AttributeError, OSError, ValueError):
                if fd is not None:
                    os.close(fd)
        self.available = event_fd is not None
        # A write between the preceding read and watch installation is covered
        # by one post-registration read, without a registration-gap timer.
        self._mark()
        self.ready.set()
        return event_fd, watched

    @staticmethod
    def _files_changed(fd, watched):
        changed = reset = other = False      # (other: more than a stream's own lines)
        while True:
            try:
                data = os.read(fd, 65536)
            except BlockingIOError:
                break
            if not data:
                return True, True, True
            offset = 0
            while offset + _HEADER.size <= len(data):
                wd, mask, _cookie, size = _HEADER.unpack_from(data, offset)
                offset += _HEADER.size
                if offset + size > len(data):
                    return True, True, True
                name = os.fsdecode(data[offset:offset + size].split(b'\0', 1)[0])
                offset += size
                if mask & _RESET:
                    changed = reset = other = True
                if not name and mask & 0x00000004:  # watched directory's ownership/mode
                    changed = other = True
                for wanted, prefix, missing_parent, stream in watched.get(wd, ()):
                    if (prefix and name.startswith(wanted)) or (not prefix and name == wanted):
                        changed = True
                        reset |= missing_parent
                        other |= missing_parent or not stream
        return changed, reset, other

    def _run(self):
        selector = None
        try:
            selector = selectors.DefaultSelector()
            selector.register(self._read, selectors.EVENT_READ, 'control')
            sources = None
            event_fd, watched = None, {}
            while not self._stopped.is_set():
                # No timeout: only source events, process exit or configuration
                # changes can wake this listener.
                events = selector.select()
                for key, _mask in events:
                    if self._stopped.is_set():
                        break
                    if key.data == 'control':
                        self._drain(self._read)
                        with self._lock:
                            requested = self._sources
                        if requested != sources:
                            sources = requested
                            event_fd, watched = self._rebuild(selector, sources)
                            break  # the remaining events refer to retired descriptors
                    elif key.data == 'process':
                        if key.fd in selector.get_map():
                            selector.unregister(key.fd)
                            os.close(key.fd)
                            self._mark()
                    elif key.fd == event_fd:
                        changed, reset, other = self._files_changed(event_fd, watched)
                        if reset:
                            self.ready.clear()
                        if changed:
                            self._mark(other)
                        if reset:
                            event_fd, watched = self._rebuild(selector, sources)
                            break
        except (OSError, ValueError):
            # Event delivery is optional. The normal complete snapshot still
            # causes its existing display read; never substitute a new timer.
            self.available = False
            self.ready.set()
        finally:
            if selector is not None:
                for key in list(selector.get_map().values()):
                    selector.unregister(key.fd)
                    if key.data != 'control':
                        os.close(key.fd)
                selector.close()
            self._close_controls()
