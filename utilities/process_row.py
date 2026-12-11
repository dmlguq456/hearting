"""One process as the kernel reports it now: Linux ``/proc``, macOS ``libproc``.

Every reading is fresh, and a process this module cannot read is None, never a
guess. Judging a reading (its state, its owner, its terminal) stays with the
caller.

``start`` is the token a later reading of the same process must equal. Linux:
the start time in clock ticks since boot (field 22 of ``/proc/<pid>/stat``).
macOS: the start time in whole seconds since the epoch (``pbi_start_tvsec``).
Both are digits only, so the existing ``isdigit`` token checks hold. The session
shell's Node host reads the same macOS token from ``ps -o lstart=`` in UTC
(``session-shell/process-row.cjs``); the two must agree for a binding to match.

``same_start`` is the one judgment of whether a start another program wrote down
names a process start: Claude Code writes its ``procStart`` on macOS as that same
``ps -o lstart=`` text (``Wed Dec  9 08:51:41 2026``), not as seconds.
"""
from __future__ import annotations

import datetime
import os
from pathlib import Path
import struct
import sys

# struct proc_bsdinfo (<sys/proc_info.h>) read by proc_pidinfo(PROC_PIDTBSDINFO).
# Size and offsets measured on an Apple silicon Mac, macOS 26 (2026-12-09).
_BSDINFO = 3
_BSDINFO_SIZE = 136
_NO_TERMINAL = 0xFFFFFFFF
# pbi_status: SIDL, SRUN, SSLEEP, SSTOP, SZOMB, as the Linux state letter.
_DARWIN_STATE = {1: "I", 2: "R", 3: "S", 4: "T", 5: "Z"}
_CTL_KERN, _KERN_PROCARGS2 = 1, 49
_CHILD_LIMIT = 4096
# A pid is a pid_t; ctypes would cut a larger number to another process's pid.
_PID_MAX = 0x7FFFFFFF
# KERN_PROCARGS2 pads the executable path to the pointer size before argv.
_ARGUMENT_ALIGN = 8
_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_native = {}


def _pid(pid) -> bool:
    return type(pid) is int and 0 < pid <= _PID_MAX


def lstart_seconds(text) -> str | None:
    """``ps -o lstart=`` text under ``LC_ALL=C TZ=UTC`` as whole epoch seconds; None otherwise.

    The form is ``Wed Dec  9 08:51:41 2026`` (a one-digit day pads with a space). A date that
    does not exist, a weekday that does not match it, or any other form is None. The Node
    host's ``lstartSeconds`` (session-shell/process-row.cjs) is the same rule.
    """
    if not isinstance(text, str):
        return None
    words = text.split()
    if (len(words) != 5 or words[0] not in _DAYS or words[1] not in _MONTHS
            or not (words[2].isascii() and words[2].isdigit() and len(words[2]) <= 2)
            or len(words[3]) != 8 or words[3][2::3] != "::"
            or not all(part.isascii() and part.isdigit() for part in words[3].split(":"))
            or not (words[4].isascii() and words[4].isdigit() and len(words[4]) == 4)):
        return None
    hour, minute, second = (int(part) for part in words[3].split(":"))
    try:
        moment = datetime.datetime(int(words[4]), _MONTHS.index(words[1]) + 1, int(words[2]),
                                   hour, minute, second, tzinfo=datetime.timezone.utc)
    except ValueError:
        return None
    if moment.weekday() != _DAYS.index(words[0]):
        return None
    seconds = int(moment.timestamp())
    return str(seconds) if seconds > 0 else None


def same_start(recorded, start) -> bool:
    """Whether a start another program wrote down (Claude Code's ``procStart``) names ``start``.

    Linux: the same value, as every caller compared before. macOS: also the ``ps -o lstart=``
    text Claude Code writes for the same second as this module's token. The Node host's
    ``sameStart`` is the same judgment.
    """
    if recorded == start:
        return True
    if sys.platform != "darwin":
        return False

    def seconds(value):
        if not isinstance(value, str):
            return None
        return value if value.isascii() and value.isdigit() else lstart_seconds(value)

    left = seconds(recorded)
    return left is not None and left == seconds(start)


def _exists(pid: int) -> bool:
    """Whether a process with this pid exists now (another user's too)."""
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def row(pid: int) -> dict | None:
    """``{pid, start, parent, uid, state, tty, pgid, tpgid}``, or None when unread.

    ``tty`` is the controlling terminal's device number, 0 for none.
    """
    if not _pid(pid):
        return None
    return _darwin_row(pid) if sys.platform == "darwin" else _linux_row(pid)


def argv(pid: int) -> list[bytes] | None:
    """The process's argument words as raw bytes; None when unread."""
    if not _pid(pid):
        return None
    if sys.platform == "darwin":
        parts = _darwin_arguments(pid)
        return None if parts is None else parts[0]
    try:
        return (Path("/proc") / str(pid) / "cmdline").read_bytes().split(b"\0")
    except OSError:
        return None


def environ(pid: int) -> list[bytes] | None:
    """The process's initial environment as raw ``KEY=value`` entries; None when unread."""
    if not _pid(pid):
        return None
    if sys.platform == "darwin":
        parts = _darwin_arguments(pid)
        return None if parts is None else parts[1]
    try:
        return (Path("/proc") / str(pid) / "environ").read_bytes().split(b"\0")
    except OSError:
        return None


def children(pid: int) -> set[int] | None:
    """The process's live children; None when the list itself cannot be read."""
    if not _pid(pid):
        return None
    if sys.platform == "darwin":
        return _darwin_children(pid)
    task = Path("/proc") / str(pid) / "task"
    found = set()
    try:
        threads = os.listdir(task)
    except OSError:
        return None
    for thread in threads:
        try:
            found.update(int(word) for word in (task / thread / "children").read_text().split())
        except (OSError, ValueError):
            continue
    return found


def _linux_row(pid):
    directory = Path("/proc") / str(pid)
    try:
        info = directory.stat()
        fields = (directory / "stat").read_text().rsplit(")", 1)[1].split()
        return {"pid": pid, "start": fields[19], "parent": int(fields[1]), "uid": info.st_uid,
                "state": fields[0], "tty": int(fields[4]), "pgid": int(fields[2]),
                "tpgid": int(fields[5])}
    except (OSError, ValueError, IndexError):
        return None


def bsdinfo_row(pid: int, raw: bytes) -> dict | None:
    """One ``PROC_PIDTBSDINFO`` reading as a row; a short or foreign reading is None."""
    if len(raw) != _BSDINFO_SIZE:
        return None
    (status,) = struct.unpack_from("=I", raw, 4)
    own, parent, uid = struct.unpack_from("=III", raw, 12)
    (pgid,) = struct.unpack_from("=I", raw, 100)
    tdev, tpgid = struct.unpack_from("=II", raw, 108)
    (start,) = struct.unpack_from("=Q", raw, 120)
    if own != pid or start <= 0:
        return None
    return {"pid": pid, "start": str(start), "parent": parent, "uid": uid,
            "state": _DARWIN_STATE.get(status, "?"), "tty": 0 if tdev == _NO_TERMINAL else tdev,
            "pgid": pgid, "tpgid": tpgid}


def procargs_parts(raw: bytes) -> tuple[list[bytes], list[bytes]] | None:
    """argv and environment of one ``KERN_PROCARGS2`` reading.

    The layout: ``int argc``, the executable path, NUL padding up to the next
    8-byte boundary of the strings, argc argument words, then the environment up
    to an empty entry (Apple's own strings follow). The padding is skipped only up
    to that boundary, so an empty first argument stays the first word.
    """
    if len(raw) < 4:
        return None
    (count,) = struct.unpack_from("=i", raw)
    end = raw.find(b"\0", 4)
    if count < 0 or end < 0:
        return None
    start, boundary = end + 1, 4 + -(-(end + 1 - 4) // _ARGUMENT_ALIGN) * _ARGUMENT_ALIGN
    while start < min(boundary, len(raw)) and raw[start] == 0:
        start += 1
    words = raw[start:].split(b"\0")
    if len(words) < count:
        return None
    environment = []
    for entry in words[count:]:
        if not entry:
            break
        environment.append(entry)
    return words[:count], environment


def _library(name):
    if name not in _native:
        import ctypes
        import ctypes.util
        if name == "proc":
            library = ctypes.CDLL(ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib", use_errno=True)
            library.proc_pidinfo.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int)
            library.proc_pidinfo.restype = ctypes.c_int
            library.proc_listchildpids.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_int)
            library.proc_listchildpids.restype = ctypes.c_int
        else:
            library = ctypes.CDLL(ctypes.util.find_library("c"), use_errno=True)
            library.sysctl.argtypes = (ctypes.POINTER(ctypes.c_int), ctypes.c_uint, ctypes.c_void_p,
                                       ctypes.POINTER(ctypes.c_size_t), ctypes.c_void_p, ctypes.c_size_t)
            library.sysctl.restype = ctypes.c_int
        _native[name] = library
    return _native[name]


def _darwin_row(pid):
    try:
        import ctypes
        buffer = ctypes.create_string_buffer(_BSDINFO_SIZE)
        got = _library("proc").proc_pidinfo(pid, _BSDINFO, 0, buffer, _BSDINFO_SIZE)
        return bsdinfo_row(pid, buffer.raw[:got]) if got == _BSDINFO_SIZE else None
    except (OSError, AttributeError, TypeError, ValueError):
        return None


def _darwin_arguments(pid):
    try:
        import ctypes
        libc = _library("c")
        mib = (ctypes.c_int * 3)(_CTL_KERN, _KERN_PROCARGS2, pid)
        size = ctypes.c_size_t(0)
        if libc.sysctl(mib, 3, None, ctypes.byref(size), None, 0) != 0 or not size.value:
            return None
        buffer = ctypes.create_string_buffer(size.value)
        if libc.sysctl(mib, 3, buffer, ctypes.byref(size), None, 0) != 0:
            return None
        return procargs_parts(buffer.raw[:size.value])
    except (OSError, AttributeError, TypeError, ValueError):
        return None


def _darwin_children(pid):
    # proc_listchildpids gives the number of pids it wrote (measured 12-10), 0 for none and for
    # an absent pid alike, and 0 with errno set when the call itself failed. An absent or failed
    # list is unread (None), as an unreadable /proc/<pid>/task is on Linux.
    try:
        import ctypes
        if not _exists(pid):
            return None
        buffer = (ctypes.c_int * _CHILD_LIMIT)()
        ctypes.set_errno(0)
        count = _library("proc").proc_listchildpids(pid, buffer, ctypes.sizeof(buffer))
        if count < 0 or count == 0 and ctypes.get_errno() != 0:
            return None
        return {child for child in buffer[:min(count, _CHILD_LIMIT)] if child > 0}
    except (OSError, AttributeError, TypeError, ValueError):
        return None
