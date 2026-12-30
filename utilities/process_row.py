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

``pids``, ``cwd``, ``executable`` and ``open_files`` give what release pruning
reads to decide whether a process still runs out of a release.

``own_processes``, ``own_pids``, ``name``, ``terminal_name`` and ``mounts`` are the
macOS side of what Fleet, the Claude census and the question board read from ``ps``
and ``/proc`` on Linux; those callers keep their Linux reading. A process that is
there and cannot be read is unknown to them, never gone: ``exists`` tells the two apart.
"""
from __future__ import annotations

import datetime
import os
from pathlib import Path
import stat
import struct
import subprocess
import sys
import threading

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
# Paths, measured on the same Mac (2026-12-10): PROC_PIDVNODEPATHINFO is 2352 bytes
# with the working directory's path at 152; PROC_PIDLISTFDS gives 8-byte
# {int32 fd; uint32 type} entries (type 1 is a file); PROC_PIDFDVNODEPATHINFO is
# 1200 bytes with the path at 176 and vinfo_stat's vst_mode at 28. Checked
# against `lsof` on 12 processes: kind and path of all 135 descriptors (14
# directories) and all 12 working directories agree.
_LISTFDS, _VNODEPATHINFO = 1, 9
_VNODEPATHINFO_SIZE, _CWD_PATH_AT = 2352, 152
_FDTYPE_FILE, _FD_VNODEPATHINFO = 1, 2
_FD_PATH_INFO_SIZE, _FD_MODE_AT, _FD_PATH_AT = 1200, 28, 176
_PATH_SIZE, _EXECUTABLE_SIZE = 1024, 4096
_FD_LIMIT = 1 << 16
# proc_listpids(PROC_UID_ONLY, uid): the kernel's own list of one user's processes.
_UID_ONLY = 4
# struct statfs with 64-bit inodes (<sys/mount.h>), read by getfsstat(MNT_NOWAIT): the kernel's
# kept values, so a network mount that stopped answering is not asked.
_STATFS_SIZE, _FS_FLAGS_AT, _FS_TYPE_AT, _FS_MOUNTED_ON_AT = 2168, 64, 72, 88
_FS_TYPE_SIZE, _MNT_NOWAIT, _MNT_LOCAL = 16, 2, 0x1000
_TTYS_MAJOR = 16  # `ps -o tdev=` 16/0 is `tty=` ttys000 (measured 12-09)
_native = {}
_unanswered = {}  # (read, pid) -> the thread still waiting for that read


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


def exists(pid: int) -> bool:
    """Whether a process with this pid is there now, readable or not."""
    return _pid(pid) and _exists(pid)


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


def name(pid: int) -> str | None:
    """macOS: the file name the process was started as, the counterpart of Linux ``comm``.

    ``KERN_PROCARGS2`` keeps the path given to exec (``/opt/homebrew/bin/codex``), so a
    link's own name stays, as in Linux ``comm``; the kernel's short name is the link's target.
    """
    raw = _darwin_procargs(pid) if _pid(pid) else None
    return None if raw is None else procargs_name(raw)


def own_pids() -> list[int] | None:
    """macOS: the pids of this user's processes, readable or not; None when the list is unread."""
    try:
        import ctypes
        library = _library("proc")
        capacity = max(library.proc_listallpids(None, 0), 0) + 64
        buffer = (ctypes.c_int * capacity)()
        if library.proc_listpids(_UID_ONLY, os.geteuid(), buffer, ctypes.sizeof(buffer)) <= 0:
            return None
        found = [pid for pid in buffer if pid > 0]
    except (OSError, AttributeError, TypeError, ValueError):
        return None
    # A full buffer may have left processes out, and a list without this process is not this user's.
    return found if len(found) < capacity and os.getpid() in found else None


def live(pid: int) -> dict | None:
    """macOS: ``row``'s reading of one live process with its ``name`` and ``argv``.

    None when the process is gone or a zombie; OSError when it is there and cannot be read,
    so a caller cannot take an unread process for an ended one.
    """
    for _attempt in range(2):  # it may exec or end between the reads
        process = row(pid)
        if process is None and not _exists(pid) or process is not None and process["state"] == "Z":
            return None
        raw = None if process is None else _darwin_procargs(pid)
        parts = None if raw is None else procargs_parts(raw)
        if parts is not None:
            return {**process, "name": procargs_name(raw) or "", "argv": parts[0]}
    raise OSError(f"process {pid} is there and cannot be read")


def own_processes() -> tuple[list[dict], bool] | None:
    """macOS: ``(processes, complete)``: ``live`` of each process of this user; None when the list is unread.

    One that is there and cannot be read makes the list incomplete: it may be any process, so
    nothing missing from the list is proven gone.
    """
    listed = own_pids()
    if listed is None:
        return None
    found, complete = [], True
    for pid in listed:
        try:
            process = live(pid)
        except OSError:
            complete, process = False, row(pid)
            if process is not None:  # only its arguments are unread
                process = {**process, "name": os.path.basename(executable(pid) or ""), "argv": []}
        if process is not None:
            found.append(process)
    return found, complete


def foreign_commands() -> list[list[str]] | None:
    """macOS: the command words of every other user's process; None when unread.

    libproc shows this user nothing of them; ``ps`` does.
    """
    try:
        done = subprocess.run(["/bin/ps", "-axww", "-o", "uid=,command="], stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=2, env={"LC_ALL": "C"})
        if done.returncode != 0:
            return None
        rows = [line.split() for line in done.stdout.decode("utf-8", "replace").splitlines()]
        return [words[1:] for words in rows if len(words) > 1 and int(words[0]) != os.geteuid()]
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def tcp_listeners() -> dict[int, tuple[frozenset[str], frozenset[int]]] | None:
    """macOS: ``{port: (sockets, pids)}`` of this user's IPv4 TCP listeners; None when unread.

    From ``lsof``, as the session shell's Node host reads it (``-b``: no wait on a stalled network
    mount). A socket is named by its kernel address, which stands where Linux's inode does.
    """
    try:
        done = subprocess.run(["/usr/sbin/lsof", "-b", "-w", "-nP", "-a", "-u", str(os.geteuid()), "-i4TCP",
                               "-sTCP:LISTEN", "-F", "pdn"], stdin=subprocess.DEVNULL,
                              capture_output=True, timeout=2, env={"LC_ALL": "C"})
        # It exits 1 and says nothing when there is no such socket.
        if done.returncode not in (0, 1) or done.returncode and (done.stdout or done.stderr):
            return None
        return listener_table(done.stdout.decode("utf-8", "replace"))
    except (OSError, ValueError, subprocess.SubprocessError):
        return None


def listener_table(text: str) -> dict[int, tuple[frozenset[str], frozenset[int]]]:
    """The listeners in one ``lsof -F pdn`` output: a ``p`` line per process, ``f`` ``d`` ``n`` per socket."""
    found, pid, socket = {}, 0, ""
    for line in text.splitlines():
        field, value = line[:1], line[1:]
        if field == "p":
            pid = int(value)
        elif field == "f":
            socket = ""
        elif field == "d":
            socket = value
        elif field == "n":
            sockets, pids = found.setdefault(int(value.rpartition(":")[2]), (set(), set()))
            sockets.add(socket or f"{pid}")
            pids.add(pid)
    return {port: (frozenset(sockets), frozenset(pids)) for port, (sockets, pids) in found.items()}


def terminal_name(number: int) -> str:
    """macOS: a controlling terminal number (``row``'s ``tty``) as ``ps -o tty=`` names it; ``?`` for none."""
    if not number:
        return "?"
    major, minor = number >> 24, number & 0xFFFFFF
    return "ttys%03d" % minor if major == _TTYS_MAJOR else "tty%d/%d" % (major, minor)


def mounts() -> dict[str, tuple[str, bool]] | None:
    """macOS: ``{mount point: (filesystem type, is it local)}``; None when unread."""
    try:
        import ctypes
        library = _library("c")
        # Intel Macs keep an older struct behind the plain name; Apple silicon has only this one.
        try:
            getfsstat = library["getfsstat$INODE64"]
        except AttributeError:
            getfsstat = library["getfsstat"]
        getfsstat.argtypes, getfsstat.restype = (ctypes.c_void_p, ctypes.c_int, ctypes.c_int), ctypes.c_int
        capacity = max(getfsstat(None, 0, _MNT_NOWAIT), 0) + 8
        buffer = ctypes.create_string_buffer(capacity * _STATFS_SIZE)
        count = getfsstat(buffer, len(buffer), _MNT_NOWAIT)
        if not 0 < count < capacity:
            return None
        return mount_entries(buffer.raw[:count * _STATFS_SIZE])
    except (OSError, AttributeError, TypeError, ValueError):
        return None


def mount_entries(raw: bytes) -> dict[str, tuple[str, bool]] | None:
    """The mounts in one ``getfsstat`` reading; None unless it is laid out as expected (``/`` is there)."""
    found = {}
    for at in range(0, len(raw) - len(raw) % _STATFS_SIZE, _STATFS_SIZE):
        (flags,) = struct.unpack_from("=I", raw, at + _FS_FLAGS_AT)
        kind = raw[at + _FS_TYPE_AT:at + _FS_TYPE_AT + _FS_TYPE_SIZE].split(b"\0", 1)[0]
        point = vnode_path(raw, at + _FS_MOUNTED_ON_AT)
        if not kind or point is None or not point.startswith("/"):
            return None
        # A later mount on the same point covers the earlier one.
        found[point] = (os.fsdecode(kind), bool(flags & _MNT_LOCAL))
    return found if "/" in found else None


def _answered(read: str, pid: int, call, seconds):
    """``call()``, or None when it has not answered in ``seconds`` (None: wait for it).

    libproc stats the working directory and each open file, so on a network mount that stopped
    answering the read does not return. Its thread stays behind and is not asked again until it does.
    """
    if seconds is None:
        return call()
    waiting = _unanswered.get((read, pid))
    if waiting is not None and waiting.is_alive():
        return None
    answer = []
    worker = threading.Thread(target=lambda: answer.append(call()), name="process-row-read", daemon=True)
    worker.start()
    worker.join(seconds)
    if worker.is_alive():
        _unanswered[(read, pid)] = worker
        return None
    _unanswered.pop((read, pid), None)
    return answer[0] if answer else None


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
    directory = f"/proc/{pid}"
    try:
        info = os.stat(directory)
        fd = os.open(directory + "/stat", os.O_RDONLY | os.O_CLOEXEC)
        try:
            text = os.read(fd, 1 << 16).decode()
        finally:
            os.close(fd)
        fields = text.rsplit(")", 1)[1].split()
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


def procargs_name(raw: bytes) -> str | None:
    """The file name of the executable path at the start of one ``KERN_PROCARGS2`` reading."""
    end = raw.find(b"\0", 4)
    return os.path.basename(os.fsdecode(raw[4:end])) or None if end > 4 else None


def _library(name):
    if name not in _native:
        try:
            import ctypes
            import ctypes.util
        except ImportError as exc:  # a Python that cannot look a library up reads nothing
            raise OSError(str(exc)) from exc
        if name == "proc":
            library = ctypes.CDLL(ctypes.util.find_library("proc") or "/usr/lib/libproc.dylib", use_errno=True)
            library.proc_pidinfo.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_uint64, ctypes.c_void_p, ctypes.c_int)
            library.proc_pidinfo.restype = ctypes.c_int
            library.proc_listchildpids.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_int)
            library.proc_listchildpids.restype = ctypes.c_int
            library.proc_listallpids.argtypes = (ctypes.c_void_p, ctypes.c_int)
            library.proc_listallpids.restype = ctypes.c_int
            library.proc_listpids.argtypes = (ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p, ctypes.c_int)
            library.proc_listpids.restype = ctypes.c_int
            library.proc_pidpath.argtypes = (ctypes.c_int, ctypes.c_void_p, ctypes.c_uint32)
            library.proc_pidpath.restype = ctypes.c_int
            library.proc_pidfdinfo.argtypes = (ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_void_p, ctypes.c_int)
            library.proc_pidfdinfo.restype = ctypes.c_int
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
        for zombies_too in (0, 1):  # a zombie answers only when asked for: state Z, as Linux gives it
            got = _library("proc").proc_pidinfo(pid, _BSDINFO, zombies_too, buffer, _BSDINFO_SIZE)
            if got == _BSDINFO_SIZE:
                return bsdinfo_row(pid, buffer.raw[:got])
        return None
    except (OSError, AttributeError, TypeError, ValueError):
        return None


def _darwin_arguments(pid):
    raw = _darwin_procargs(pid)
    return None if raw is None else procargs_parts(raw)


def _darwin_procargs(pid):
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
        return buffer.raw[:size.value]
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


def pids() -> list[int] | None:
    """Every live process id; None when the list itself cannot be read."""
    if sys.platform == "darwin":
        return _darwin_pids()
    try:
        return [int(name) for name in os.listdir("/proc") if name.isdigit()]
    except OSError:
        return None


def cwd(pid: int, wait: float | None = None) -> str | None:
    """The process's working directory; None when unread (macOS: also after ``wait`` seconds)."""
    if not _pid(pid):
        return None
    if sys.platform == "darwin":
        raw = _answered("cwd", pid, lambda: _darwin_info(pid, _VNODEPATHINFO, _VNODEPATHINFO_SIZE), wait)
        return None if raw is None else vnode_path(raw, _CWD_PATH_AT)
    return _linux_link(pid, "cwd")


def executable(pid: int) -> str | None:
    """The file the process runs; None when unread."""
    if not _pid(pid):
        return None
    return _darwin_executable(pid) if sys.platform == "darwin" else _linux_link(pid, "exe")


def open_files(pid: int, wait: float | None = None) -> list[tuple[int, str, bool]] | None:
    """``(descriptor, path, is a directory)`` for each file the process holds open.

    None when the descriptor list cannot be read (macOS: also after ``wait``
    seconds). A descriptor that closes while it is read, or that names no path
    (a pipe, a socket), is left out.
    """
    if not _pid(pid):
        return None
    if sys.platform == "darwin":
        return _answered("files", pid, lambda: _darwin_open_files(pid), wait)
    directory = Path("/proc") / str(pid) / "fd"
    try:
        names = os.listdir(directory)
    except OSError:
        return None
    found = []
    for name in names:
        try:
            path = os.readlink(directory / name)
        except OSError:
            continue
        if path.startswith("/"):
            found.append((int(name), path, os.path.isdir(directory / name)))
    return found


def vnode_path(raw: bytes, offset: int) -> str | None:
    """The NUL-terminated path at ``offset`` of one libproc reading; None when empty."""
    path = raw[offset:offset + _PATH_SIZE].split(b"\0", 1)[0]
    return os.fsdecode(path) if path else None


def fd_entries(raw: bytes) -> list[tuple[int, int]]:
    """``(descriptor, type)`` of each entry in one ``PROC_PIDLISTFDS`` reading."""
    return [struct.unpack_from("=iI", raw, at) for at in range(0, len(raw) - len(raw) % 8, 8)]


def fd_file(raw: bytes) -> tuple[str, bool] | None:
    """Path and whether it is a directory, of one ``PROC_PIDFDVNODEPATHINFO`` reading."""
    if len(raw) != _FD_PATH_INFO_SIZE:
        return None
    path = vnode_path(raw, _FD_PATH_AT)
    (mode,) = struct.unpack_from("=H", raw, _FD_MODE_AT)
    return None if path is None else (path, stat.S_ISDIR(mode))


def _linux_link(pid, name):
    try:
        return os.readlink(f"/proc/{pid}/{name}")
    except OSError:
        return None


def _darwin_pids():
    try:
        import ctypes
        library = _library("proc")
        capacity = max(library.proc_listallpids(None, 0), 0) + 64
        for _attempt in range(4):
            buffer = (ctypes.c_int * capacity)()
            count = library.proc_listallpids(buffer, ctypes.sizeof(buffer))
            if count <= 0:
                return None
            if count < capacity:  # a full buffer may have left processes out
                return [pid for pid in buffer[:count] if pid > 0]
            capacity *= 2
        return None
    except (OSError, AttributeError, TypeError, ValueError):
        return None


def _darwin_info(pid, flavor, size):
    try:
        import ctypes
        buffer = ctypes.create_string_buffer(size)
        got = _library("proc").proc_pidinfo(pid, flavor, 0, buffer, size)
        return buffer.raw[:got] if got == size else None
    except (OSError, AttributeError, TypeError, ValueError):
        return None


def _darwin_executable(pid):
    try:
        import ctypes
        buffer = ctypes.create_string_buffer(_EXECUTABLE_SIZE)
        got = _library("proc").proc_pidpath(pid, buffer, _EXECUTABLE_SIZE)
        path = buffer.raw[:max(got, 0)].split(b"\0", 1)[0]
        return os.fsdecode(path) if path else None
    except (OSError, AttributeError, TypeError, ValueError):
        return None


def _darwin_open_files(pid):
    try:
        import ctypes
        library = _library("proc")
        size = 256 * 8
        while True:
            listing = ctypes.create_string_buffer(size)
            got = library.proc_pidinfo(pid, _LISTFDS, 0, listing, size)
            if got <= 0:
                return None
            if got < size or size >= _FD_LIMIT * 8:
                break
            size *= 4
        found = []
        info = ctypes.create_string_buffer(_FD_PATH_INFO_SIZE)
        for descriptor, kind in fd_entries(listing.raw[:got]):
            if kind != _FDTYPE_FILE:
                continue
            read = library.proc_pidfdinfo(pid, descriptor, _FD_VNODEPATHINFO, info, _FD_PATH_INFO_SIZE)
            file = fd_file(info.raw[:read]) if read == _FD_PATH_INFO_SIZE else None
            if file is not None:
                found.append((descriptor, *file))
        return found
    except (OSError, AttributeError, TypeError, ValueError):
        return None


# What dispatch asks on macOS to say that a worker started, still runs, or left nothing behind.
# Layouts and rules read from XNU (<sys/proc_info.h>, bsd/kern/proc_info.c, kern_sysctl.c).
# PROC_PIDCOALITIONINFO: 40 bytes, the resource coalition first. launchd gives each job and
# application its own coalition, and every descendant stays in it, an orphan too (measured
# 12-22: two orphans had the coalition of the ssh session that started them, Dock another).
# The kernel keeps no other word of who started an orphan: PROC_PIDUNIQIDENTIFIERINFO names
# launchd for it as for launchd's own children (same measurement).
_COALITIONINFO, _COALITIONINFO_SIZE = 20, 40
# PROC_PIDTASKINFO: 96 bytes, the resident size at 8.
_TASKINFO, _TASKINFO_SIZE = 4, 96
_LAUNCHD = 1
_ANCESTOR_LIMIT = 64
# macOS has one process table and no PID namespaces. The Linux link's own form, so a recorded
# value is compared and checked exactly as a Linux one is.
MACOS_PID_NAMESPACE_NUMBER = 0
MACOS_PID_NAMESPACE = f"pid:[{MACOS_PID_NAMESPACE_NUMBER}]"


def process_namespace_identity(pid: int | str = "self") -> str | None:
    """Return the PID namespace inode without treating an unreadable link as absence.

    macOS has one process table, so every process there is in the one namespace.
    """
    if sys.platform == "darwin":
        return MACOS_PID_NAMESPACE if pid == "self" or observed(int(pid))[0] != "missing" else None
    try:
        return os.readlink(f"/proc/{pid}/ns/pid")
    except OSError:
        return None


def observed(pid: int) -> tuple[str, dict | None]:
    """macOS: ``(visibility, row)``: ``present`` with its row (a zombie's too), ``missing``, or
    ``inaccessible`` for a process that is there and shows nothing (another user's).

    ``missing`` is the kernel's own answer that no such process exists, never a failed read.
    """
    if not _pid(pid):
        return "missing", None
    try:
        import ctypes
        buffer = ctypes.create_string_buffer(_BSDINFO_SIZE)
        # The third argument asks for a zombie too.
        got = _library("proc").proc_pidinfo(pid, _BSDINFO, 1, buffer, _BSDINFO_SIZE)
        found = bsdinfo_row(pid, buffer.raw[:got]) if got == _BSDINFO_SIZE else None
    except (OSError, AttributeError, TypeError, ValueError):
        found = None
    if found is not None:
        return "present", found
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return "missing", None
    except OSError:
        pass
    return "inaccessible", None


def coalition(pid: int) -> int | None:
    """macOS: the coalition of the launchd job or application the process belongs to; None when unread."""
    raw = _darwin_info(pid, _COALITIONINFO, _COALITIONINFO_SIZE)
    number = 0 if raw is None else struct.unpack_from("=Q", raw, 0)[0]
    return number or None


def resident_bytes(pid: int) -> int | None:
    """macOS: the process's resident memory; None when unread."""
    raw = _darwin_info(pid, _TASKINFO, _TASKINFO_SIZE)
    return None if raw is None else struct.unpack_from("=Q", raw, 8)[0]


def lineage_environ(pid: int) -> list[bytes]:
    """macOS: the environment entries the process started with, as far as its lineage shows them.

    The kernel shows no environment of Apple's own programs (``/bin/sh``, ``/bin/sleep``). A
    process starts with its parent's, so the nearest live ancestor that shows one answers for
    it. A lineage that begins at another user's process carries none of ours: empty.
    FileNotFoundError when the process is gone; PermissionError when it cannot be told: an
    Apple program under launchd is an orphan or launchd's own, and only ``coalition`` tells
    another application's.
    """
    visibility, process = observed(pid)
    if visibility == "missing" or process is not None and process["state"] == "Z":
        raise FileNotFoundError(pid)
    for _step in range(_ANCESTOR_LIMIT):
        if process is None:
            break
        entries = environ(process["pid"])
        if entries:
            return entries
        if process["parent"] <= _LAUNCHD:
            break
        try:
            os.kill(process["parent"], 0)
        except PermissionError:
            return []
        except OSError:
            break
        above = observed(process["parent"])[1]
        # A younger "parent" is another process that took the number of one that ended.
        if above is None or above["state"] == "Z" or int(above["start"]) > int(process["start"]):
            break
        process = above
    raise PermissionError(pid)


def process_groups() -> dict[int, list[tuple[int, str, str]]] | None:
    """macOS: every process as ``(pid, start, state)`` by process group; None when unread.

    A zombie is there with its state, as in Linux ``/proc``. Another user's process (a ``sudo``
    child) shows only its group: no start, state ``?``.
    """
    listed = pids()
    if listed is None:
        return None
    groups = {}
    for pid in listed:
        visibility, process = observed(pid)
        if process is not None:
            groups.setdefault(process["pgid"], []).append((pid, process["start"], process["state"]))
        elif visibility == "inaccessible":
            try:
                groups.setdefault(os.getpgid(pid), []).append((pid, "", "?"))
            except OSError:
                continue  # it ended
    return groups


def boot_session() -> str | None:
    """macOS: the kernel's identifier of this boot (``kern.bootsessionuuid``); None when unread."""
    try:
        import ctypes
        library = _library("c")
        library.sysctlbyname.argtypes = (ctypes.c_char_p, ctypes.c_void_p, ctypes.POINTER(ctypes.c_size_t),
                                         ctypes.c_void_p, ctypes.c_size_t)
        library.sysctlbyname.restype = ctypes.c_int
        buffer, size = ctypes.create_string_buffer(64), ctypes.c_size_t(64)
        if library.sysctlbyname(b"kern.bootsessionuuid", buffer, ctypes.byref(size), None, 0) != 0:
            return None
        return buffer.value.decode("ascii") or None
    except (OSError, AttributeError, TypeError, ValueError):
        return None


def machine_id() -> str | None:
    """macOS: this Mac's hardware identifier as 32 hex digits; None when unread."""
    try:
        import ctypes
        library = _library("c")
        library.gethostuuid.argtypes, library.gethostuuid.restype = (ctypes.c_void_p, ctypes.c_void_p), ctypes.c_int
        buffer, wait = ctypes.create_string_buffer(16), (ctypes.c_long * 2)(1, 0)
        return buffer.raw.hex() if library.gethostuuid(buffer, wait) == 0 and any(buffer.raw) else None
    except (OSError, AttributeError, TypeError, ValueError):
        return None


def descriptor_path(descriptor: int) -> str | None:
    """The path of the file this process holds open at ``descriptor``; None when unread."""
    try:
        if sys.platform != "darwin":
            return os.readlink(f"/proc/self/fd/{descriptor}")
        import fcntl
        path = fcntl.fcntl(descriptor, fcntl.F_GETPATH, bytes(_PATH_SIZE)).split(b"\0", 1)[0]
        return os.fsdecode(path) or None
    except (OSError, AttributeError, ValueError):
        return None


def holds_exclusive_lock(descriptor: int) -> bool:
    """macOS: whether ``descriptor`` itself holds the exclusive ``flock`` of its file.

    Linux reads that from ``fdinfo``. Here the file is opened once more: a shared request on that
    second description is refused only while somebody holds the exclusive lock, and then the same
    exclusive request on ``descriptor``, which changes nothing for its holder, is refused when
    the holder is somebody else.
    """
    import fcntl
    path = descriptor_path(descriptor)
    if path is None:
        return False
    try:
        other = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    except OSError:
        return False
    try:
        if not os.path.sameopenfile(descriptor, other):
            return False
        try:
            fcntl.flock(other, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
    except OSError:
        return False
    finally:
        os.close(other)
