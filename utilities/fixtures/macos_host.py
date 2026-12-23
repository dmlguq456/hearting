"""A Mac as Hearting's Python sees one, on a Linux test machine.

``environment(directory, env)`` returns the environment under which every Python process of
a fixture starts with this module installed (through ``sitecustomize``): ``sys.platform`` is
``darwin``, ``/proc`` is not there, the Linux-only calls are gone, and libproc and sysctl
answer from the real process table in the layouts measured on the person's Mac
(MACOS-FACTS-1209). Only the fixture's own processes are this user's; every other process
reads as another user's does on a Mac (nothing at all).

What a Mac withholds is withheld here too: the environment of Apple's own programs
(``/bin/sh``, ``/bin/sleep``), a zombie unless it is asked for, and the parent of an orphan
(launchd adopts it, and from then on the kernel names launchd as its starter too, measured
2026-12-22). ``ORIGIN=application`` in a process's environment makes an orphan one that
launchd started for another job or application: only its coalition differs.
"""
from __future__ import annotations

import errno
import os
from pathlib import Path
import struct
import sys
import time
import types

MARK = "HEARTING_FAKE_MACOS"
ORIGIN = "HEARTING_FAKE_ORIGIN"
_APPLE = ("/bin/", "/sbin/", "/usr/bin/", "/usr/sbin/")
_NOT_APPLE = ("python", "node", "git", "claude", "codex", "opencode")
_STATE = {"I": 1, "R": 2, "S": 3, "D": 3, "T": 4, "t": 4, "Z": 5}
BOOT_SESSION = "8A3C1C9E-6E1B-4C55-9D0B-0D1C2B3A4F50"
HOST_UUID = bytes(range(16))


def environment(directory, env) -> dict:
    """``env`` with this host installed in every Python process started under it."""
    site = Path(directory)
    site.mkdir(parents=True, exist_ok=True)
    (site / "sitecustomize.py").write_text(
        f"import sys\nsys.path.append({str(Path(__file__).parent)!r})\n"
        "import macos_host\nmacos_host.install()\n", encoding="utf-8")
    (site / "caller").write_text(str(os.getpid()), encoding="ascii")
    path = os.pathsep.join(filter(None, (str(site), env.get("PYTHONPATH", ""))))
    return {**env, "PYTHONPATH": path, MARK: str(site)}


class _Table:
    """The fixture's processes, read from the real ``/proc``."""

    def __init__(self):
        self.open, self.listdir, self.readlink = open, os.listdir, os.readlink
        self.mark = f"{MARK}={os.environ[MARK]}".encode()
        self.caller = int(Path(os.environ[MARK], "caller").read_text(encoding="ascii"))
        with open("/proc/stat", encoding="ascii") as handle:
            self.boot = next(int(line.split()[1]) for line in handle if line.startswith("btime "))
        self.ticks = os.sysconf("SC_CLK_TCK")

    def read(self, pid, name):
        with self.open(f"/proc/{pid}/{name}", "rb") as handle:
            return handle.read()

    def stat(self, pid):
        return self.read(pid, "stat").rpartition(b")")[2].decode("ascii").split()

    def environ(self, pid):
        raw = self.read(pid, "environ")
        for _ in range(50):  # empty for some ms while a process just started becomes its program; a Mac names that process all along
            if raw or self.stat(pid)[20] == "0":  # (no memory: a kernel thread, which has none to come)
                break
            time.sleep(0.002)
            raw = self.read(pid, "environ")
        return [item for item in raw.split(b"\0") if item]

    def mine(self, pid):
        """The stat fields of a process of this fixture; None for any other."""
        try:
            fields = self.stat(pid)
            if fields[0] == "Z":  # its environment is gone; its parent is this fixture's
                parent = int(fields[1])
                return fields if parent == self.caller or self.mark in self.environ(parent) else None
            return fields if self.mark in self.environ(pid) else None
        except (OSError, ValueError, IndexError):
            return None

    def pids(self):
        return [int(name) for name in self.listdir("/proc") if name.isdigit()]

    def parent(self, fields):
        return self.adopted(int(fields[1]))

    def adopted(self, parent):
        """The parent pid; launchd's for an orphan, whoever adopted it on this machine."""
        return parent if parent == self.caller or self.mine(parent) is not None else 1

    def seconds(self, fields):
        return self.boot + int(fields[19]) // self.ticks

    def came_from(self, pid, origin):
        return f"{ORIGIN}={origin}".encode() in self.environ(pid)

    def coalition(self, pid):
        """The fixture's one application, or another one."""
        return 7000 + self.came_from(pid, "application")

    def unique(self, pid, fields):
        """``(own unique id, its parent's)``: launchd's 1 for every orphan, whoever started it."""
        parent = self.parent(fields)
        return pid + 1000, 1 if parent == 1 else parent + 1000


class _Library:
    def __init__(self, **functions):
        for name, function in functions.items():
            setattr(self, name, function)

    def __getitem__(self, name):
        return getattr(self, name)


def _fill(buffer, payload):
    import ctypes
    ctypes.memmove(buffer, payload, len(payload))
    return len(payload)


def _libproc(table):
    import ctypes

    def bsdinfo(pid, fields):
        raw = bytearray(136)
        struct.pack_into("=I", raw, 4, _STATE.get(fields[0], 3))
        struct.pack_into("=III", raw, 12, pid, table.parent(fields), os.getuid())
        struct.pack_into("=I", raw, 100, int(fields[2]))
        struct.pack_into("=II", raw, 108, int(fields[4]) or 0xFFFFFFFF, max(int(fields[5]), 0))
        struct.pack_into("=Q", raw, 120, table.seconds(fields))
        return bytes(raw)

    def pidinfo(pid, flavor, arg, buffer, size):
        if (pid, flavor) == (1, 17):  # these two need no privilege
            return _fill(buffer, bytes(16) + struct.pack("=QQ", 1, 0) + bytes(24))
        if (pid, flavor) == (table.caller, 20):
            return _fill(buffer, struct.pack("=5Q", 7000, 0, 0, 0, 0))
        fields = table.mine(pid)
        if fields is None or fields[0] == "Z" and not (arg and flavor in (3, 17)):
            ctypes.set_errno(errno.ESRCH)
            return 0
        if flavor == 3:
            return _fill(buffer, bsdinfo(pid, fields))
        if flavor == 17:
            return _fill(buffer, bytes(16) + struct.pack("=QQ", *table.unique(pid, fields)) + bytes(24))
        if flavor == 20:
            return _fill(buffer, struct.pack("=5Q", table.coalition(pid), 0, 0, 0, 0))
        if flavor == 4:
            resident = int(table.read(pid, "statm").split()[1]) * os.sysconf("SC_PAGE_SIZE")
            return _fill(buffer, struct.pack("=QQ", 0, resident) + bytes(80))
        if flavor == 9:
            path = os.fsencode(table.readlink(f"/proc/{pid}/cwd"))
            return _fill(buffer, (bytes(152) + path).ljust(2352, b"\0"))
        ctypes.set_errno(errno.EINVAL)
        return 0

    def write_pids(found, buffer, size):
        if buffer is None:
            return len(found) + 20
        room = size // 4
        for at, pid in enumerate(found[:room]):
            buffer[at] = pid
        return min(len(found), room)

    def listallpids(buffer, size):
        return write_pids(table.pids(), buffer, size)

    def listpids(kind, uid, buffer, size):  # bytes written, unlike the two around it
        return 4 * write_pids([pid for pid in table.pids() if table.mine(pid)], buffer, size)

    def listchildpids(pid, buffer, size):
        rows = ((child, table.mine(child)) for child in table.pids())
        return write_pids([child for child, fields in rows if fields and table.parent(fields) == pid], buffer, size)

    def pidpath(pid, buffer, size):
        return _fill(buffer, os.fsencode(table.readlink(f"/proc/{pid}/exe"))) if table.mine(pid) else 0

    def pidfdinfo(pid, descriptor, flavor, buffer, size):
        return 0

    return _Library(proc_pidinfo=pidinfo, proc_listallpids=listallpids, proc_listpids=listpids,
                    proc_listchildpids=listchildpids, proc_pidpath=pidpath, proc_pidfdinfo=pidfdinfo)


def _libc(table, real):
    import ctypes

    def arguments(pid):
        fields = table.mine(pid)
        if fields is None or fields[0] == "Z":
            return None
        words = table.read(pid, "cmdline").split(b"\0")[:-1]
        # The kernel keeps the path given to exec. What stands behind /bin/sleep differs by distribution.
        path = words[0] if words and words[0].startswith(b"/") else os.fsencode(table.readlink(f"/proc/{pid}/exe"))
        executable = os.fsdecode(path)
        padded = path + b"\0" * (8 - len(path) % 8)
        apple = executable.startswith(_APPLE) and not Path(executable).name.startswith(_NOT_APPLE)
        environ = [] if apple and pid != os.getpid() else table.environ(pid)
        return struct.pack("=i", len(words)) + padded + b"".join(word + b"\0" for word in (*words, *environ, b""))

    def answer(payload, buffer, size):
        if payload is None:
            ctypes.set_errno(errno.EINVAL)
            return -1
        length = size._obj
        if buffer is not None:
            payload = payload[:length.value]
            _fill(buffer, payload)
        length.value = len(payload)
        return 0

    def sysctl(mib, count, buffer, size, new, new_size):
        if tuple(mib[:2]) != (1, 49):
            return answer(None, buffer, size)
        try:
            return answer(arguments(mib[2]), buffer, size)
        except OSError:
            return answer(None, buffer, size)

    def sysctlbyname(name, buffer, size, new, new_size):
        return answer({b"kern.bootsessionuuid": BOOT_SESSION.encode() + b"\0"}.get(name), buffer, size)

    def gethostuuid(buffer, wait):
        _fill(buffer, HOST_UUID)
        return 0

    return _Library(sysctl=sysctl, sysctlbyname=sysctlbyname, gethostuuid=gethostuuid,
                    malloc_zone_pressure_relief=lambda *_: 0)


def _hide_proc():
    import builtins
    import io

    def hidden(path):
        try:
            name = os.fsdecode(path)
        except TypeError:
            return False
        return name == "/proc" or name.startswith("/proc/")

    def guard(module, name):
        real = getattr(module, name)

        def call(path=".", *args, **kwargs):
            if hidden(path):
                raise FileNotFoundError(errno.ENOENT, os.strerror(errno.ENOENT), os.fsdecode(path))
            return real(path, *args, **kwargs)
        setattr(module, name, call)

    for name in ("open", "stat", "lstat", "readlink", "listdir", "scandir", "access"):
        guard(os, name)
    guard(io, "open")
    builtins.open = io.open


def install():
    """Make this process one on a Mac. Called by ``sitecustomize`` before anything else runs."""
    if sys.platform == "darwin" or MARK not in os.environ:
        return
    import ctypes
    import ctypes.util
    import fcntl
    import signal
    import socket

    table, real_library, real_fcntl = _Table(), ctypes.CDLL, fcntl.fcntl
    libproc, libc = _libproc(table), _libc(table, real_library)

    def library(name, *args, **kwargs):
        text = str(name or "")
        if "libproc" in text:
            return libproc
        return libc if not text or "libc" in text or "libSystem" in text else real_library(name, *args, **kwargs)

    def file_control(descriptor, command, argument=0):
        if command != 50:
            return real_fcntl(descriptor, command, argument)
        number = descriptor if isinstance(descriptor, int) else descriptor.fileno()
        return os.fsencode(table.readlink(f"/proc/self/fd/{number}")).ljust(len(argument), b"\0")

    real_getppid, real_getpgid = os.getppid, os.getpgid

    def getpgid(pid):  # the kernel finds no zombie here
        if pid and table.stat(pid)[0] == "Z":
            raise ProcessLookupError(errno.ESRCH, os.strerror(errno.ESRCH))
        return real_getpgid(pid)

    os.getpgid = getpgid
    os.getppid = lambda: table.adopted(real_getppid())
    ctypes.CDLL = library
    ctypes.util.find_library = {"proc": "/usr/lib/libproc.dylib", "c": "/usr/lib/libc.dylib"}.get
    fcntl.F_GETPATH, fcntl.fcntl = 50, file_control
    for module, names in ((os, ("pidfd_open", "memfd_create", "waitid", "P_PIDFD")),
                          (signal, ("pidfd_send_signal",)), (socket, ("SO_PEERCRED",))):
        for name in names:
            if hasattr(module, name):
                delattr(module, name)
    sys.modules["_scproxy"] = types.SimpleNamespace(
        _get_proxy_settings=lambda: {}, _get_proxies=lambda: {})
    _hide_proc()
    sys.platform = "darwin"
