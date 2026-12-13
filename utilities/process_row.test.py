"""One process's identity: Linux values unchanged; macOS rows from the measured libproc and `ps` samples.

The macOS samples are the ones read on the person's Mac (MACOS-FACTS-1209): the 136-byte
`proc_bsdinfo` with its measured offsets and the `ps -o uid=,ppid=,stat=,tdev=,lstart=`
line exactly as it printed. Python (libproc) and the Node host (`ps`) must give the same
start token for one process, or no binding matches.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import ctypes
import json
from pathlib import Path
import shutil
import struct
import subprocess
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))
import process_row

ROW_CJS = str(ROOT / "utilities/session-shell/process-row.cjs")
NODE = shutil.which("node")
# `LC_ALL=C TZ=UTC /bin/ps -o uid=,ppid=,stat=,tdev=,lstart= -p <pid>` on the Mac, as printed (12-09).
PS_LINE = "  501 82650 Ss     ?? Wed Dec  9 07:30:14 2026    "
# Its libproc pbi_start_tvsec, measured equal to that lstart in UTC.
START = 1796801414
TTYS000 = 16 << 24  # `ps -o tdev=` 16/0, libproc e_tdev and the tty's st_rdev (268435456)


def bsdinfo(pid=82651, parent=82650, uid=501, status=3, pgid=82651, tdev=0xFFFFFFFF, tpgid=0,
            start=START, usec=419000):
    """A PROC_PIDTBSDINFO reading laid out at the offsets measured on macOS 26 arm64."""
    raw = bytearray(136)
    struct.pack_into("=I", raw, 4, status)
    struct.pack_into("=III", raw, 12, pid, parent, uid)
    raw[48:55] = b"python3"
    struct.pack_into("=I", raw, 100, pgid)
    struct.pack_into("=II", raw, 108, tdev, tpgid)
    struct.pack_into("=QQ", raw, 120, start, usec)
    return bytes(raw)


def procargs(argv, env, apple=(b"executable_path=/usr/bin/python3", b"ptr_munge=")):
    """A KERN_PROCARGS2 reading: argc, the executable path, padding, argv, env, then Apple's strings."""
    return (struct.pack("=i", len(argv)) + b"/usr/bin/python3\0" + b"\0" * 7
            + b"".join(word + b"\0" for word in argv) + b"".join(entry + b"\0" for entry in env)
            + b"\0" + b"".join(entry + b"\0" for entry in apple))


class FakeDarwin:
    """libproc and libc as process_row calls them through ctypes, answering from samples."""

    def __init__(self, rows=None, arguments=None, children=None):
        self.rows, self.arguments, self.kids = rows or {}, arguments or {}, children or {}

    def proc_pidinfo(self, pid, flavor, _arg, buffer, size):
        raw = self.rows.get(pid)
        if raw is None or flavor != 3 or size < len(raw):
            return 0
        ctypes.memmove(buffer, raw, len(raw))
        return len(raw)

    def proc_listchildpids(self, pid, buffer, _size):
        if self.kids.get(pid) == "fail":  # the call itself failed: 0, with errno set
            ctypes.set_errno(1)
            return 0
        for index, child in enumerate(self.kids.get(pid, ())):
            buffer[index] = child
        return len(self.kids.get(pid, ()))

    def exists(self, pid):
        return pid == 1 or any(pid in known for known in (self.rows, self.arguments, self.kids))

    def sysctl(self, mib, _count, old, size, _new, _new_size):
        raw = self.arguments.get(mib[2])
        if raw is None or (mib[0], mib[1]) != (1, 49):
            return -1
        if old is None:
            size._obj.value = len(raw) + 64
        else:
            ctypes.memmove(old, raw, len(raw))
            size._obj.value = len(raw)
        return 0

    def installed(self):
        """Run as macOS with this fake behind libproc and libc."""
        stack = mock.patch.dict(process_row._native, {"proc": self, "c": self})
        platform = mock.patch.object(process_row.sys, "platform", "darwin")
        exists = mock.patch.object(process_row, "_exists", self.exists)
        return _Both(stack, platform, exists)


class _Both:
    """Several patches as one; any that entered are undone if a later one cannot enter."""

    def __init__(self, *patches):
        self.patches = patches
        self.stack = None

    def __enter__(self):
        with contextlib.ExitStack() as stack:
            for patch in self.patches:
                stack.enter_context(patch)
            self.stack = stack.pop_all()
        return self

    def __exit__(self, *exc):
        return self.stack.__exit__(*exc)


def node(script, *args):
    done = subprocess.run([NODE, "-e", "const m=require(process.argv[1]);" + script, ROW_CJS, *map(str, args)],
                          capture_output=True, text=True, timeout=30, check=True)
    return json.loads(done.stdout)


class LinuxRowTest(unittest.TestCase):
    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux /proc")
    def test_linux_row_is_the_proc_stat_reading_it_replaces(self):
        pid = os.getpid()
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        self.assertEqual(process_row.row(pid), {
            "pid": pid, "start": fields[19], "parent": int(fields[1]), "uid": os.stat(f"/proc/{pid}").st_uid,
            "state": fields[0], "tty": int(fields[4]), "pgid": int(fields[2]), "tpgid": int(fields[5])})
        self.assertEqual(process_row.argv(pid), Path(f"/proc/{pid}/cmdline").read_bytes().split(b"\0"))
        self.assertEqual(process_row.environ(pid), Path(f"/proc/{pid}/environ").read_bytes().split(b"\0"))

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux /proc")
    def test_linux_children_and_an_unread_process(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        self.assertIn(child.pid, process_row.children(os.getpid()))
        for pid in (0, -1, 4199999, "1", None):
            self.assertIsNone(process_row.row(pid))
        self.assertIsNone(process_row.argv(4199999))
        self.assertIsNone(process_row.environ(4199999))
        self.assertIsNone(process_row.children(4199999))


class DarwinRowTest(unittest.TestCase):
    def test_bsdinfo_reading_at_the_measured_offsets(self):
        self.assertEqual(process_row.bsdinfo_row(82651, bsdinfo()), {
            "pid": 82651, "start": "1796801414", "parent": 82650, "uid": 501, "state": "S",
            "tty": 0, "pgid": 82651, "tpgid": 0})
        on_terminal = process_row.bsdinfo_row(82651, bsdinfo(tdev=TTYS000, tpgid=82651))
        self.assertEqual((on_terminal["tty"], on_terminal["tpgid"]), (268435456, 82651))
        self.assertEqual(process_row.bsdinfo_row(82651, bsdinfo(status=5))["state"], "Z")

    def test_a_short_foreign_or_unstarted_reading_is_none(self):
        self.assertIsNone(process_row.bsdinfo_row(82651, bsdinfo()[:120]))
        self.assertIsNone(process_row.bsdinfo_row(82652, bsdinfo()))
        self.assertIsNone(process_row.bsdinfo_row(82651, bsdinfo(start=0)))

    def test_procargs_reading_is_argv_and_the_environment_before_apples_strings(self):
        raw = procargs([b"python3", b"session_shell.py", b"backend"], [b"HOME=/Users/u", b"A=b=c"])
        self.assertEqual(process_row.procargs_parts(raw),
                         ([b"python3", b"session_shell.py", b"backend"], [b"HOME=/Users/u", b"A=b=c"]))
        self.assertIsNone(process_row.procargs_parts(b"\1\0"))
        self.assertIsNone(process_row.procargs_parts(struct.pack("=i", 5) + b"/x\0a\0"))

    def test_macos_reads_go_through_libproc_and_kern_procargs2(self):
        fake = FakeDarwin(rows={82651: bsdinfo()},
                          arguments={82651: procargs([b"node", b"host.cjs"], [b"HEARTING_SHELL_HOST_PATH=/h"])},
                          children={82651: [82660, 82661]})
        with fake.installed():
            self.assertEqual(process_row.row(82651)["start"], "1796801414")
            self.assertEqual(process_row.argv(82651), [b"node", b"host.cjs"])
            self.assertEqual(process_row.environ(82651), [b"HEARTING_SHELL_HOST_PATH=/h"])
            self.assertEqual(process_row.children(82651), {82660, 82661})
            # Another user's process (libproc returns 0, sysctl EINVAL) is unread, never guessed.
            self.assertIsNone(process_row.row(1))
            self.assertIsNone(process_row.argv(1))
            self.assertEqual(process_row.children(1), set())

    def test_a_missing_library_is_an_unread_process(self):
        with mock.patch.object(process_row.sys, "platform", "darwin"), \
                mock.patch.object(process_row, "_library", side_effect=OSError("no libproc")):
            self.assertIsNone(process_row.row(82651))
            self.assertIsNone(process_row.environ(82651))
            self.assertIsNone(process_row.children(82651))


@unittest.skipUnless(NODE, "the session shell host's Node")
class NodeAgreementTest(unittest.TestCase):
    def test_node_reads_the_measured_ps_line_as_the_same_start_token(self):
        row = node("console.log(JSON.stringify(m.psRow(82651,process.argv[2])))", PS_LINE)
        self.assertEqual(row, {"pid": 82651, "start": "1796801414", "parent": 82650, "uid": 501, "state": "S", "tty": 0})
        # Python's libproc token for the same process is the same string.
        self.assertEqual(row["start"], process_row.bsdinfo_row(82651, bsdinfo())["start"])

    def test_node_terminal_number_is_libprocs_e_tdev(self):
        numbers = node("console.log(JSON.stringify(['16/0','16/3','??',''].map(m.terminalNumber)))")
        self.assertEqual(numbers, [268435456, 268435459, 0, 0])
        self.assertEqual(numbers[0], process_row.bsdinfo_row(82651, bsdinfo(tdev=TTYS000))["tty"])

    def test_node_macos_row_is_live_owned_and_not_a_zombie(self):
        rows = node(
            "const ps=t=>()=>{if(t===null)throw Error('ps: exit 1');return t;};"
            "const at=(t,uid=501)=>m.processRow(82651,{platform:'darwin',ps:ps(t),uid});"
            "const line='82651 '+process.argv[2];"
            "console.log(JSON.stringify([at(line),at(line,502),"
            "at('82651   501 82650 Z      ?? Wed Dec  9 07:30:14 2026'),at('ps: etimes: keyword not found'),at(null),"
            "at('82652 '+process.argv[2]),m.processRow(1,{platform:'darwin',ps:ps(line),uid:501})]))", PS_LINE)
        self.assertEqual(rows, [{"pid": 82651, "start": "1796801414", "parent": 82650},
                                None, None, None, None, None, None])

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux /proc")
    def test_on_linux_node_and_python_read_the_same_identity(self):
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.addCleanup(child.wait)
        self.addCleanup(child.kill)
        row = node("console.log(JSON.stringify(m.processRow(Number(process.argv[2]))))", child.pid)
        python = process_row.row(child.pid)
        self.assertEqual(row, {"pid": child.pid, "start": python["start"], "parent": python["parent"]})


if __name__ == "__main__":
    unittest.main()
