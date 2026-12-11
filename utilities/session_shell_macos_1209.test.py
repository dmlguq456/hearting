"""The session shell on macOS (12-09): the panel starts and the session binds, read through libproc and `ps`.

Every macOS reading is a sample measured on the person's Mac (process_row.test.py), served
through the same ctypes calls the code makes. Linux behavior is checked to stay as it was.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import fcntl
import importlib.util
from pathlib import Path
import socket
import stat
import struct
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "utilities/session-shell")]
_spec = importlib.util.spec_from_file_location("process_row_samples", ROOT / "utilities/process_row.test.py")
samples = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(samples)
import dispatch_contract_process
import pane_ownership
import pty_owner
import session_shell

UID = os.getuid()
SID = "00000000-0000-4000-8000-000000000052"
BROKER, HOST, NATIVE = 82650, 82651, 82652
# What `ps` printed for each on the Mac's terminal ttys000 (the host's line is the measured one).
PS = {BROKER: "  501 82000 Ss+  16/0 Wed Dec  9 07:28:20 2026",
      HOST: samples.PS_LINE,
      NATIVE: "  501 82650 S+   16/3 Wed Dec  9 07:30:15 2026"}


def darwin(arguments=None, children=None, extra=None):
    rows = {BROKER: samples.bsdinfo(pid=BROKER, parent=82000, uid=UID, start=1796801300, tdev=samples.TTYS000,
                                    pgid=BROKER, tpgid=NATIVE),
            HOST: samples.bsdinfo(pid=HOST, parent=BROKER, uid=UID, start=1796801414),
            NATIVE: samples.bsdinfo(pid=NATIVE, parent=BROKER, uid=UID, start=1796801415, tdev=samples.TTYS000 + 3,
                                    pgid=NATIVE, tpgid=NATIVE)}
    rows.update(extra or {})
    return samples.FakeDarwin(rows=rows, arguments=arguments, children=children).installed()


@contextlib.contextmanager
def without(module, name):
    """The module as a build that lacks ``name`` (macOS Python has no socket.SO_PEERCRED)."""
    missing = object()
    saved = module.__dict__.pop(name, missing)
    try:
        yield
    finally:
        if saved is not missing:
            setattr(module, name, saved)


def node_token(pid):
    return samples.node("console.log(JSON.stringify(m.processRow(Number(process.argv[2]),"
                        "{platform:'darwin',ps:()=>process.argv[2]+' '+process.argv[3],uid:501})))", pid, PS[pid])


class PanelStartsTest(unittest.TestCase):
    """P1: the launcher, the host and the backend read one identity on macOS."""

    def test_session_identity_reads_libproc_and_keeps_its_filters(self):
        zombie = samples.bsdinfo(pid=82653, parent=BROKER, uid=UID, status=5)
        other = samples.bsdinfo(pid=82654, parent=BROKER, uid=UID + 1)
        with darwin(extra={82653: zombie, 82654: other}):
            self.assertEqual(session_shell.process(HOST), {"pid": HOST, "start": "1796801414", "parent": BROKER, "uid": UID})
            self.assertIsNone(session_shell.process(82653))
            self.assertIsNone(session_shell.process(82654))
            self.assertIsNone(session_shell.process(82699))
            self.assertEqual(pty_owner.birth(HOST), "1796801414")
            with self.assertRaises(ProcessLookupError):
                pty_owner.birth(82699)

    @unittest.skipUnless(samples.NODE, "the session shell host's Node")
    def test_a_binding_the_host_writes_from_ps_is_valid_to_the_python_side(self):
        tokens = {pid: node_token(pid) for pid in PS}
        with darwin():
            # The launcher hands its own libproc start to the host, which checks it against `ps`.
            self.assertEqual(pty_owner.birth(BROKER), tokens[BROKER]["start"])
            binding = {"schema": session_shell.SCHEMA, "harness": "claude", "sid": SID, "incarnation": "a" * 48,
                       "socket": "/tmp/hearting-shell-x/control.sock",
                       "host_pid": HOST, "host_start": tokens[HOST]["start"],
                       "native_pid": NATIVE, "native_start": tokens[NATIVE]["start"],
                       "broker_pid": BROKER, "broker_start": pty_owner.birth(BROKER)}
            self.assertTrue(session_shell.valid_binding(binding))
            self.assertFalse(session_shell.valid_binding(dict(binding, native_start=str(int(binding["native_start"]) + 1))))

    def test_no_pidfd_outside_linux_and_the_birth_check_guards_the_signal(self):
        opened = mock.Mock(side_effect=AssertionError("no pidfd call on macOS"))
        with mock.patch.object(pty_owner.sys, "platform", "darwin"), \
                mock.patch.object(pty_owner.os, "pidfd_open", opened, create=True):
            self.assertIsNone(pty_owner._pidfd_open(HOST))

    def test_without_memfd_held_input_is_a_private_unlinked_file(self):
        with tempfile.TemporaryDirectory(prefix="held-", dir="/tmp") as directory, \
                mock.patch.object(pty_owner.os, "memfd_create", None, create=True):
            fd = pty_owner.held_input(directory)
            self.addCleanup(os.close, fd)
            self.assertEqual(os.listdir(directory), [])
            info = os.fstat(fd)
            self.assertTrue(stat.S_ISREG(info.st_mode))
            self.assertEqual((info.st_nlink, stat.S_IMODE(info.st_mode)), (0, 0o600))
            self.assertTrue(fcntl.fcntl(fd, fcntl.F_GETFD) & fcntl.FD_CLOEXEC)
            # The host appends, the input owner preads, then truncates and rewinds: as on a memfd.
            os.write(fd, b"held ")
            os.write(fd, b"human")
            self.assertEqual(os.pread(fd, 64, 5), b"human")
            os.ftruncate(fd, 0)
            os.lseek(fd, 0, os.SEEK_SET)
            self.assertEqual(os.fstat(fd).st_size, 0)

    def test_an_error_of_any_kind_before_the_fork_runs_the_original_cli(self):
        # On macOS 12-09 os.memfd_create raised AttributeError here and the person lost their CLI.
        before = sorted(os.listdir("/proc/self/fd")) if os.path.isdir("/proc/self/fd") else None
        forked = mock.Mock(side_effect=AssertionError("no fork after a failed start"))
        with tempfile.TemporaryDirectory(prefix="start-", dir="/tmp") as directory, \
                mock.patch.object(pty_owner.termios, "tcgetattr", return_value=[0] * 7), \
                mock.patch.object(pty_owner.os, "get_terminal_size", return_value=os.terminal_size((100, 30))), \
                mock.patch.object(pty_owner, "channels", side_effect=AttributeError("no such socket constant")), \
                mock.patch.object(pty_owner.pty, "fork", forked):
            with self.assertRaises(pty_owner.BeforeStartError):
                pty_owner.run("claude", ["claude"], ["claude"], "node", Path(directory) / "host.cjs", {}, directory)
        forked.assert_not_called()
        if before is not None:
            self.assertEqual(sorted(os.listdir("/proc/self/fd")), before)

    def test_without_procfs_an_absent_process_is_unresolved_not_dead(self):
        with tempfile.TemporaryDirectory(prefix="proc-", dir="/tmp") as fake:
            proc = Path(fake)
            with mock.patch.object(dispatch_contract_process, "Path",
                                   lambda value, *rest: proc if str(value) == "/proc" else Path(value, *rest)):
                self.assertEqual(dispatch_contract_process._proc_observation(HOST), ("inaccessible", "", ""))
                self.assertEqual(dispatch_contract_process.process_identity_disposition(HOST, "1796801414"), "unresolved")
                (proc / "self").mkdir()
                self.assertEqual(dispatch_contract_process._proc_observation(HOST), ("missing", "", ""))
                self.assertEqual(dispatch_contract_process.process_identity_disposition(HOST, "1796801414"), "dead")

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux /proc")
    def test_on_linux_a_gone_process_is_still_dead(self):
        self.assertEqual(dispatch_contract_process._proc_observation(4199999), ("missing", "", ""))
        self.assertEqual(dispatch_contract_process.process_identity_disposition(4199999, "1"), "dead")


class Stream:
    def __init__(self):
        self.asked = []

    def getsockopt(self, level, option, size):
        self.asked.append((level, option, size))
        if (level, option) == (0, 2):
            return struct.pack("i", HOST)
        if (level, option) == (0, 1):
            return struct.pack("IIh", 0, 501, 1).ljust(76, b"\0")
        raise OSError("unexpected option")


class SessionBindsTest(unittest.TestCase):
    """P2: the hook finds its native, and the control socket checks its peer, on macOS."""

    def test_the_socket_peer_is_read_with_local_peerpid_and_local_peercred(self):
        stream = Stream()
        with without(socket, "SO_PEERCRED"), mock.patch.object(session_shell.sys, "platform", "darwin"):
            self.assertEqual(session_shell._peer(stream), (HOST, 501))
        self.assertEqual(stream.asked, [(0, 2, 4), (0, 1, 76)])

    def test_a_platform_without_peer_credentials_leaves_control_unavailable_not_raised(self):
        with tempfile.TemporaryDirectory(prefix="ctl-", dir="/tmp") as directory:
            path = os.path.join(directory, "control.sock")
            server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(server.close)
            server.bind(path)
            server.listen(1)
            os.chmod(path, 0o600)
            binding = {"harness": "claude", "sid": SID, "incarnation": "a" * 48, "host_pid": HOST, "host_start": "1",
                       "native_pid": NATIVE, "native_start": "2", "socket": path}
            with mock.patch.object(session_shell, "valid_binding", return_value=True), \
                    without(socket, "SO_PEERCRED"), mock.patch.object(session_shell.sys, "platform", "sunos5"):
                self.assertEqual(session_shell.control(binding, "status"),
                                 {"ok": False, "reason": "control-unavailable", "not_started": True})

    def test_the_hook_finds_its_native_through_libproc_and_kern_procargs2(self):
        hook, shell, claude = 90003, 90002, 90001
        rows = {hook: samples.bsdinfo(pid=hook, parent=shell, uid=UID, start=1796801500),
                shell: samples.bsdinfo(pid=shell, parent=claude, uid=UID, start=1796801499),
                claude: samples.bsdinfo(pid=claude, parent=BROKER, uid=UID, start=1796801415, tdev=samples.TTYS000,
                                        pgid=claude, tpgid=claude)}
        arguments = {hook: samples.procargs([b"python3", b"session_shell.py", b"hook"], [b"HOME=/Users/u"]),
                     shell: samples.procargs([b"/bin/sh", b"-c", b"hook"], [b"HOME=/Users/u"]),
                     claude: samples.procargs([b"claude", b"--resume"], [b"HOME=/Users/u", b"HEARTING_SHELL_SOCKET=/s"]),
                     91000: samples.procargs([b"claude", b"daemon"], []),
                     91001: samples.procargs([b"codex"], [b"AGENT_DISPATCH_CHILD=1"])}
        with darwin(arguments=arguments, extra=rows):
            record, service = pane_ownership._caller_runtime(hook, "claude")
            self.assertEqual(record, (claude, BROKER, claude, samples.TTYS000, claude, "1796801415"))
            self.assertFalse(service)
            self.assertFalse(pane_ownership._registered_worker(claude))
            self.assertTrue(pane_ownership._registered_worker(91001))
            self.assertTrue(pane_ownership._registered_worker(91999))  # unread: a worker, as on Linux
            self.assertEqual(pane_ownership._runtime(91000), ("claude", True))
            self.assertEqual(pane_ownership._runtime(91999), ("", False))
            self.assertEqual(pane_ownership._native_user_tui(claude, "claude"), True)

    def test_a_window_behind_the_installed_release_is_seen_on_macos(self):
        launch = b"/hearting-new/utilities/session-shell/host.cjs"
        arguments = {HOST: samples.procargs([b"node", launch], [b"HEARTING_SHELL_HOST_PATH=" + launch]),
                     82660: samples.procargs([b"python3", b"/hearting-old/utilities/session_shell.py", b"backend"], []),
                     82661: samples.procargs([b"python3", b"/hearting-new/utilities/session_shell.py", b"backend"], [])}
        binding = {"host_pid": HOST, "native_pid": NATIVE}
        with mock.patch.object(session_shell, "valid_binding", return_value=True):
            with darwin(arguments=arguments, children={HOST: [82660]}):
                self.assertIs(session_shell.release_behind(binding), True)
            with darwin(arguments=arguments, children={HOST: [82661]}):
                self.assertIs(session_shell.release_behind(binding), False)
            with darwin(arguments={}, children={HOST: [82661]}):
                self.assertIsNone(session_shell.release_behind(binding))

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux /proc")
    def test_on_linux_pane_identity_is_the_proc_stat_reading(self):
        pid = os.getpid()
        fields = Path(f"/proc/{pid}/stat").read_text().rsplit(")", 1)[1].split()
        self.assertEqual(pane_ownership._process(pid), (pid, int(fields[1]), int(fields[2]), int(fields[4]),
                                                        int(fields[5]), fields[19]))
        self.assertEqual(session_shell.process(pid)["start"], fields[19])
        self.assertEqual(pty_owner.birth(pid), fields[19])


if __name__ == "__main__":
    unittest.main()
