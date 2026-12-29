#!/usr/bin/env python3
"""Fleet rows, the Claude census and the question board on macOS (2026-12-22).

There is no `/proc` on a Mac, so Fleet showed no session, the question board always said
`observation incomplete`, and no census could finish. The same facts are now read through
`utilities/process_row.py`. The Mac here is libproc, sysctl and `ps` answering at the offsets
and in the forms measured on the person's Mac (MACOS-FACTS-1209); `/proc` does not exist in
it. A process that is there and gives nothing must stay unknown, never become gone.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import builtins
import contextlib
import ctypes
import json
from pathlib import Path
import stat
import struct
import subprocess
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "tools"), str(ROOT / "utilities")]

import claude_process_identity as identity  # noqa: E402
import human_gate_observation as observation  # noqa: E402
import human_wait_state as waits  # noqa: E402
import process_row  # noqa: E402
import questions  # noqa: E402
from fleet import collectors, control, session_tags  # noqa: E402
from fleet.collectors import codex, dispatch, herdr, opencode, procscan, steward  # noqa: E402

UID = os.geteuid()
ME = os.getpid()
# Claude Code's own procStart text and libproc's start second for one process (12-10).
CLAUDE_RECORD, CLAUDE_START = "Wed Dec  9 08:51:41 2026", 1796806301
TTYS000 = 16 << 24          # `ps -o tdev=` 16/0, `tty=` ttys000
NO_TERMINAL = 0xFFFFFFFF    # libproc e_tdev without one; `ps` prints `??`
CLAUDE, CODEX, OPENCODE, SHELL = 92063, 92100, 92200, 92050
SID = "00000000-0000-4000-8000-0000000000c1"
CODEX_SID = "00000000-0000-7000-8000-0000000000d1"


class Process:
    """One process as the Mac answers for it.

    `read`: "all"; "none" (there, and nothing of it reads); "zombie" (only its identity, and
    only when zombies are asked for).
    """

    def __init__(self, path, argv, *, target=None, cwd=None, env=(), files=(), parent=1, tty=NO_TERMINAL,
                 start=CLAUDE_START, uid=UID, read="all"):
        self.path, self.argv, self.target = path, [word.encode() for word in argv], target or path
        self.cwd, self.env, self.files = cwd, [entry.encode() for entry in env], list(files)
        self.parent, self.tty, self.start, self.uid, self.read = parent, tty, start, uid, read


class Mac:
    """libproc, libc and `ps` as `process_row` calls them."""

    def __init__(self, processes=None, *, foreign=("    0 /sbin/launchd", "  205 /usr/sbin/coreaudiod"),
                 mounted=(("/", "apfs", True), ("/System/Volumes/Data", "apfs", True)), ps_code=0, listed=True):
        self.processes = {ME: Process("/usr/bin/python3", ["python3", "fleet.py"]), **(processes or {})}
        self.foreign, self.mounted, self.ps_code, self.listed = foreign, mounted, ps_code, listed
        self.stalled, self.answer = set(), threading.Event()

    # -- libproc ---------------------------------------------------------------------------
    @staticmethod
    def _copy(buffer, raw, size):
        raw = raw[:size]
        ctypes.memmove(buffer, raw, len(raw))
        return len(raw)

    def proc_listallpids(self, buffer, size):
        pids = [1, 205, *self.processes]    # launchd and another daemon are other users'
        if buffer is None:
            return len(pids) + 19           # measured: an estimate above the count
        for index, pid in enumerate(pids[:size // 4]):
            buffer[index] = pid
        return len(pids)

    def proc_listpids(self, kind, uid, buffer, size):
        if not self.listed or (kind, uid) != (4, UID):
            return 0
        own = [pid for pid, process in self.processes.items() if process.uid == uid]
        for index, pid in enumerate(own):
            buffer[index] = pid
        return 4 * len(own)

    def proc_pidinfo(self, pid, flavor, arg, buffer, size):
        process = self.processes.get(pid)
        if process is None or process.read == "none" or process.read == "zombie" and (flavor, arg) != (3, 1):
            return 0
        if flavor == 3:
            raw = bytearray(136)
            struct.pack_into("=I", raw, 4, 5 if process.read == "zombie" else 3)
            struct.pack_into("=III", raw, 12, pid, process.parent, process.uid)
            struct.pack_into("=II", raw, 108, process.tty, 0)
            struct.pack_into("=QQ", raw, 120, process.start, 419000)
        elif flavor == 9 and process.cwd:
            if pid in self.stalled:
                self.answer.wait(20)
            raw = bytearray(2352)
            raw[152:152 + len(process.cwd)] = process.cwd.encode()
        elif flavor == 1:
            raw = b"".join(struct.pack("=iI", fd, 1) for fd, _path in process.files)
        else:
            return 0
        return self._copy(buffer, bytes(raw), size)

    def proc_pidfdinfo(self, pid, fd, _flavor, buffer, size):
        path = dict(self.processes[pid].files)[fd]
        raw = bytearray(1200)
        struct.pack_into("=H", raw, 28, stat.S_IFREG)
        raw[176:176 + len(path)] = path.encode()
        return self._copy(buffer, bytes(raw), size)

    def proc_pidpath(self, pid, buffer, size):
        process = self.processes.get(pid)
        return 0 if process is None or process.read != "all" else self._copy(buffer, process.target.encode(), size)

    # -- libc ------------------------------------------------------------------------------
    def sysctl(self, mib, _count, old, size, _new, _new_size):
        process = self.processes.get(mib[2])
        if process is None or process.read != "all":
            return -1
        path = process.path.encode() + b"\0"
        raw = (struct.pack("=i", len(process.argv)) + path + b"\0" * (-len(path) % 8)
               + b"".join(word + b"\0" for word in (*process.argv, *process.env)) + b"\0ptr_munge=\0")
        if old is not None:
            ctypes.memmove(old, raw, len(raw))
        size._obj.value = len(raw)
        return 0

    def __getitem__(self, name):
        if name != "getfsstat":
            raise AttributeError(name)      # Apple silicon has no `$INODE64` name

        def getfsstat(buffer, _size, flag):
            assert flag == 2, "MNT_NOWAIT: no mount is asked"
            raw = b""
            for point, kind, local in self.mounted:
                entry = bytearray(2168)
                struct.pack_into("=I", entry, 64, 0x1000 if local else 0)
                entry[72:72 + len(kind)] = kind.encode()
                entry[88:88 + len(point)] = point.encode()
                raw += bytes(entry)
            if buffer is not None:
                ctypes.memmove(buffer, raw, len(raw))
            return len(self.mounted)
        return getfsstat

    # -- the system around them ------------------------------------------------------------
    def kill(self, pid, signal):
        assert signal == 0, "a test never signals a process"
        if pid in self.processes:
            return
        raise PermissionError(1, "EPERM") if pid in (1, 205) else ProcessLookupError(3, "ESRCH")

    def run(self, argv, **_options):
        if argv[:2] == ["/bin/ps", "-axww"]:
            own = ["  %d %s" % (UID, " ".join(word.decode() for word in process.argv))
                   for process in self.processes.values()]
            return subprocess.CompletedProcess(argv, self.ps_code, "\n".join((*self.foreign, *own)).encode(), b"")
        raise FileNotFoundError(2, "not on this Mac", argv[0])   # GNU ps words, tmux, ss, herdr


@contextlib.contextmanager
def on(mac):
    """Run as that Mac: its libproc answers, and nothing under `/proc` exists."""
    def hidden(real):
        def call(path, *args, **kwargs):
            if isinstance(path, (str, os.PathLike)) and (os.fspath(path) + "/").startswith("/proc/"):
                raise FileNotFoundError(2, "No such file or directory", os.fspath(path))
            return real(path, *args, **kwargs)
        return call

    with contextlib.ExitStack() as stack:
        for owner, name in ((builtins, "open"), (os, "readlink"), (os, "listdir"), (os, "scandir"),
                            (os, "stat"), (os, "lstat"), (Path, "iterdir")):
            stack.enter_context(mock.patch.object(owner, name, hidden(getattr(owner, name))))
        stack.enter_context(mock.patch.dict(process_row._native, {"proc": mac, "c": mac}))
        stack.enter_context(mock.patch.object(process_row, "_unanswered", {}, create=True))
        stack.enter_context(mock.patch.object(subprocess, "run", mac.run))
        stack.enter_context(mock.patch.object(os, "kill", mac.kill))
        stack.enter_context(mock.patch.object(sys, "platform", "darwin"))
        try:
            yield mac
        finally:
            mac.answer.set()


class MacCase(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="fleet-mac-", dir="/tmp")
        self.addCleanup(directory.cleanup)
        self.home = Path(directory.name).resolve()
        self.claude_home = self.home / ".claude"
        (self.claude_home / "sessions").mkdir(parents=True, mode=0o700)
        self.rollouts = self.home / ".codex/sessions/2026/12/09"
        self.rollouts.mkdir(parents=True)
        environment = {"HOME": str(self.home), "CLAUDE_CONFIG_DIR": str(self.claude_home),
                       "CODEX_HOME": str(self.home / ".codex"), "XDG_STATE_HOME": str(self.home / "state"),
                       "XDG_DATA_HOME": str(self.home / "data"),
                       "FLEET_INTERACTION_STATE_DIR": str(self.home / "interactions")}
        patched = mock.patch.dict(os.environ, environment)
        patched.start()
        self.addCleanup(patched.stop)

    def record(self, pid=CLAUDE, sid=SID, start=CLAUDE_RECORD):
        path = self.claude_home / "sessions" / ("%d.json" % pid)
        path.write_text(json.dumps({"pid": pid, "sessionId": sid, "procStart": start, "cwd": "/Users/u/work"}))
        path.chmod(0o600)

    def claude(self, **options):
        return Process("/Users/u/.local/bin/claude", ["claude"], target="/Users/u/.local/share/claude/versions/2.1.340",
                       cwd="/Users/u/work", env=["HOME=%s" % self.home, "CLAUDE_CONFIG_DIR=%s" % self.claude_home],
                       **{"parent": SHELL, "tty": TTYS000 + 4, **options})

    def codex(self, rollout=None, **options):
        return Process("/opt/homebrew/bin/codex", ["codex"],
                       target="/opt/homebrew/Caskroom/codex/0.151.0/codex-aarch64-apple-darwin",
                       cwd="/Users/u/paper", env=["HOME=%s" % self.home, "PWD=/Users/u/paper"],
                       files=[(3, "/dev/null"), *([(21, str(rollout))] if rollout else [])],
                       **{"parent": SHELL, "tty": TTYS000 + 1, **options})

    def rollout(self, *, asks=False):
        path = self.rollouts / ("rollout-2026-12-09T17-51-41-%s.jsonl" % CODEX_SID)
        rows = [{"type": "session_meta", "payload": {"id": CODEX_SID, "cwd": "/Users/u/paper", "source": "cli"}}]
        if asks:
            rows.append({"timestamp": "2026-12-09T08:52:00Z", "type": "response_item", "payload": {
                "type": "function_call", "name": "request_user_input", "call_id": "c1"}})
        path.write_text("".join(json.dumps(row) + "\n" for row in rows))
        return path

    def machine(self, **processes):
        """A Mac with a login shell and three sessions, each in its own terminal and folder."""
        table = {SHELL: Process("/bin/zsh", ["-zsh"], cwd="/Users/u", tty=TTYS000 + 4),
                 CLAUDE: self.claude(), CODEX: self.codex(),
                 OPENCODE: Process("/opt/homebrew/bin/opencode", ["opencode", "--session", "ses_mac1"],
                                   cwd="/Users/u/site", parent=SHELL, tty=TTYS000 + 2),
                 92300: Process("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome Helper",
                                ["Google Chrome Helper", "--type=renderer"])}
        table.update({int(pid): process for pid, process in processes.items()})
        return Mac(table)


class SessionRowsTest(MacCase):
    """(1) A row, with its folder, for each session on the Mac."""

    def test_the_three_runtimes_are_rows_with_their_folders(self):
        with on(self.machine()):
            rows = procscan.scan()
        self.assertEqual({row.harness: (row.pid, row.cwd, row.proc_start, row._tty, row.detached) for row in rows},
                         {"claude": (CLAUDE, "/Users/u/work", str(CLAUDE_START), "ttys004", False),
                          "codex": (CODEX, "/Users/u/paper", str(CLAUDE_START), "ttys001", False),
                          "opencode": (OPENCODE, "/Users/u/site", str(CLAUDE_START), "ttys002", False)})
        self.assertEqual(len(rows), 3)
        self.assertTrue(rows.census_complete, rows.census_reasons)
        self.assertEqual({row._invocation_mode for row in rows if row.harness != "opencode"}, {"session"})

    def test_the_whole_collection_keeps_the_rows(self):
        """What `fleet --once` and `--json` draw from: every collector and the role judgment run."""
        self.record()
        mac = self.machine(**{str(CODEX): self.codex(self.rollout())})
        with on(mac), mock.patch.object(waits, "_ensure_producer", return_value=False):
            snapshot = collectors.collect_all(jobs_path=str(self.home / "jobs.log"))
        self.assertEqual({row.harness: (row.cwd, row.session_id, row.process_role) for row in snapshot.sessions},
                         {"claude": ("/Users/u/work", SID, "conversation"),
                          "codex": ("/Users/u/paper", CODEX_SID, "conversation"),
                          "opencode": ("/Users/u/site", None, "conversation")})  # its id needs OpenCode's database
        self.assertNotIn("dead", {row.liveness for row in snapshot.sessions})

    def test_a_row_carries_its_age_and_what_its_tool_call_runs(self):
        now = time.time()
        mac = self.machine()
        mac.processes[CLAUDE].start = int(now) - 90061       # 1 day, 1 hour, 1 minute, 1 second
        mac.processes[92400] = Process("/bin/zsh", ["/bin/zsh", "-c", "python3 train.py"], parent=CLAUDE,
                                       start=int(now) - 600)
        mac.processes[92401] = Process("/opt/homebrew/bin/python3", ["python3", "train.py"], parent=92400,
                                       start=int(now) - 599)
        with on(mac):
            row, = procscan.scan(["claude"])
            self.assertEqual(procscan.provenance(CLAUDE), "terminal")
        self.assertEqual(row.elapsed_min, 1501)
        self.assertEqual((row.exec_child["comm"], row.exec_child["child_pid"]), ("python3", 92400))
        self.assertTrue(row.exec_child["ownership_verified"])

    def test_a_codex_release_binary_started_without_its_link_is_codex(self):
        mac = Mac({CODEX: Process("/Users/u/bin/codex-aarch64-apple-darwin", ["codex"], cwd="/Users/u/paper",
                                  tty=TTYS000)})
        with on(mac):
            row, = procscan.scan()
            self.assertEqual((row.harness, row.cwd, procscan._comm_of(CODEX)), ("codex", "/Users/u/paper", "codex"))

    def test_each_runtimes_own_session_is_read(self):
        self.record()
        mac = self.machine(**{str(CODEX): self.codex(self.rollout())})
        with on(mac):
            self.assertEqual(identity._native_session_claim(self.claude_home, str(CLAUDE), str(CLAUDE_START)),
                             (SID, True))
            self.assertEqual(codex.session_id_of_process(CODEX), CODEX_SID)
            self.assertEqual(opencode.session_of_process(OPENCODE), ("ses_mac1", "opencode-argv"))

    def test_the_desktop_app_is_not_a_conversation(self):
        app = "/Applications/Claude.app/Contents/MacOS/Claude"
        self.record()
        mac = Mac({CLAUDE: self.claude(), 92500: Process(app, [app], env=["HOME=%s" % self.home])})
        with on(mac):
            self.assertEqual([row.pid for row in procscan.scan()], [CLAUDE])
            self.assertEqual(identity.observe_process(92500)["kind"], "helper")
            self.assertEqual(identity.claude_session_census()[0], True)

    def test_a_folder_on_a_mount_that_stopped_answering_does_not_hold_fleet(self):
        mac = self.machine()
        mac.stalled.add(CODEX)
        with on(mac), mock.patch.object(identity, "_PATH_READ_SECONDS", 0.2):
            began = time.monotonic()
            for _pass in range(2):      # the second pass does not wait for it again
                rows = {row.harness: row.cwd for row in procscan.scan()}
                self.assertEqual(rows, {"claude": "/Users/u/work", "codex": "", "opencode": "/Users/u/site"})
            self.assertLess(time.monotonic() - began, 3)
            self.assertEqual(list(process_row._unanswered), [("cwd", CODEX)])
            mac.answer.set()
            process_row._unanswered[("cwd", CODEX)].join(5)
            self.assertEqual(procscan._read_cwd(CODEX), ("/Users/u/paper", False))
            self.assertEqual(process_row._unanswered, {})


class QuestionBoardTest(MacCase):
    """(2) The question board's observation is complete on a Mac."""

    def board(self, mac):
        with on(mac):
            return observation.read_answer_waits(jobs_paths=(), now=CLAUDE_START + 600,
                                                 owner_liveness=lambda _harness, _sid: "unknown")

    def test_without_codex_it_is_complete(self):
        board = self.board(Mac({CLAUDE: self.claude()}))
        self.assertEqual((board["complete"], board["health"], board["items"]), (True, [], []))
        self.assertEqual(questions.render(dict(board, observed_at=time.time()), [], []).splitlines()[0],
                         "questions: 0 current · 0 older · observed now")

    def test_an_idle_codex_leaves_it_complete_and_its_question_is_listed(self):
        board = self.board(Mac({CODEX: self.codex(self.rollout())}))
        self.assertEqual((board["complete"], board["items"]), (True, []))
        codex._LIFECYCLE_CACHE.clear()
        board = self.board(Mac({CODEX: self.codex(self.rollout(asks=True))}))
        self.assertTrue(board["complete"], board["health"])
        self.assertEqual([(item["owner"], item["owner_state"]) for item in board["items"]],
                         [({"harness": "codex", "session_id": CODEX_SID}, "live")])

    def test_a_process_that_cannot_be_read_leaves_it_incomplete(self):
        for name, mac in (("a process", Mac({CODEX: self.codex(read="none")})),
                          ("the list", Mac(listed=False))):
            with self.subTest(name):
                board = self.board(mac)
                self.assertFalse(board["complete"])
                self.assertEqual([row["source"] for row in board["health"]], ["S1"])

    def test_the_codex_answer_path_finds_its_gateway(self):
        control_path = str(self.home / "control.sock")
        gateway = Process("/usr/bin/python3", ["python3", "/x/codex-managed-gateway.py", "--control", control_path])
        status = {"status": "ready", "binding_blocked": False, "thread_id": CODEX_SID, "upstream_clients": 1,
                  "epoch": 3}
        with on(Mac({92600: gateway})), \
                mock.patch.object(waits, "_codex_control_request", return_value=status) as asked:
            found = waits._codex_control(CODEX_SID)
        self.assertEqual((found["pid"], found["proc_start"], asked.call_args.args[0]),
                         (92600, str(CLAUDE_START), control_path))


class UnknownIsNotGoneTest(MacCase):
    """(3) A process that is there and gives nothing is unknown, never gone."""

    def census(self, mac):
        with on(mac):
            return identity.claude_session_census()

    def test_the_claude_census_finishes_and_names_the_holder(self):
        self.record()
        complete, holders, reasons = self.census(Mac({CLAUDE: self.claude()}))
        self.assertEqual((complete, set(holders), set(reasons)), (True, {SID}, set()))
        self.assertEqual(holders.process_claims, ((SID, frozenset({SID})),))

    def test_an_unread_process_keeps_every_reader_undecided(self):
        self.record()
        mac = Mac({CLAUDE: self.claude(read="none")})
        self.assertEqual(self.census(mac)[0::2], (False, {"process-identity-unreadable"}))
        with on(mac):
            rows = procscan.scan()
            self.assertEqual((list(rows), rows.census_complete, rows.census_reasons), ([], False, ("process-unread",)))
            self.assertIsNone(identity.observe_process(CLAUDE))
            self.assertFalse(procscan.is_terminal_state(CLAUDE))
            self.assertTrue(procscan.pid_visible(CLAUDE))
            self.assertFalse(codex.open_rollout_sessions()["complete"])
            self.assertEqual(steward._process_proof("codex", CODEX_SID, steward.end_observation()), "unknown")
            self.assertEqual(steward._process_proof("claude", SID, steward.end_observation()), "unknown")
            # A held session tag stays held, and a job row is not called dead.
            self.assertTrue(session_tags._keep({"pid": CLAUDE, "proc_start": str(CLAUDE_START)}, []))
            job = dispatch.DispatchJob(key="k", stage=None, mode=None, pid=CLAUDE, proc_start=str(CLAUDE_START))
            dispatch._dispatch_liveness(job, time.time(), track=False)
            self.assertIsNot(job.state_evidence.get("pid_alive"), False)

    def test_a_process_that_ended_or_is_a_zombie_is_gone(self):
        self.record()
        mac = Mac({CLAUDE: self.claude(), 92700: Process("/x/codex", ["codex"], read="zombie")})
        self.assertEqual(self.census(mac)[0], True)
        with on(mac):
            rows = procscan.scan()
            self.assertEqual(([row.pid for row in rows], rows.census_complete), ([CLAUDE], True))
            self.assertTrue(procscan.is_terminal_state(92700))
            self.assertIsNone(procscan.read_proc_start(92700))
            self.assertTrue(codex.open_rollout_sessions()["complete"])
            self.assertFalse(procscan.pid_visible(92701))
            self.assertFalse(session_tags._keep({"pid": 92701, "proc_start": "1"}, []))

    def test_an_ended_codex_thread_is_proven_only_by_a_complete_reading(self):
        self.rollout()
        with on(Mac()):
            self.assertEqual(steward._process_proof("codex", CODEX_SID, steward.end_observation()), "ended")

    def test_another_users_claude_keeps_the_census_open(self):
        self.record()
        mine = {CLAUDE: self.claude()}
        self.assertEqual(self.census(Mac(mine, foreign=("    0 claude --resume x",)))[0::2],
                         (False, {"foreign-claude-shaped-process"}))
        self.assertEqual(self.census(Mac(mine, ps_code=1))[0::2], (False, {"foreign-processes-unread"}))

    def test_a_home_on_a_network_mount_is_remote_and_is_not_touched(self):
        self.record()
        shares = (("/", "apfs", True), (str(self.home), "smbfs", False))
        touched = []
        real = identity._owner_directory
        with mock.patch.object(identity, "_owner_directory", lambda path: touched.append(path) or real(path)), \
                mock.patch.object(Path, "resolve", side_effect=AssertionError("followed")) as followed:
            self.assertEqual(self.census(Mac({CLAUDE: self.claude()}, mounted=shares))[0::2],
                             (False, {"remote-config-home"}))
            self.assertEqual((touched, followed.call_count), ([], 0))
        # An unreadable mount list decides nothing: remote, as an unreadable /proc/mounts is.
        self.assertEqual(self.census(Mac({CLAUDE: self.claude()}, mounted=()))[0::2],
                         (False, {"remote-config-home"}))

    def test_fleets_own_ancestors_are_still_refused_as_a_kill_target(self):
        with on(self.machine()):
            self.assertEqual(control._ancestors(CLAUDE), [SHELL])

    def test_a_session_below_a_panes_foreground_process_is_in_that_pane(self):
        with on(self.machine()):
            self.assertTrue(herdr.pid_in_panes(CLAUDE, set(), {SHELL}))
            self.assertFalse(herdr.pid_in_panes(CLAUDE, set(), {CODEX}))


class ReadingTest(unittest.TestCase):
    """The new `process_row` readings on their own."""

    def test_names_terminals_and_mounts(self):
        with on(Mac({CODEX: Process("/opt/homebrew/bin/codex", ["codex"], target="/x/codex-aarch64-apple-darwin")})):
            self.assertEqual(process_row.name(CODEX), "codex")
            self.assertIsNone(process_row.name(1))
            self.assertEqual(sorted(process_row.own_pids()), sorted([ME, CODEX]))
            self.assertEqual(process_row.mounts(), {"/": ("apfs", True), "/System/Volumes/Data": ("apfs", True)})
            self.assertEqual(process_row.foreign_commands(), [["/sbin/launchd"], ["/usr/sbin/coreaudiod"]])
        self.assertEqual([process_row.terminal_name(number) for number in (0, TTYS000, TTYS000 + 12, 5 << 24 | 3)],
                         ["?", "ttys000", "ttys012", "tty5/3"])
        self.assertIsNone(process_row.mount_entries(b"\0" * 2168))

    def test_a_list_without_this_process_is_not_this_users_list(self):
        mac = Mac({CODEX: Process("/x/codex", ["codex"])})
        del mac.processes[ME]
        with on(mac):
            self.assertIsNone(process_row.own_pids())
            self.assertIsNone(process_row.own_processes())
            self.assertIsNone(codex.open_rollout_questions())


if __name__ == "__main__":
    unittest.main()
