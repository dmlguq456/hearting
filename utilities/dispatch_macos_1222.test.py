#!/usr/bin/env python3
"""Dispatch on macOS: a worker starts, its cleanup watch ends, and nothing is left behind.

Real processes on this machine, seen as a Mac shows them (``fixtures/macos_host.py``): no
``/proc``, no Linux-only calls, libproc in the layouts measured on the person's Mac, and no
environment of Apple's own programs. The three things this has to show:

1. the launch identity is complete, so the worker is released (``UnitRouteTest``);
2. when the work ends, or is told to, the cleanup watch ends and nothing of it is left (``UnitRouteTest``,
   ``AdapterStartTest``, ``ReapWatchTest``, ``StopTest``, ``ForegroundParentTest``, ``VerificationLeaseTest``);
3. no live work is called dead only because there is no ``/proc`` (``LivenessTest``).
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import signal
import struct
import subprocess
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "utilities/fixtures"), str(ROOT / "tools")]
import macos_host  # noqa: E402
import process_row  # noqa: E402
from fixture_processes import unique_attempt_id  # noqa: E402
from route_identity import route_hash  # noqa: E402

TAG = "AGENT_DISPATCH_ATTEMPT_ID"
WATCH = ROOT / "utilities/dispatch-reap-watch.py"
SESSION = "00000000-0000-4000-8000-0000000000ff"
ROW = ("attempt_schema_version=2,dispatch_depth=2,transport=headless,execution_surface=registered-headless,"
       "registered_worker=1,fallback_hop=same-harness-headless,worker_type=stage")
CLI = '''#!/usr/bin/env python3
import json, os, sys
words = sys.argv[1:]
if words[:2] == ["auth", "status"]: print('{"loggedIn": true, "authMethod": "api_key"}'); sys.exit(0)
if "--version" in words or not os.environ.get("AGENT_DISPATCH_ATTEMPT_ID"): print("2.1.340 (Claude Code)"); sys.exit(0)
report = os.path.join(os.environ["AGENT_ARTIFACT_OUTPUT_DIR"], "units/unit/report.md")
os.makedirs(os.path.dirname(report), exist_ok=True)
open(report, "w").write("# report\\nfixture\\n")
open(os.environ["FAKE_RAN"], "a").write(os.environ["AGENT_DISPATCH_ATTEMPT_ID"] + "\\n")
print(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                  "result": "artifact: %s\\nverdict: PASS\\nblocker: none" % report}), flush=True)
'''


def setUpModule():
    if not Path("/proc/self/stat").exists():
        raise unittest.SkipTest("the fixture's Mac is drawn from a Linux process table")


def wait_for(ready, seconds, step=0.05):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        value = ready()
        if value:
            return value
        time.sleep(step)
    return ready()


class MacTest(unittest.TestCase):
    """A private directory and the environment of processes that run on the fixture's Mac."""

    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="dispatch-macos-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        clean = {key: value for key, value in os.environ.items()
                 if not key.startswith(("AGENT_", "CLAUDE", "CODEX", "OPENCODE")) and key != "DISPATCH_DEFAULTS_CONFIG"}
        clean["PYTHONPATH"] = os.pathsep.join((str(ROOT / "utilities"), str(ROOT)))
        self.env = macos_host.environment(self.root / "site", clean)
        self.addCleanup(self.end_all)

    def own(self):
        """``{pid: command}`` of every live process of this fixture, read from the real table."""
        mark = f"{macos_host.MARK}={self.root / 'site'}".encode()
        found = {}
        for name in filter(str.isdigit, os.listdir("/proc")):
            try:
                if mark in Path(f"/proc/{name}/environ").read_bytes().split(b"\0"):
                    found[int(name)] = Path(f"/proc/{name}/cmdline").read_bytes().replace(b"\0", b" ").decode()
            except OSError:
                continue
        return found

    def end_all(self):
        for pid in self.own():
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

    def start(self, *command, env=None, **options):
        child = subprocess.Popen(command, env={**self.env, **(env or {})}, **options)
        self.addCleanup(lambda: (child.poll() is None and child.kill(), child.wait(10),
                                 child.stdout and child.stdout.close()))
        return child

    def ask(self, code, *arguments, env=None):
        """What ``code`` prints (as JSON) when it runs on the Mac."""
        done = subprocess.run([sys.executable, "-c", code, *map(str, arguments)], env={**self.env, **(env or {})},
                              capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout.splitlines()[-1])

    def identity(self, pid):
        return self.ask("import json,sys,dispatch_contract as D\npid=int(sys.argv[1])\n"
                        "print(json.dumps({**D.process_launch_identity(pid), **D.process_launch_cgroup(pid)}))", pid)


class HostTest(MacTest):
    """The fixture is the Mac the facts describe, so what the other tests show means something."""

    def test_there_is_no_proc_and_apple_programs_show_no_environment(self):
        apple = self.start("/bin/sleep", "60", env={TAG: "att-x"})
        ours = self.start(sys.executable, "-c", "import time; time.sleep(60)", env={TAG: "att-x"})
        time.sleep(0.3)
        answer = self.ask(
            "import json,os,sys,process_row as R\n"
            "a,o,foreign=map(int,sys.argv[1:])\n"
            "print(json.dumps([sys.platform, os.path.exists('/proc/self'), hasattr(os,'pidfd_open'), hasattr(os,'waitid'),"
            " R.environ(a), b'AGENT_DISPATCH_ATTEMPT_ID=att-x' in R.environ(o), R.row(foreign), R.observed(foreign)[0]]))",
            apple.pid, ours.pid, os.getpid())
        self.assertEqual(answer, ["darwin", False, False, False, [], True, None, "inaccessible"])


class ProcessRowTest(unittest.TestCase):
    """The readings added for dispatch, from the kernel's own layouts."""

    def reads(self, **answers):
        library = mock.Mock(spec=[])
        library.proc_pidinfo = lambda pid, flavor, arg, buffer, size: macos_host._fill(
            buffer, answers.get(f"f{flavor}", {}).get((pid, arg) if flavor == 3 else pid, b""))
        return mock.patch.object(process_row, "_library", return_value=library)

    def test_the_coalition_and_the_memory_are_read_at_their_offsets(self):
        task = struct.pack("=QQ", 1 << 40, 4096) + bytes(80)
        with self.reads(f20={10: struct.pack("=5Q", 77, 78, 0, 0, 0)}, f4={10: task}):
            self.assertEqual((process_row.resident_bytes(10), process_row.resident_bytes(11)), (4096, None))
            self.assertEqual((process_row.coalition(10), process_row.coalition(11)), (77, None))

    def test_a_zombie_is_present_a_missing_process_is_missing_and_an_unread_one_is_neither(self):
        zombie = bytearray(136)
        struct.pack_into("=I", zombie, 4, 5)
        struct.pack_into("=III", zombie, 12, 10, 1, 501)
        struct.pack_into("=Q", zombie, 120, 1796801414)
        with self.reads(f3={(10, 1): bytes(zombie)}), mock.patch.object(process_row.os, "kill") as kill:
            visibility, row = process_row.observed(10)
            self.assertEqual((visibility, row["state"], row["start"]), ("present", "Z", "1796801414"))
            for refusal, expected in ((ProcessLookupError(), "missing"), (PermissionError(), "inaccessible"),
                                      (None, "inaccessible")):
                kill.side_effect = refusal
                self.assertEqual(process_row.observed(11), (expected, None))


class LivenessTest(MacTest):
    """(3) Without /proc a live process is live, an ended one is dead, and an unread one is neither."""

    PLACES = '''
import importlib.util, json, os, sys
from pathlib import Path
from types import SimpleNamespace
pid, start, root = int(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
def load(name, path):
    spec = importlib.util.spec_from_file_location(name, root / path)
    module = importlib.util.module_from_spec(spec); sys.modules[name] = module
    spec.loader.exec_module(module); return module
import process_row, dispatch_contract as D, dispatch_batch_obligations as B, worker_home_retention as H
if len(sys.argv) > 4:  # a process that is there and shows nothing
    process_row.observed = lambda pid: ("inaccessible", None)
rewake = load("rewake", "hooks/dispatch-owner-rewake.py")
cleanup = load("cleanup", "utilities/worktree-cleanup.py")
governor = load("governor", "utilities/model-worker-governor.py")
opencode = load("opencode_liveness", "adapters/opencode/bin/dispatch-liveness.py")
ns = D.process_namespace_identity()
main = SimpleNamespace(meta={"main_runtime_harness": "claude", "main_runtime_pid": str(pid),
                             "main_runtime_pid_start": start, "main_runtime_ns": ns})
evidence = {}
opencode.classify_attempt_evidence = lambda values, now: values
state = opencode.exact_attempt_state(f"pid={pid},pid_start={start},attempt_id=att", 0.0, root)
print(json.dumps({
    "disposition": D.process_identity_disposition(pid, start),
    "governed": D.attempt_governed_process_quiescence({"pid": str(pid), "pid_start": start, "pgid": str(pid),
        "pid_ns": ns, "pid_observer_ns": ns}).state,
    "waiter": rewake._holder_alive([str(pid), start, ns]),
    "worktree": cleanup.pid_is_live(pid, start),
    "lease": governor.lease_is_active({"pid": pid, "starttime": start}),
    "observer": B._proc_lifetime(pid)[0],
    "main session": H._main_runtime_state(main),
    "opencode": None if state is None else state["proc_start_match"],
}))
'''

    def judge(self, pid, start, *unread):
        return self.ask(self.PLACES, pid, start, ROOT, *unread)

    def test_every_place_that_ends_or_removes_work_tells_the_three_apart(self):
        worker = self.start(sys.executable, "-c", "import time; time.sleep(120)", start_new_session=True)
        start = self.identity(worker.pid)["pid_start"]
        self.assertEqual(self.judge(worker.pid, start), {
            "disposition": "live", "governed": "live", "waiter": True, "worktree": True, "lease": True,
            "observer": "live", "main session": "live", "opencode": True})
        self.assertEqual(self.judge(worker.pid, start, "unread"), {
            "disposition": "unresolved", "governed": "unverifiable", "waiter": True, "worktree": True, "lease": True,
            "observer": "unknown", "main session": "unknown", "opencode": None})
        worker.kill()
        worker.wait(10)
        self.assertEqual(self.judge(worker.pid, start), {
            "disposition": "dead", "governed": "quiescent", "waiter": False, "worktree": False, "lease": False,
            "observer": "gone", "main session": "dead", "opencode": False})

    def test_a_batch_issuer_and_a_parent_close_find_their_exact_processes(self):
        script = self.root / "issuer.py"
        script.write_text("import subprocess\nsubprocess.run(['/bin/sleep', '300'])\n")
        issuer = self.start(sys.executable, "issuer.py", cwd=self.root)
        self.assertTrue(wait_for(lambda: len(self.own()) == 2, 20))
        (child,) = set(self.own()) - {issuer.pid}
        self.assertEqual(self.ask('''
import importlib.util, json, sys
import process_row, route_parent_close as C
from pathlib import Path
spec = importlib.util.spec_from_file_location("governor", sys.argv[1])
governor = importlib.util.module_from_spec(spec); spec.loader.exec_module(governor)
pid, script = int(sys.argv[2]), Path(sys.argv[3])
branch, whole = C._branch({"pid": pid, "starttime": process_row.row(pid)["start"]})
print(json.dumps([governor._process_invokes_exact_python_script(pid, script),
                  governor._process_invokes_exact_python_script(pid, script.with_name("other.py")),
                  sorted(member for member, _start in branch), whole]))
''', ROOT / "utilities/model-worker-governor.py", issuer.pid, script),
                         [True, False, sorted((issuer.pid, child)), True])

    def test_fleet_takes_the_recorded_process_as_its_own_host_s(self):
        worker = self.start(sys.executable, "-c", "import time; time.sleep(120)", start_new_session=True)
        meta = self.identity(worker.pid)
        self.assertEqual(self.ask('''
import json, sys
sys.path.insert(0, sys.argv[1])
from tools.fleet.collectors import dispatch
meta = json.loads(sys.argv[2])
print(json.dumps([dispatch._authoritative_registry_pid(meta),
                  dispatch._authoritative_registry_pid({**meta, "pid_observer_ns": "pid:[4026531836]"})]))
''', ROOT, json.dumps(meta)), [[worker.pid, meta["pid_start"], "local"], [None, None, None]])

    def test_the_three_adapters_read_the_same_start_and_choose_a_detached_worker(self):
        for adapter in ("claude", "codex", "opencode"):
            with self.subTest(adapter=adapter):
                self.assertEqual(self.ask(
                    "import importlib.util,json,os,sys,process_row,dispatch_lifecycle as L\n"
                    "spec=importlib.util.spec_from_file_location('wrapper',sys.argv[1])\n"
                    "w=importlib.util.module_from_spec(spec); spec.loader.exec_module(w)\n"
                    "own=process_row.row(os.getpid())['start']\n"
                    "print(json.dumps([w.process_start_ticks(os.getpid())==own, w.process_start_ticks(99999999),"
                    " L.reconcile_launch_lifecycle('detached', {}).effective]))",
                    ROOT / "adapters" / adapter / "bin/dispatch-headless.py"), [True, "", "detached"])


class LockTest(MacTest):
    """The registry lock and the governor's witness are proven held without fdinfo."""

    def test_only_the_descriptor_that_holds_the_lock_owns_it(self):
        jobs = self.root / "jobs.log"
        jobs.touch()
        self.assertEqual(self.ask('''
import fcntl, json, os, subprocess, sys
import dispatch_contract as D, governor_identity as G
jobs = sys.argv[1]
lock = open(jobs + ".lock", "a"); other = open(jobs + ".lock", "a"); wrong = open(jobs, "a")
owned = lambda handle: D._terminal_claim_lock_owned(handle.fileno(), jobs)
seen = [owned(lock)]
fcntl.flock(lock, fcntl.LOCK_EX); seen += [owned(lock), owned(other), owned(wrong)]
fcntl.flock(lock, fcntl.LOCK_UN); seen += [owned(lock)]
fcntl.flock(lock, fcntl.LOCK_SH); seen += [owned(lock)]
witness = G.create_witness(os.path.dirname(jobs), "lease")
held = G.retained_witness_is_held(witness)
fcntl.flock(witness.fd, fcntl.LOCK_UN)
print(json.dumps([seen, held, G.retained_witness_is_held(witness), witness.identity["pid_namespace"],
                  sorted(witness.identity)]))
''', jobs), [[False, True, False, False, False, False], True, False, 0,
             ["NSpgid", "NSpid", "boot_host", "boot_id", "pid", "pid1_name", "pid_namespace", "starttime"]])


class ReapWatchTest(MacTest):
    """(2) The real watcher on a worker that ended and left something behind."""

    def leave(self, code, *, finished=True):
        """A worker that runs ``code`` and ends: ``(row metadata, watcher)``."""
        attempt = unique_attempt_id("att-mac")
        worker = self.start(sys.executable, "-c", "import subprocess, sys\nsys.stdin.readline()\n" + code,
                            env={TAG: attempt}, start_new_session=True, stdin=subprocess.PIPE, text=True)
        meta = {**self.identity(worker.pid), "attempt_id": attempt, "launch_lifecycle": "detached",
                "log_file": str(self.root / "worker.jsonl")}
        self.assertEqual((meta["pid_ns"], meta["pid_observer_ns"], meta["pgid"]), ("pid:[0]", "pid:[0]", str(worker.pid)))
        if finished:
            Path(meta["log_file"]).write_text(json.dumps({"type": "result", "result": "fixture"}) + "\n")
        self.jobs = self.root / "jobs.log"
        self.jobs.write_text(f"2026-12-22T00:00:00Z\t{'done' if finished else 'open'}\t/repo\t/wt\tworker\t{ROW},"
                             + ",".join(f"{key}={value}" for key, value in meta.items()) + "\n")
        worker.communicate("go\n", timeout=30)
        watcher = self.start(sys.executable, str(WATCH), "--jobs", str(self.jobs), "--attempt-id", attempt,
                             "--pid", meta["pid"], "--pid-start", meta["pid_start"], "--pgid", meta["pgid"],
                             "--interval", "0.05", "--residue-grace", "0.5",
                             env={"HARNESS_STATE_ROOT": str(self.root / "state")})
        return meta, watcher

    def row(self):
        return dict(part.split("=", 1) for part in self.jobs.read_text().split("\t")[-1].strip().split(",") if "=" in part)

    def test_nothing_left_seals_the_drain_and_the_watch_ends(self):
        _meta, watcher = self.leave("")
        self.assertEqual(watcher.wait(60), 0)
        self.assertEqual(self.row()["launch_outcome"], "governed-process-group-drained")
        self.assertNotIn("attempt_descendant_residue", self.row())
        self.assertEqual(self.own(), {})

    def test_leftovers_in_sessions_of_their_own_are_ended_an_apple_program_under_one_too(self):
        meta, watcher = self.leave(
            "subprocess.Popen([sys.executable, '-c', \"import subprocess; subprocess.run(['/bin/sleep', '300'])\"],"
            " start_new_session=True)")
        self.assertTrue(wait_for(lambda: any("sleep 300 " in line and "import" not in line for line in self.own().values()), 20))
        self.assertEqual(watcher.wait(60), 0)
        self.assertEqual(self.row()["attempt_descendant_proof"], "attempt-tagged-empty-v1")
        self.assertEqual(self.own(), {})

    ORPHAN = "subprocess.run(['/bin/sh', '-c', '/bin/sleep 300 & exit 0'], start_new_session=True)"
    LATE_EXEC = "subprocess.run(['/bin/sh', '-c', '(/bin/sleep 1; exec /bin/sleep 300) & exit 0'], start_new_session=True)"

    def test_an_apple_orphan_is_unknown_whether_its_parent_ended_before_or_after_its_exec(self):
        for left in (self.ORPHAN, self.LATE_EXEC):
            with self.subTest(left=left):
                self.start(sys.executable, "-c", "import subprocess\n" + left, env={TAG: "att-x"}).wait(30)
                (orphan,) = wait_for(lambda: [pid for pid, line in self.own().items() if line.startswith("/bin/sleep 300")], 20)
                self.assertEqual(self.ask('''
import json, sys, process_row as R
pid = int(sys.argv[1])
try: told = [word.decode() for word in R.lineage_environ(pid)]
except PermissionError: told = "unknown"
print(json.dumps([R.row(pid)["parent"], told, R.coalition(pid) == 7000]))
''', orphan), [1, "unknown", True])
                self.end_all()

    def test_an_apple_orphan_nobody_can_attribute_is_named_and_left_alone_once_the_work_finished(self):
        meta, watcher = self.leave(self.ORPHAN)
        self.assertEqual(watcher.wait(60), 0)
        (orphan, command), = self.own().items()
        self.assertIn("sleep 300", command)
        row = self.row()
        self.assertEqual((row["attempt_descendant_residue"], row["attempt_descendant_residue_basis"]),
                         (f"unattributed:{orphan}", "registry-terminal"))
        self.assertEqual(self.ask("import json,sys,dispatch_contract as D\n"
                                  "print(json.dumps(D.attempt_process_quiescence(json.loads(sys.argv[1])).state))",
                                  json.dumps(row)), "quiescent")

    def test_the_same_orphan_holds_work_that_never_said_it_finished(self):
        meta, watcher = self.leave(self.ORPHAN, finished=False)
        with self.assertRaises(subprocess.TimeoutExpired):
            watcher.wait(4)
        self.assertNotIn("launch_outcome", self.row())
        self.assertEqual(self.ask("import json,sys,dispatch_contract as D\n"
                                  "q=D.attempt_process_quiescence(json.loads(sys.argv[1]))\n"
                                  "print(json.dumps([q.state, q.blocker.split('=')[0]]))", json.dumps(meta)),
                         ["unverifiable", "blocker_pid"])

    def test_what_launchd_started_for_another_application_never_holds_the_work(self):
        _meta, watcher = self.leave(
            f"import os; os.environ[{macos_host.ORIGIN!r}] = 'application'; " + self.ORPHAN, finished=False)
        self.assertEqual(watcher.wait(30), 0)
        self.assertEqual(self.row()["launch_outcome"], "governed-process-group-drained")
        self.assertNotIn("attempt_descendant_residue", self.row())

    def test_an_apple_program_older_than_the_work_never_holds_it_though_they_share_an_application(self):
        # The terminal application itself: launchd's child, and every session in it has its coalition.
        self.start("/bin/sh", "-c", "/bin/sleep 300 & exit 0", start_new_session=True).wait(30)
        time.sleep(1.1)  # a start is told in whole seconds
        _meta, watcher = self.leave("", finished=False)
        self.assertEqual(watcher.wait(30), 0)
        self.assertEqual(self.row()["launch_outcome"], "governed-process-group-drained")


class StopTest(MacTest):
    """(2) A worker told to stop stops, whatever Apple program its own process group holds."""

    LEAVE = "import subprocess, sys, time\nsubprocess.run(['/bin/sh', '-c', '/bin/sleep %d & exit 0'])\n"
    ASK = '''
import json, sys
import route_parent_close as P
jobs, attempt, resources = sys.argv[1], sys.argv[2], json.loads(sys.argv[3])
P._known_resources = lambda *_: resources
agents, observed, _kept = P._classify_agent_processes(P._rows(P.jobs_path(jobs))[attempt][1], resources)
answer = P.stop_attempt(attempt, jobs=jobs)
print(json.dumps([sorted(pid for pid, _start in agents), observed,
                  [answer[key] for key in ("state", "status", "stopped_attempts", "pending_attempts")]]))
'''

    def left(self, seconds):
        """The one ``/bin/sleep <seconds>`` its parent left behind."""
        (pid,) = wait_for(lambda: [pid for pid, line in self.own().items() if line.startswith(f"/bin/sleep {seconds} ")], 20)
        return pid

    def worker(self, code):
        """An open worker that runs ``code`` in a session of its own, in a private registry."""
        self.attempt, self.jobs = unique_attempt_id("att-stop"), self.root / "jobs.log"
        worker = self.start(sys.executable, "-c", code, env={TAG: self.attempt}, start_new_session=True,
                            stdin=subprocess.PIPE, text=True)
        self.addCleanup(worker.stdin.close)
        rows = (("owner", ROW.replace("depth=2", "depth=1").replace("type=stage", "type=owner") + ",attempt_id=att-owner"),
                ("worker", ",".join((ROW, f"attempt_id={self.attempt},parent_attempt_id=att-owner,launch_lifecycle=detached",
                                     *(f"{key}={value}" for key, value in self.identity(worker.pid).items())))))
        self.jobs.write_text("".join(f"2026-12-23T00:00:00Z\topen\t/repo\t/wt\t{slug}\t{words}\n" for slug, words in rows))
        return worker

    def stop(self, resources=()):
        return self.ask(self.ASK, self.jobs, self.attempt, json.dumps(resources),
                        env={"HARNESS_STATE_ROOT": str(self.root / "state"), TAG: "att-owner"})

    STOPPED = property(lambda self: ["cancelled", "done", [self.attempt], []])

    def test_a_stop_ends_the_worker_and_the_apple_orphan_in_its_group(self):
        worker = self.worker(self.LEAVE % 300 + "time.sleep(300)\n")
        orphan = self.left(300)
        self.assertEqual(os.getpgid(orphan), worker.pid)
        self.assertEqual(self.stop(), [sorted((worker.pid, orphan)), True, self.STOPPED])
        worker.wait(10)
        self.assertEqual(self.own(), {})

    def test_an_orphan_that_outlived_its_worker_is_ended_too(self):
        worker = self.worker(self.LEAVE % 300 + "sys.stdin.readline()\n")
        orphan = self.left(300)
        worker.communicate("go\n", timeout=30)
        self.assertEqual(self.stop(), [[orphan], True, self.STOPPED])
        self.assertEqual(self.own(), {})

    def test_a_compute_run_and_the_orphan_it_left_keep_running(self):
        # A registered run starts in a session of its own, so nothing of it is ever in the worker's group.
        payload = ("import os; os.environ['HEARTING_COMPUTE_RUN_ID'] = 'run-1'; subprocess.Popen([sys.executable, '-c', "
                   + repr(self.LEAVE % 301 + "time.sleep(300)\n") + "], start_new_session=True)\n")
        worker = self.worker(self.LEAVE % 300 + payload + "time.sleep(300)\n")
        orphan, kept = self.left(300), self.left(301)
        run = os.getpgid(kept)
        self.assertNotEqual(run, worker.pid)
        agents, observed, _answer = self.stop([{"kind": "compute", "run_id": "run-1", "state": "running", "record": "-"}])
        self.assertEqual((agents, observed), (sorted((worker.pid, orphan)), True))
        worker.wait(10)
        self.assertEqual(set(self.own()), {run, kept})

    def test_another_users_process_in_the_group_still_leaves_the_stop_unknown(self):
        # Without the fixture's mark it reads as a `sudo` child does: its group, and nothing else.
        worker = self.worker("import subprocess, time\nsubprocess.run(['/bin/sleep', '302'], env={})\n")

        def foreign():
            return [int(name) for name in filter(str.isdigit, os.listdir("/proc")) if int(name) != worker.pid
                    and process_row.row(int(name)) and process_row.row(int(name))["pgid"] == worker.pid]

        (other,) = wait_for(foreign, 20)
        self.addCleanup(lambda: other in foreign() and os.kill(other, signal.SIGKILL))
        self.assertEqual(self.stop()[1:], [False, ["termination-pending", "open", [], [self.attempt]]])
        self.assertIsNone(worker.poll())


class OrphanWatchTest(MacTest):
    """(2) An owner that dies takes its running child and its own watch with it."""

    def test_the_owners_end_ends_its_child_and_closes_both_rows(self):
        sleeper = (sys.executable, "-c", "import time; time.sleep(300)")
        owner, child = (self.start(*sleeper, start_new_session=True) for _ in range(2))
        route = {"route_id": "rt-mac", "nodes": [{"id": "execute", "depends_on": []}]}
        route["route_hash"] = route_hash(route)
        (self.root / "route.json").write_text(json.dumps(route))
        base = ROW.replace("dispatch_depth=2,", "").replace(",worker_type=stage", "")
        rows = ((owner, "owner", "dispatch_depth=1,worker_type=owner,attempt_id=att-owner,parent_sid=parent,"
                                 "parent_completion_delivery=claude-parent-runtime"),
                (child, "child", "dispatch_depth=2,attempt_id=att-child,parent=owner,parent_attempt_id=att-owner,"
                                 f"route_id=rt-mac,route_file={self.root}/route.json,route_hash={route['route_hash']},"
                                 "route_node=execute"))
        jobs, starts = self.root / "jobs.log", {}
        with jobs.open("w") as registry:
            for process, slug, words in rows:
                identity = starts[slug] = self.identity(process.pid)
                registry.write(f"2026-12-22T00:00:00Z\topen\t/r\t/w\t{slug}\t{base},{words},"
                               + ",".join(f"{key}={value}" for key, value in identity.items()) + "\n")
        watcher = self.start(sys.executable, str(ROOT / "utilities/dispatch-orphan-watch.py"), "--jobs", str(jobs),
                             "--agent-home", str(self.root), "--attempt-id", "att-owner", "--pid", str(owner.pid),
                             "--pid-start", starts["owner"]["pid_start"], "--interval", "0.05")
        with self.assertRaises(subprocess.TimeoutExpired):
            watcher.wait(2)
        self.assertIsNone(child.poll())
        owner.kill()
        owner.wait(10)
        self.assertEqual(watcher.wait(60), 0)
        self.assertIsNotNone(child.wait(10))
        self.assertEqual([line.split("\t")[1] for line in jobs.read_text().splitlines()], ["done", "done"])


class ForegroundParentTest(MacTest):
    """(2) macOS keeps no parent-death signal; a foreground worker still ends with its launcher."""

    def test_a_worker_that_ends_before_anyone_looks_is_still_read_as_finished(self):
        self.assertEqual(self.ask('''
import json, subprocess, sys, time
import dispatch_contract as D, dispatch_contract_governor as G, dispatch_lifecycle as L
worker = subprocess.Popen([sys.executable, "-c", "pass"], start_new_session=True)
while D.process_state(worker.pid) != "Z":
    time.sleep(0.02)
code = G._unreaped_exit_code(worker)
result = L.wait_foreground(worker, 20)
print(json.dumps([code, result.exit_code, result.failure, result.group_empty]))
'''), [-1, 0, "", True])

    def test_the_governor_ends_its_group_when_the_launching_parent_dies(self):
        fence = [sys.executable, str(ROOT / "utilities/launch-fence.py")]
        governor = [sys.executable, str(ROOT / "utilities/model-worker-governor.py"), "--root",
                    str(self.root / "governor"), "run", "--class", "dispatch", "--", "sh", "-c",
                    f"echo up > {self.root}/up; /bin/sleep 300"]
        launcher = ("import os,subprocess,sys,json,time\n"
                    "r,w=os.pipe()\n"
                    "argv=json.loads(sys.argv[1]); argv=argv[:2]+['--parent-pid',str(os.getpid()),'--gate-fd',str(r),"
                    "'--post-release-parent-death-signal','kill','--']+argv[2:]\n"
                    "subprocess.Popen(argv,pass_fds=(r,),start_new_session=True); os.close(r); os.write(w,b'1')\n"
                    "time.sleep(300)\n")
        parent = self.start(sys.executable, "-c", launcher, json.dumps(fence + governor))
        self.assertTrue(wait_for((self.root / "up").exists, 60), self.own())
        self.assertGreaterEqual(len(self.own()), 3)
        parent.kill()
        parent.wait(10)
        self.assertEqual(wait_for(lambda: not self.own(), 20) and self.own(), {}, self.own())


class AdapterStartTest(MacTest):
    """(1) and (2) for each harness: its own wrapper starts a worker, which runs, ends and leaves nothing."""

    WRAPPER = '''
import importlib.util, json, sys
from unittest import mock
root, adapter, argv = sys.argv[1], sys.argv[2], json.loads(sys.argv[3])
sys.path[:0] = [root + "/utilities"]
spec = importlib.util.spec_from_file_location("wrapper", f"{root}/adapters/{adapter}/bin/dispatch-headless.py")
wrapper = importlib.util.module_from_spec(spec); spec.loader.exec_module(wrapper)
for name, value in (("check_runtime_projection", 0), ("ensure_runtime_home_projection", None)):
    if hasattr(wrapper, name): mock.patch.object(wrapper, name, return_value=value).start()
if adapter == "opencode":
    import opencode_context_window
    from fixtures.opencode_native_context import launch_context
    mock.patch.object(opencode_context_window, "prepare_launch_context", side_effect=launch_context).start()
raise SystemExit(wrapper.main(argv))
'''
    FAKE = '''#!/usr/bin/env python3
import json, os, subprocess, sys
if "--version" in sys.argv: print("1.19.0"); sys.exit(0)
if "app-server" in sys.argv: sys.exit(69)
if os.environ.get("AGENT_DISPATCH_ATTEMPT_ID", "att-parent") == "att-parent": sys.exit(0)  # asked for a title, not work
subprocess.Popen([sys.executable, "-c", "import subprocess; subprocess.run(['/bin/sleep', '300'])"], start_new_session=True,
                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
open(os.environ["FAKE_RAN"], "a").write(os.environ["AGENT_DISPATCH_ATTEMPT_ID"] + "\\n")
text = "artifact: -\\nverdict: PASS\\nblocker: none"
for event in ({"type": "item.completed", "item": {"type": "agent_message", "text": text}}, {"type": "turn.completed"},
              {"type": "text", "part": {"type": "text", "text": text}},
              {"type": "result", "subtype": "success", "is_error": False, "result": text}): print(json.dumps(event), flush=True)
'''

    @classmethod
    def command(cls, root, adapter, parent, parent_start):
        """``(command, options, registry, attempt)`` of one wrapper start in the empty folder ``root``."""
        repo, binaries, jobs, attempt = root / "repo", root / "bin", root / "jobs.log", unique_attempt_id(f"att-{adapter}")
        for folder in (repo, binaries, root / ".agent_reports"):
            folder.mkdir(parents=True)
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (binaries / adapter).write_text(cls.FAKE)
        (binaries / adapter).chmod(0o755)
        jobs.write_text(f"2026-12-22T00:00:00Z\topen\t{repo}\t{repo}\towner\t"
                        + ROW.replace("depth=2", "depth=1").replace("type=stage", "type=owner")
                        + f",harness={adapter},runtime_sandbox=fixture,attempt_id=att-parent,pid={parent},pid_start={parent_start}\n")
        argv = ["dispatch-headless.py", "--start", "--worktree", str(repo), "--slug", "mac", "--capability", "autopilot-code",
                "--capability-mode", "dev", "--worker-mode", "dev/backend", "--intensity", "standard",
                "--dispatch-depth", "2", "--parent", "owner", "--worker-role", "code-plan", "--owner", "autopilot-code",
                "--jobs", str(jobs), "--log-dir", str(root / "logs"), "--attempt-id", attempt, "--parent-harness", adapter,
                "--parent-transport", "headless", "--parent-sandbox", "fixture", "--launch-authority", "conductor",
                "--nested-eligibility", "supported", "--eligibility-source", "fixture", "--fallback-ordinal", "1",
                "--model", "fixture-model", {"claude": "--effort", "codex": "--reasoning", "opencode": "--variant"}[adapter], "low",
                "--prompt-text", "fixture"]
        env = {"PATH": f"{binaries}{os.pathsep}{os.environ['PATH']}", "HOME": str(root), "AGENT_HOME": str(ROOT),
               "AGENT_ARTIFACT_ROOT": str(root / ".agent_reports"), "AGENT_DISPATCH_JOBS": str(jobs), "FAKE_RAN": str(root / "ran"),
               "AGENT_DISPATCH_ATTEMPT_ID": "att-parent", "XDG_STATE_HOME": str(root / "state"),
               "FLEET_TITLE_DISABLE": "1",  # a title is asked of a real CLI on PATH, with its model
               "XDG_CONFIG_HOME": str(root / "config")}
        return ([sys.executable, "-c", cls.WRAPPER, str(ROOT), adapter, json.dumps(argv)],
                {"cwd": repo, "env": env, "capture_output": True, "text": True, "timeout": 120}, jobs, attempt)

    @staticmethod
    def row(jobs, attempt):
        line = next((line for line in jobs.read_text().splitlines() if f"attempt_id={attempt}," in line + ","), "")
        return dict(part.split("=", 1) for part in line.split("\t")[-1].split(",") if "=" in part)

    def test_each_harness_starts_a_worker_that_ends_and_leaves_nothing(self):
        parent = self.start(sys.executable, "-c", "import time; time.sleep(300)")
        parent_start = self.identity(parent.pid)["pid_start"]

        def run(adapter):
            command, options, jobs, attempt = self.command(self.root / adapter, adapter, parent.pid, parent_start)
            options["env"] = {**self.env, **options["env"]}
            done = subprocess.run(command, **options)
            wait_for(lambda: done.returncode or "launch_outcome" in self.row(jobs, attempt), 90, 0.2)
            return done, self.row(jobs, attempt), attempt

        with ThreadPoolExecutor(3) as pool:  # each waits the watch's 30 seconds for what the worker left
            results = dict(zip(("claude", "codex", "opencode"), pool.map(run, ("claude", "codex", "opencode"))))
        for adapter, (done, meta, attempt) in results.items():
            with self.subTest(adapter=adapter):
                self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
                self.assertEqual((self.root / adapter / "ran").read_text().split(), [attempt], done.stdout)
                self.assertEqual((meta["harness"], meta["launch_lifecycle"], meta["pid_ns"], meta["pid_start"].isdigit(),
                                  meta.get("launch_outcome")),
                                 (adapter, "detached", "pid:[0]", True, "governed-process-group-drained"))
        parent.kill()
        parent.wait(10)

        def others():
            return {pid: line for pid, line in self.own().items() if "dispatch_summary.py supervise" not in line}

        wait_for(lambda: not others(), 30, 0.2)
        self.assertEqual(others(), {})


class VerificationLeaseTest(MacTest):
    """(2) A check a worker runs under the lease keeps its own result, and what it detached ends with it."""

    LEASE = (sys.executable, str(ROOT / "utilities/verification-background-lease.py"), "--timeout", "60")

    def test_the_command_keeps_its_result_and_a_detached_process_ends_with_it(self):
        # The command ends only once the Apple program is up: one that starts while its parent is being
        # ended is an orphan nobody saw, which the lease cannot tell (process_row.lineage_environ).
        left = ("import subprocess, sys; up = subprocess.Popen([sys.executable, '-c', \"import subprocess; "
                "sleep = subprocess.Popen(['/bin/sleep', '300'], stdout=-3, stderr=-3); print(sleep.pid, flush=True); sleep.wait()\"],"
                " start_new_session=True, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True);"
                " print(up.pid, up.stdout.readline().strip()); sys.exit(3)")
        for option in ((), ("--require-subreaper",)):
            with self.subTest(option=option):
                done = subprocess.run([*self.LEASE, *option, "--", sys.executable, "-c", left], env=self.env,
                                      capture_output=True, text=True, timeout=60)
                self.assertEqual(done.returncode, 3, done.stderr)
                ended = done.stderr.partition("verification-scope-ended pids=")[2].split("\n")[0].split(",")
                self.assertEqual(sorted(ended), sorted(done.stdout.split()), done.stderr)
                self.assertEqual(self.own(), {})

    def test_an_opencode_start_reads_its_version_and_a_stalled_inspection_is_ended(self):
        binary = self.root / "opencode"
        binary.write_text("#!/usr/bin/env python3\nprint('1.19.0')\n")
        binary.chmod(0o755)
        self.start(sys.executable, "-c", "import subprocess; subprocess.run(['/bin/sleep', '300'])",
                   env={"HEARTING_INSPECTION_MARKER": "fixture-marker"}, start_new_session=True)
        self.assertTrue(wait_for(lambda: len(self.own()) == 2, 20))
        self.assertEqual(self.ask(
            "import json, signal, sys, time, opencode_runtime as R, opencode_context_window as W\n"
            "version = R.probe_launch_version(binary=sys.argv[1], cwd=sys.argv[2], state_root=sys.argv[2], timeout=20)\n"
            "found = len(W._marker_processes('fixture-marker')), len(W._marker_processes('another'))\n"
            "W._signal_marker_processes('fixture-marker', signal.SIGKILL)\n"
            "print(json.dumps([version, found]))", binary, self.root), [[1, 19, 0], [2, 0]])
        self.assertEqual(wait_for(lambda: not self.own(), 10) and self.own(), {})


class UnitRouteTest(MacTest):
    """(1) and (2) A read unit from ``compose --start`` to its result, as the person starts it."""

    def test_a_read_unit_starts_finishes_and_leaves_nothing(self):
        project, binaries, ran = self.root / "project", self.root / "bin", self.root / "ran"
        project.mkdir()
        binaries.mkdir()
        (binaries / "claude").write_text(CLI)
        (binaries / "claude").chmod(0o755)
        (project / "brief.txt").write_text("Read this folder and say what it holds.\n")
        for words in (["init", "-q"], ["config", "user.email", "fixture@example.invalid"],
                      ["config", "user.name", "Fixture"], ["add", "."], ["commit", "-qm", "fixture"]):
            subprocess.run(["git", "-C", str(project), *words], check=True, capture_output=True)
        env = {"PATH": f"{binaries}{os.pathsep}{os.environ['PATH']}", "AGENT_HOME": str(ROOT), "HOME": str(self.root),
               "XDG_STATE_HOME": str(self.root / "state"), "XDG_CONFIG_HOME": str(self.root / "config"),
               "FAKE_RAN": str(ran), "CLAUDE_CODE_SESSION_ID": SESSION, "CLAUDECODE": "1", "FLEET_TITLE_DISABLE": "1"}
        done = subprocess.run([sys.executable, str(ROOT / "utilities/capability-route.py"), "compose", "--start", "--unit",
                               "general/explore", "--slug", "mac-unit", "--prompt-file", "brief.txt", "--pin", "worker=claude"],
                              cwd=project, env={**self.env, **env}, capture_output=True, text=True, timeout=180)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        jobs = next((self.root / "state").rglob("jobs.log"), None)
        self.assertIsNotNone(jobs, done.stdout + done.stderr)

        def row():
            fields = jobs.read_text().splitlines()[-1].split("\t")
            return fields[1], dict(part.split("=", 1) for part in fields[5].split(",") if "=" in part)

        wait_for(lambda: row()[0] == "done" and "launch_outcome" in row()[1], 120, 0.2)
        status, meta = row()
        self.assertEqual(ran.read_text().split(), [meta["attempt_id"]], done.stdout)
        self.assertEqual((status, meta["note"], meta["launch_lifecycle"], meta["pid_ns"], meta["launch_outcome"],
                          meta["attempt_descendant_proof"]),
                         ("done", "completed-marker", "detached", "pid:[0]", "governed-process-group-drained",
                          "attempt-tagged-empty-v1"))
        # Only the summary owner may still be there: it waits up to 75 s for the last summary and
        # then ends, on Linux as well (dispatch_summary.DEFAULT_FINAL_GRACE).
        def others():
            return {pid: line for pid, line in self.own().items() if "dispatch_summary.py supervise" not in line}

        wait_for(lambda: not others(), 30, 0.2)
        self.assertEqual(others(), {})


if __name__ == "__main__":
    unittest.main()
