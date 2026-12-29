#!/usr/bin/env python3
"""A worker that left nothing behind is quiet at once, whatever unrelated process lives (2026-12-02).

The worker governor (`model-worker-governor.py run --class dispatch`) adopts its worker's
orphans as a child subreaper, so `setsid`, a double fork or a daemon cannot leave its
lineage. After the runtime returns and its group drains, it collects every zombie and asks
the kernel once more: only ECHILD (no child at all) writes `lineage_empty=<pid>:<pid_start>`
on its own row. A denied environment then reads as outside the attempt only while that fact
names the row's exact, already gone leader, the row was never respawned, and this observer
holds the namespace authority. Readable tags, the group verdict and every other rule stay.

Scenes S1-S16 of the build assignment run real governors over real fixture workers in a
private scratch directory. An unreadable process is a real non-dumpable one
(`prctl(PR_SET_DUMPABLE, 0)`). A refusal the host itself makes for any other process is held
out of the in-process scans, so a real unreadable process on the test machine never changes
what a scene reads; the one real watcher run (S1) needs no such filter, because the fact it
reads places every denied environment outside the attempt.

The follow-up (2026-12-02) keeps that last act light and bounded: the import waits for ECHILD,
and the registry lock is only tried briefly (`lock_tries`); a busy lock leaves no fact and the
governor ends as it did before the fact existed. Scenes W1-W6 fix that and the reader's
narrowing conditions one by one.

A worker that leaves a helper behind has no such fact. When its terminal server runs under
`bwrap`, every process of the account outside that user namespace is unreadable, and one of
them alone used to hold the end back for good (2026-12-23). Scenes U1-U3 run this file again
inside a real `bwrap` beside such a process: the end follows, while an attempt launched outside
and an unreadable child of the attempt itself still wait. Scene U4 starts an experiment inside
beside a Hearting tmux server that a login outside started: it must stay where it can be seen.
Scene U5 starts one in a sandbox with a pid namespace of its own, where a server would end with it.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import fcntl
import importlib.util
import json
import shutil
import signal
import stat
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "tools"))
from fixture_processes import remove_temporary_directory, unique_attempt_id  # noqa: E402
import dispatch_contract as D  # noqa: E402
import dispatch_contract_process as PROCESS  # noqa: E402
import dispatch_contract_registry as REGISTRY  # noqa: E402
import dispatch_replacement as REPLACEMENT  # noqa: E402
import foreground_activity as ACTIVITY  # noqa: E402
import gpu_leases as GPU  # noqa: E402
import route_authority as AUTHORITY  # noqa: E402
from split_module_fixture import patch_split  # noqa: E402

GOVERNOR = HERE / "model-worker-governor.py"
WATCHER = HERE / "dispatch-reap-watch.py"
CURRENT = {"attempt_schema_version": "2", "dispatch_depth": "2", "transport": "headless",
           "execution_surface": "registered-headless", "registered_worker": "1",
           "fallback_hop": "same-harness-headless"}
REASON = "attempt-descendant-unverifiable"
CLOSED = frozenset({"open", "running", "done", "killed", "cancelled"})

# The fixture worker. `hold` is a process that records its pid (after it became non-dumpable
# when asked) and lives until `stop-<name>` or `stop-all` appears, at most 60 seconds.
JOB = r'''
import ctypes, os, pathlib, subprocess, sys, time
base, gate, mode, rest = pathlib.Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4:]
end = rest[rest.index("--end") + 1] if "--end" in rest else ""
QUIET = dict(stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
HOLDER = pathlib.Path(__file__).with_name("job.py")   # never the fake harness CLI copy (S14)

def until(name, limit=60.0):
    stop = time.monotonic() + limit
    while not (base / name).exists() and time.monotonic() < stop:
        time.sleep(0.01)

def record(name, value):
    (base / (name + ".tmp")).write_text(str(value))
    (base / (name + ".tmp")).replace(base / name)

def detach(name, *flags, env=None):
    """A double fork: the intermediate exits at once, so the holder is orphaned right away."""
    code = "import subprocess,sys; subprocess.Popen(sys.argv[1:], start_new_session=True, **%r)" % ({},)
    subprocess.run([sys.executable, "-c", code, sys.executable, str(HOLDER), str(base), "-", "hold", name, *flags],
                   env=env, check=True, **QUIET)
    until(name + ".pid")

if mode == "hold":
    name, flags = rest[0], rest[1:]
    if "nodump" in flags:
        ctypes.CDLL(None).prctl(4, 0, 0, 0, 0)  # PR_SET_DUMPABLE 0: the environment cannot be read
    record(name + ".pid", os.getpid())
    stop = time.monotonic() + 60
    while time.monotonic() < stop and not (base / ("stop-" + name)).exists() and not (base / "stop-all").exists():
        if "burn" in flags:
            sum(range(20000))
        else:
            time.sleep(0.01)
    sys.exit(0)

record("job.pid", os.getpid())
until(gate)
untagged = {key: value for key, value in os.environ.items() if key != "AGENT_DISPATCH_ATTEMPT_ID"}
if mode == "tagged-nodump":
    detach("leak", "nodump")
elif mode == "untagged":
    detach("leak", env={})
elif mode == "tagged":
    detach("leak")
elif mode == "checkpoint":
    detach("checkpoint", env=untagged)
elif mode == "experiment":
    detach("experiment")
elif mode == "burn-cli":
    detach("burner", "burn", env=untagged)
elif mode == "ssh-agent":
    out = subprocess.run(["ssh-agent", "-a", str(base / "agent.sock")], capture_output=True, text=True, check=True)
    record("agent.pid", out.stdout.split("SSH_AGENT_PID=", 1)[1].split(";", 1)[0])
elif mode == "many":
    for _ in range(300):
        pid = os.fork()
        if pid == 0:
            if os.fork() == 0:
                time.sleep(0.02)
                os._exit(0)
            os._exit(0)
        os.waitpid(pid, 0)
    time.sleep(1.0)
    parent = str(os.getppid()).encode()
    zombies = 0
    for entry in os.listdir("/proc"):
        try:
            fields = open("/proc/%s/stat" % entry, "rb").read().rsplit(b")", 1)[1].split()
        except (OSError, IndexError):
            continue
        zombies += fields[0] == b"Z" and fields[1] == parent
    record("zombies", zombies)
elif mode == "child":
    child_aid, governor, root = rest[0], rest[1], rest[2]
    code = ("import pathlib,subprocess,sys; p=subprocess.Popen(sys.argv[2:], start_new_session=True, "
            "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL); "
            "pathlib.Path(sys.argv[1]).write_text(str(p.pid))")
    subprocess.run([sys.executable, "-c", code, str(base / "child.pid.tmp"), sys.executable, governor, "--root", root,
                    "run", "--class", "dispatch", "--", sys.executable, __file__, str(base), "go-child", "nothing"],
                   env=dict(os.environ, AGENT_DISPATCH_ATTEMPT_ID=child_aid), check=True, **QUIET)
    (base / "child.pid.tmp").replace(base / "child.pid")
elif mode in ("bwrap-ended", "bwrap-left"):
    sandbox = ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--unshare-pid", "--unshare-user",
               "--", "sh", "-c", "setsid sleep 3 & sleep 0.3; exit 0" if mode == "bwrap-ended" else "sleep 3", str(base)]
    if mode == "bwrap-ended":   # the namespace init ends; the kernel ends the sleeper inside with it
        subprocess.run(sandbox, check=True, **QUIET)
    else:                       # the sandbox still runs when the worker ends
        record("sandbox.pid", subprocess.Popen(sandbox, start_new_session=True, **QUIET).pid)
record("ready", 1)
if end:
    until(end)
print(HANDOFF, flush=True)
record("job-end", time.monotonic())
sys.exit(int(rest[rest.index("--exit") + 1]) if "--exit" in rest else 0)
'''.replace("HANDOFF", repr("artifact: -\nverdict: PASS\nblocker: none"))
HANDOFF = "artifact: -\nverdict: PASS\nblocker: none\n"

# The governor with `prctl` refused: the in-process seam of S5, as a real governor process.
SEAM = ("import importlib.util,sys; sys.path.insert(0, sys.argv[1]);"
        " spec=importlib.util.spec_from_file_location('model_worker_governor', sys.argv[2]);"
        " g=importlib.util.module_from_spec(spec); spec.loader.exec_module(g);"
        " g._become_subreaper=lambda: False; sys.argv=sys.argv[2:]; raise SystemExit(g.main())")
# A real governor whose last act reports on stderr how often it imported `dispatch_contract` (W3).
COUNTED = r'''
import builtins, importlib.util, sys
sys.path.insert(0, sys.argv[1])
spec = importlib.util.spec_from_file_location("model_worker_governor", sys.argv[2])
g = importlib.util.module_from_spec(spec)
spec.loader.exec_module(g)
last, real, seen = g._record_lineage_empty, builtins.__import__, []

def counted(*args):
    builtins.__import__ = lambda name, *rest, **kw: (seen.append(name) if name == "dispatch_contract" else None) or real(name, *rest, **kw)
    try:
        last(*args)
    finally:
        builtins.__import__ = real
        print(f"imports={len(seen)}", file=sys.stderr)
g._record_lineage_empty = counted
sys.argv = sys.argv[2:]
raise SystemExit(g.main())
'''
# Another process holding the registry lock for five seconds; it records when it lets go (W1).
LOCK_HOLDER = ("import fcntl,pathlib,sys,time; f=open(sys.argv[1],'a'); fcntl.flock(f.fileno(),fcntl.LOCK_EX);"
               " pathlib.Path(sys.argv[2]).write_text('1'); time.sleep(5.0);"
               " pathlib.Path(sys.argv[3]).write_text(repr(time.monotonic()))")
# The real watcher, with the host's refusals held out as in the in-process scans (U1).
WATCH = r'''
import runpy, sys
sys.path.insert(0, sys.argv[1])
import dispatch_contract_process as P
real, own = P._tag_access_observation, set(sys.argv[2].split(","))
P._tag_access_observation = lambda entry, start="": real(entry, start) if entry.name in own else ("", "")
sys.argv = sys.argv[3:]
runpy.run_path(sys.argv[0], run_name="__main__")
'''
# A launcher that ends at once; it prints the server its run went to (U5).
LAUNCH = ("import json, sys; sys.path.insert(0, sys.argv[1]); import gpu_leases as G;"
          " print(json.dumps(G.launch_compute(json.loads(sys.argv[2]), G.serialized_payload_source())['tmux_transport']))")


def row_text(metadata, status="done"):
    pipe = ",".join(f"{key}={value}" for key, value in {**CURRENT, **metadata}.items())
    return f"2026-12-02T00:00:00Z\t{status}\t/r\t/w\tplan\t{pipe}"


def alive(pid, start):
    observed = D.process_observation(pid)
    return observed[0] == "present" and observed[1] == start and observed[2] != "Z"


class LineageFactTest(unittest.TestCase):

    def setUp(self):
        self.own = set()
        self.owned = []          # (pid, start) of every fixture process this test started
        real = D._tag_access_observation
        held = patch_split(D, "_tag_access_observation", side_effect=lambda entry, start="": (
            real(entry, start) if entry.name.isdigit() and int(entry.name) in self.own else ("", "")))
        held.start()
        self.addCleanup(held.stop)
        self.base = Path(tempfile.mkdtemp(prefix="qlf-"))
        self.addCleanup(remove_temporary_directory, self.base)
        self.addCleanup(self.settle)
        self.jobs = self.base / "jobs.log"
        self.jobs.write_text("", encoding="utf-8")
        self.job = self.base / "job.py"
        self.job.write_text(JOB, encoding="utf-8")
        self.runs = 0

    # -- fixture lifetime ------------------------------------------------------------------
    def settle(self):
        """Stop every fixture process this test started (by exact pid and start), then check none is left."""
        for directory in self.base.glob("run-*"):
            (directory / "stop-all").touch()
            (directory / "go-child").touch()
            (directory / "end").touch()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline and any(alive(pid, start) for pid, start in self.owned):
            time.sleep(0.02)
        for pid, start in self.owned:
            if alive(pid, start):
                try:
                    os.kill(pid, signal.SIGKILL)
                except OSError:
                    pass
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline and any(alive(pid, start) for pid, start in self.owned):
            time.sleep(0.02)
        left = [(pid, start) for pid, start in self.owned if alive(pid, start)]
        self.assertEqual(left, [], "fixture processes left")

    def wait_for(self, path):
        deadline = time.monotonic() + 20
        while not path.exists():
            self.assertLess(time.monotonic(), deadline, f"{path.name} never appeared")
            time.sleep(0.01)

    def own_pid(self, directory, name, *, unreadable=False):
        path = directory / name
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                pid = int(path.read_text())
                break
            except (OSError, ValueError):
                time.sleep(0.01)
        else:
            self.fail(f"{name} never recorded")
        start = D.process_start_ticks(pid)
        self.owned.append((pid, start))
        if unreadable:
            self.own.add(pid)
            try:
                (Path("/proc") / str(pid) / "environ").read_bytes()
                self.skipTest("this host reads a non-dumpable process's environment (CAP_SYS_PTRACE)")
            except PermissionError:
                pass
        return pid, start

    def environment(self, attempt):
        env = {**os.environ, "AGENT_DISPATCH_ATTEMPT_ID": attempt, "AGENT_DISPATCH_JOBS": str(self.jobs),
               "AGENT_ARTIFACT_ROOT": str(self.base), "AGENT_MODEL_GOVERNOR_ROOT": str(self.base / "governor"),
               "RESOURCE_RUN_REGISTRY": str(self.base / "resources.json"),
               "AGENT_RESOURCE_RUN_INDEX": str(self.base / "resource-index.json"),
               "XDG_STATE_HOME": str(self.base / "state"), "COMPUTE_HOSTS_CONFIG": str(self.base / "compute.json")}
        env.pop("AGENT_MODEL_GOVERNOR_RESERVATION_TOKEN", None)
        return env

    def append_row(self, metadata, status):
        with open(f"{self.jobs}.lock", "a", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            with self.jobs.open("a", encoding="utf-8") as registry:
                registry.write(row_text(metadata, status) + "\n")

    def start(self, mode, *rest, seam=False, script=None, status="done", worker_type="stage"):
        """A real governor over the fixture worker, with its exact registry row written before `go`."""
        self.runs += 1
        directory = self.base / f"run-{self.runs}"
        directory.mkdir()
        attempt = unique_attempt_id(f"att-lineage-{self.runs}")
        command = ["--root", str(self.base / "governor"), "run", "--class", "dispatch", "--",
                   sys.executable, str(script or self.job), str(directory), "go", mode, *rest]
        argv = ([sys.executable, "-c", SEAM if seam is True else seam, str(HERE), str(GOVERNOR), *command] if seam
                else [sys.executable, str(GOVERNOR), *command])
        with open(directory / "governor.err", "w", encoding="utf-8") as err, \
                open(directory / "governor.out", "w", encoding="utf-8") as out:
            governor = subprocess.Popen(argv, env=self.environment(attempt), start_new_session=True,
                                        stdin=subprocess.DEVNULL, stdout=out, stderr=err)
        identity = D.process_launch_identity(governor.pid)
        self.owned.append((governor.pid, identity["pid_start"]))
        self.addCleanup(lambda: governor.poll() is None and governor.kill() or governor.wait(10))
        self.own_pid(directory, "job.pid")
        metadata = {**identity, **D.process_launch_cgroup(governor.pid), "attempt_id": attempt, "launch_lifecycle": "detached", "launch_started": "1",
                    "worker_type": worker_type, "route_id": "rt-lineage-fact", "route_node": "plan",
                    "note": "completed-supervisor"}
        self.append_row(metadata, status)
        return governor, directory, attempt

    def finish(self, governor, directory, *, timeout=30):
        """Release the worker and wait for the governor: (exit code, seconds from the worker's end)."""
        (directory / "go").touch()
        code = governor.wait(timeout=timeout)
        ended = time.monotonic()
        try:
            tail = ended - float((directory / "job-end").read_text())
        except (OSError, ValueError):
            tail = float("nan")
        return code, tail

    def row(self, attempt):
        found = [line.split("\t") for line in self.jobs.read_text(encoding="utf-8").splitlines()
                 if f"attempt_id={attempt}," in line + ","]
        self.assertEqual(len(found), 1, found)
        return found[0], D.parse_registry_metadata(found[0][5])

    def run_once(self, mode, *rest, **options):
        governor, directory, attempt = self.start(mode, *rest, **options)
        code, tail = self.finish(governor, directory)
        fields, meta = self.row(attempt)
        return code, tail, meta, directory, fields

    def late_unreadable(self):
        """An unrelated process born after the attempt: double forked (parent init or a subreaper), non-dumpable."""
        directory = self.base / f"run-late-{len(self.owned)}"
        directory.mkdir()
        code = "import subprocess,sys; subprocess.Popen(sys.argv[1:], start_new_session=True)"
        subprocess.run([sys.executable, "-c", code, sys.executable, str(self.job), str(directory), "-",
                        "hold", "late", "nodump"], check=True)
        return self.own_pid(directory, "late.pid", unreadable=True)

    def verdicts(self, meta):
        """What every reader of the wait consumes: the shared verdict (join, `finish`, close), the batch
        observer's pass (the watcher's scan), the next start's readiness and the replacement decision."""
        line = row_text({**meta, "note": "completed-marker"})   # the predecessor as the start gate reads it
        verdict = D.attempt_process_quiescence(meta, terminal_receipt=True)
        with D.process_table_scan_scope():
            batch = D.attempt_process_quiescence(meta, terminal_receipt=True)
        readiness = D.completion_attempt_readiness(
            {"route_id": "rt-lineage-fact"}, {"id": "plan", "kind": "pipeline-stage"},
            {"attempt_id": meta["attempt_id"], "registered_worker": True}, self.jobs, registry_lines=[line])
        decision = AUTHORITY.decide_continuation(action="replacement", status="done",
                                                 metadata={"attempt_id": meta["attempt_id"]}, facts={"process": verdict})
        replacement = (REPLACEMENT._process_error(verdict, meta).detail if verdict.state != "quiescent" else "")
        return {"verdict": (verdict.state, verdict.reason, getattr(verdict, "blocker", "")),
                "batch": (batch.state, batch.reason, getattr(batch, "blocker", "")),
                "tags": D.attempt_tagged_descendants(meta).state,
                "readiness": (readiness.state, readiness.reason, getattr(readiness, "blocker", "")),
                "decision": (decision.reason, decision.detail), "replacement": replacement}

    def fact(self, meta):
        return meta.get("lineage_empty")

    def leader(self, meta):
        return f"{meta['pid']}:{meta['pid_start']}"

    # -- S1: nothing left + a late unrelated unreadable daemon --------------------------------
    def test_s1_nothing_left_is_quiescent_beside_an_unrelated_unreadable_daemon(self):
        governor, directory, attempt = self.start("nothing")
        late, late_start = self.late_unreadable()
        code, _tail = self.finish(governor, directory)
        _fields, meta = self.row(attempt)
        # First check before installation: the leaf governor ended with no child left.
        self.assertEqual(self.fact(meta), self.leader(meta), "lineage_empty not written")
        self.assertEqual(code, 0)
        quiet = self.verdicts(meta)
        print(f"S1 with the fact: {quiet}", flush=True)
        self.assertEqual(quiet["verdict"][0], "quiescent")
        self.assertEqual(quiet["batch"][0], "quiescent")
        self.assertEqual(quiet["tags"], "empty")
        self.assertEqual(quiet["readiness"][0], "ready")
        self.assertNotIn(quiet["decision"][0], {"replacement-process-unverifiable", "replacement-process-live"})
        # The same row without the fact is today's wait on the late daemon (#2163's words).
        today = self.verdicts({k: v for k, v in meta.items() if k != "lineage_empty"})
        self.assertEqual(today["verdict"], ("unverifiable", REASON, f"blocker_pid={late}"))
        # The real watcher's first scan seals the drain receipt while the daemon still lives.
        watcher_env = dict(self.environment(attempt))
        watcher_env.pop("AGENT_DISPATCH_ATTEMPT_ID", None)
        begun = time.monotonic()
        watcher = subprocess.run(
            [sys.executable, str(WATCHER), "--jobs", str(self.jobs), "--attempt-id", attempt,
             "--pid", meta["pid"], "--pid-start", meta["pid_start"], "--pgid", meta["pgid"], "--interval", "0.02"],
            env=watcher_env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=60)
        self.assertEqual(watcher.returncode, 0, watcher.stderr)
        self.assertLess(time.monotonic() - begun, 30)
        self.assertTrue(alive(late, late_start))
        _fields, sealed = self.row(attempt)
        self.assertEqual(sealed.get("launch_outcome"), "governed-process-group-drained")
        self.assertEqual(sealed.get("attempt_descendant_proof"), D.ATTEMPT_DESCENDANT_PROOF)
        self.assertEqual(self.verdicts(sealed)["verdict"][0], "quiescent")
        # Resuming an attempt whose open row was left behind: the shared verdict says it is gone.
        open_jobs = self.base / "open-jobs.log"
        open_jobs.write_text(row_text(meta, "running") + "\n", encoding="utf-8")
        state = D.existing_attempt_launch_state(open_jobs, attempt)
        self.assertEqual(state[0], "existing-dead")

    # -- S2-S4: a worker that leaves something behind writes no fact; today's path ----------
    def test_s2_a_double_forked_unreadable_tagged_daemon_keeps_today_unverifiable(self):
        code, _tail, meta, directory, _fields = self.run_once("tagged-nodump")
        leak, leak_start = self.own_pid(directory, "leak.pid", unreadable=True)
        self.assertEqual(code, 0)
        self.assertIsNone(self.fact(meta))
        self.assertEqual(self.verdicts(meta)["verdict"], ("unverifiable", REASON, f"blocker_pid={leak}"))
        (directory / "stop-leak").touch()
        deadline = time.monotonic() + 10
        while alive(leak, leak_start) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(self.verdicts(meta)["verdict"][0], "quiescent")

    def test_s3_s4_a_left_background_process_writes_no_fact_and_reads_as_today(self):
        for mode, expected in (("untagged", "quiescent"), ("tagged", "live")):
            with self.subTest(mode=mode):
                results = []
                for seam in (False, True):   # True: prctl refused, which is today's governor
                    code, _tail, meta, directory, _fields = self.run_once(mode, seam=seam)
                    self.own_pid(directory, "leak.pid")
                    self.assertEqual(code, 0)
                    self.assertIsNone(self.fact(meta))
                    results.append(self.verdicts(meta)["verdict"][:2])
                    (directory / "stop-leak").touch()
                self.assertEqual(results[0], results[1])
                self.assertEqual(results[0][0], expected)

    # -- S5: killed before the write, or prctl refused --------------------------------------
    def test_s5_killed_before_writing_or_subreaper_refused_writes_nothing(self):
        governor, directory, attempt = self.start("nothing")
        os.killpg(governor.pid, signal.SIGKILL)
        governor.wait(timeout=10)
        self.assertIsNone(self.fact(self.row(attempt)[1]))
        # Refused: the orphan goes where it goes today (not to the governor), the exit code is the
        # same, and nothing is written even though the worker left nothing alive at the end.
        for seam in (True, False):
            governor, directory, attempt = self.start("tagged", "--end", "end", seam=seam)
            (directory / "go").touch()
            leak, start = self.own_pid(directory, "leak.pid")
            parent = int(Path(f"/proc/{leak}/stat").read_text().rsplit(")", 1)[1].split()[1])
            self.assertEqual(parent == governor.pid, not seam)
            (directory / "stop-leak").touch()
            deadline = time.monotonic() + 10
            while alive(leak, start) and time.monotonic() < deadline:
                time.sleep(0.02)
            (directory / "end").touch()
            self.assertEqual(governor.wait(timeout=30), 0)
            meta = self.row(attempt)[1]
            self.assertEqual(self.fact(meta), None if seam else self.leader(meta))

    # -- S6, S7, S10, S13: what the reader does with the field -------------------------------
    def dead_leader(self, name="att-lineage-read"):
        attempt = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        meta = dict(D.process_launch_identity(attempt.pid), pgid=str(attempt.pid),
                    attempt_id=unique_attempt_id(name), launch_lifecycle="detached",
                    route_id="rt-lineage-fact", route_node="plan", note="completed-marker")
        attempt.terminate()
        attempt.wait(timeout=5)
        return meta

    def test_s6_s7_s10_s13_the_reader_uses_only_an_exact_unrespawned_gone_leader(self):
        meta = self.dead_leader()
        late, _start = self.late_unreadable()
        word = f"blocker_pid={late}"
        old = self.verdicts(meta)                                   # S6: a row without the field
        with mock.patch.object(PROCESS, "_lineage_empty_fact", return_value=False):
            main = self.verdicts(meta)                              # the reader as on main
        self.assertEqual(old, main)
        self.assertEqual(old["verdict"], ("unverifiable", REASON, word))
        self.assertEqual(old["readiness"], ("unverifiable", REASON, word))
        self.assertEqual(old["replacement"], f"{REASON}:{word}")   # S10: #2163's text
        leader = self.leader(meta)
        ignored = {
            "S7 another start": {"lineage_empty": f"{meta['pid']}:{int(meta['pid_start']) + 1}"},
            "S7 another pid": {"lineage_empty": f"{int(meta['pid']) + 1}:{meta['pid_start']}"},
            "S13 respawned": {"lineage_empty": leader, "owner_identity_lineage": f"{meta['pid']}:1"},
            "foreign observer": {"lineage_empty": leader, "pid_observer_ns": "pid:[1]", "pid_ns": "pid:[1]"},
        }
        for scene, extra in ignored.items():
            with self.subTest(scene=scene):
                read = self.verdicts({**meta, **extra})
                if scene == "foreign observer":
                    self.assertEqual(read["verdict"][0], "unverifiable")
                    continue
                self.assertEqual(read, old)                         # S10: same words, blocker_pid included
        exact = self.verdicts({**meta, "lineage_empty": leader})
        self.assertEqual((exact["verdict"][0], exact["readiness"][0], exact["tags"]), ("quiescent", "ready", "empty"))
        # A readable tagged process still wins over the fact.
        tagged = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"],
                                  env={**os.environ, D.ATTEMPT_DESCENDANT_ENV: meta["attempt_id"]})
        self.owned.append((tagged.pid, D.process_start_ticks(tagged.pid)))
        self.addCleanup(tagged.wait, 5)
        self.addCleanup(tagged.kill)
        live = self.verdicts({**meta, "lineage_empty": leader})["verdict"]
        self.assertEqual(live[:2], ("live", "attempt-descendant-live"))

    # -- S8: any live child, of other credentials too ----------------------------------------
    def test_s8_any_live_child_writes_no_fact(self):
        governor, directory, attempt = self.start("untagged")
        (directory / "go").touch()
        self.own_pid(directory, "leak.pid")
        self.assertEqual(governor.wait(timeout=30), 0)
        self.assertIsNone(self.fact(self.row(attempt)[1]))
        agent = shutil.which("ssh-agent")
        if not agent or not os.stat(agent).st_mode & stat.S_ISGID:
            self.skipTest("no setgid ssh-agent on this host: the other-credentials child is not built")
        code, _tail, meta, directory, _fields = self.run_once("ssh-agent")
        pid, _start = self.own_pid(directory, "agent.pid", unreadable=True)
        self.assertEqual(code, 0)
        self.assertIsNone(self.fact(meta))
        os.kill(pid, signal.SIGTERM)

    # -- S9: hundreds of short daemons ---------------------------------------------------------
    def test_s9_hundreds_of_short_daemons_leave_no_zombies_and_then_the_fact(self):
        code, _tail, meta, directory, _fields = self.run_once("many")
        self.assertEqual(code, 0)
        zombies = int((directory / "zombies").read_text())
        print(f"S9 measured: zombies under the governor after 300 short daemons = {zombies}", flush=True)
        self.assertLessEqual(zombies, 3)
        self.assertEqual(self.fact(meta), self.leader(meta))

    # -- S11: the supervisor already closed the row ---------------------------------------------
    def test_s11_a_closed_row_gets_the_fact_and_its_seals_stay(self):
        governor, directory, attempt = self.start("nothing", status="done")
        before = self.row(attempt)[0]
        code, _tail = self.finish(governor, directory)
        fields, meta = self.row(attempt)
        self.assertEqual(code, 0)
        self.assertEqual(self.fact(meta), self.leader(meta), "lineage_empty not written on a done row")
        self.assertEqual(fields[1], "done")
        # Only the one field was added; identity and the cleanup binding are unchanged.
        self.assertEqual(fields[5], before[5] + f",lineage_empty={self.leader(meta)}")
        self.assertEqual(REGISTRY._immutable_attempt_identity(fields), REGISTRY._immutable_attempt_identity(before))
        self.assertEqual(D.launched_attempt_identity(fields), D.launched_attempt_identity(before))
        self.assertEqual(PROCESS._cancellation_quiescence_binding_digest(meta),
                         PROCESS._cancellation_quiescence_binding_digest(D.parse_registry_metadata(before[5])))
        # The terminal cleanup seal made after the fact is valid and stays valid.
        values = PROCESS._terminal_cleanup_values(meta)
        self.assertTrue(values.get("cleanup_receipt_digest"))
        sealed = {**meta, **values}
        self.assertEqual(PROCESS._cleanup_receipt_reason(sealed), "attempt-cleanup-proven")
        self.assertEqual(PROCESS._cleanup_receipt_reason({k: v for k, v in sealed.items() if k != "lineage_empty"}),
                         "attempt-cleanup-proven")
        # A writer naming only open rows (the CAS default) would not have written it.
        self.assertFalse(D.annotate_attempt_row_if(self.jobs, attempt, {"lineage_empty": "x"}, lambda _f: True))

    # -- S12: an owner's child worker is adopted, not killed, and its fact stands -------------
    def test_s12_a_child_worker_is_adopted_kept_alive_and_the_owner_fact_waits_for_it(self):
        for child_first in (False, True):
            with self.subTest(child_first=child_first):
                child_aid = unique_attempt_id(f"att-lineage-child-{int(child_first)}")
                governor, directory, attempt = self.start("child", child_aid, str(GOVERNOR), str(self.base / "governor"),
                                                          "--end", "owner-end", worker_type="owner")
                (directory / "go").touch()
                child, child_start = self.own_pid(directory, "child.pid")
                identity = D.process_launch_identity(child)
                self.append_row({**identity, "attempt_id": child_aid, "launch_lifecycle": "detached",
                                 "launch_started": "1", "worker_type": "unit", "note": "completed-supervisor"}, "done")
                parent = int(Path(f"/proc/{child}/stat").read_text().rsplit(")", 1)[1].split()[1])
                self.assertEqual(parent, governor.pid)                 # adopted by the owner's governor
                if child_first:
                    (directory / "go-child").touch()
                    deadline = time.monotonic() + 30
                    while alive(child, child_start) and time.monotonic() < deadline:
                        time.sleep(0.02)
                    (directory / "owner-end").touch()
                    self.assertEqual(governor.wait(timeout=30), 0)
                    self.assertEqual(self.fact(self.row(attempt)[1]), self.leader(self.row(attempt)[1]))
                else:
                    (directory / "owner-end").touch()
                    self.assertEqual(governor.wait(timeout=30), 0)     # the owner never waits for its child
                    self.assertTrue(alive(child, child_start))         # and ending does not kill it
                    self.assertIsNone(self.fact(self.row(attempt)[1]))
                    (directory / "go-child").touch()
                    deadline = time.monotonic() + 30
                    while alive(child, child_start) and time.monotonic() < deadline:
                        time.sleep(0.02)
                _fields, child_meta = self.row(child_aid)
                self.assertEqual(self.fact(child_meta), f"{child}:{child_start}")

    # -- S14: an adopted orphan's CPU under a foreground worker ---------------------------------
    def test_s14_an_adopted_orphans_cpu_counts_as_foreground_activity(self):
        cli = self.base / "claude"
        cli.write_text(JOB, encoding="utf-8")
        log = self.base / "worker.log"
        log.write_text("", encoding="utf-8")
        measured = {}
        for seam in (True, False):
            governor, directory, attempt = self.start("burn-cli", "--end", "end", seam=seam, script=cli)
            (directory / "go").touch()
            self.own_pid(directory, "burner.pid")
            self.wait_for(directory / "ready")    # the worker reaped its intermediate: its own CPU is settled
            context = ACTIVITY.ForegroundActivityContext(window_seconds=60.0, harness="claude", log_path=log, metadata={})
            monitor = ACTIVITY.ForegroundActivityMonitor(governor.pid, D.process_start_ticks(governor.pid), context)
            monitor.sample()
            time.sleep(1.0)
            observation = monitor.sample()
            measured["today" if seam else "subreaper"] = (observation.active, observation.reasons)
            (directory / "stop-burner").touch()
            (directory / "end").touch()
            self.assertEqual(governor.wait(timeout=30), 0)
        print(f"S14 measured: {json.dumps(measured)}", flush=True)
        self.assertEqual(measured["today"], (False, ()))
        self.assertTrue(measured["subreaper"][0])
        self.assertIn("process-cpu", measured["subreaper"][1])

    # -- S15, S16: detached work outlives the governor, which does not wait for it --------------
    def test_s15_s16_a_checkpoint_or_experiment_left_running_is_not_awaited_or_killed(self):
        for mode in ("checkpoint", "experiment"):
            with self.subTest(mode=mode):
                verdicts = []
                for seam in (True, False):
                    code, tail, meta, directory, _fields = self.run_once(mode, seam=seam)
                    pid, start = self.own_pid(directory, f"{mode}.pid")
                    self.assertEqual(code, 0)
                    self.assertIsNone(self.fact(meta))
                    print(f"S15/S16 measured: {mode} seam={seam} governor ended {tail:.3f}s after the worker", flush=True)
                    self.assertLess(tail, 5.0)                          # no later than the group drain
                    self.assertTrue(alive(pid, start))                  # not killed by the governor's end
                    verdicts.append(self.verdicts(meta)["verdict"][:2])
                    (directory / f"stop-{mode}").touch()
                self.assertEqual(verdicts[0], verdicts[1])
                self.assertEqual(verdicts[0][0], "quiescent" if mode == "checkpoint" else "live")

    # -- a new pid namespace left under the governor ----------------------------------------------
    def test_a_pid_namespace_left_under_the_governor_writes_no_fact(self):
        probe = shutil.which("bwrap") and subprocess.run(
            ["bwrap", "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc", "--unshare-pid",
             "--unshare-user", "--", "true"], capture_output=True, timeout=20)
        if not probe or probe.returncode != 0:
            if os.environ.get("HEARTING_REQUIRE_PIDNS") == "1":   # the CI job that installs bwrap runs it
                self.fail(f"bwrap is required for this scene: {probe and probe.stderr!r}")
            self.skipTest("bwrap is absent or refused here (unprivileged user namespaces)")
        # A sandbox still running when the worker ends stays under the governor: no fact.
        code, _tail, meta, directory, _fields = self.run_once("bwrap-left")
        self.own_pid(directory, "sandbox.pid")
        self.assertEqual(code, 0)
        self.assertIsNone(self.fact(meta))
        # A namespace whose init ended took everything inside with it: nothing is left, so the fact stands.
        code, _tail, meta, directory, _fields = self.run_once("bwrap-ended")
        self.assertEqual(code, 0)
        self.assertEqual(self.fact(meta), self.leader(meta))

    # -- U1-U3: judged from a user namespace of its own, beside a process outside it -------------
    def sandbox(self, *options):
        """The command prefix of a sandbox in a new user namespace, once this host proved to run it."""
        sandbox = ["bwrap", "--unshare-user", "--dev-bind", "/", "/", *options, "--die-with-parent", "--"]
        probe = shutil.which("bwrap") and subprocess.run([*sandbox, "true"], capture_output=True, timeout=20)
        if not probe or probe.returncode != 0:
            if os.environ.get("HEARTING_REQUIRE_PIDNS") == "1":   # the CI job that installs bwrap runs it
                self.fail(f"bwrap is required for this scene: {probe and probe.stderr!r}")
            self.skipTest("bwrap is absent or refused here (unprivileged user namespaces)")
        return sandbox

    def sandboxed(self, scene, meta=None):
        """Run one `inside_*` scene of this file in a new user namespace; a process of this account
        that stays outside it is born when the scene asks for one (`outside_process`)."""
        sandbox = self.sandbox()
        shared = self.base / "outside"
        shared.mkdir()
        (shared / "meta.json").write_text(json.dumps(meta), encoding="utf-8")
        with open(shared / "scene.out", "w", encoding="utf-8") as out:
            inside = subprocess.Popen([*sandbox, sys.executable, __file__, f"LineageFactTest.{scene}"],
                                      env={**os.environ, "QLF_OUTSIDE": str(shared)}, stdout=out, stderr=out)
        self.addCleanup(lambda: inside.poll() is None and inside.kill() or inside.wait(10))
        while inside.poll() is None and not (shared / "wanted").exists():
            time.sleep(0.01)
        outside = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(120)"], start_new_session=True)
        self.addCleanup(lambda: outside.poll() is None and outside.kill() or outside.wait(10))
        (shared / "outside.tmp").write_text(str(outside.pid))
        (shared / "outside.tmp").replace(shared / "outside.pid")
        code = inside.wait(timeout=120)
        text = (shared / "scene.out").read_text(encoding="utf-8")
        self.assertEqual(code, 0, text)
        self.assertNotIn("skipped", text)
        print("".join(line for line in text.splitlines(True) if line.startswith("U")), end="", flush=True)

    def required(self, command):
        if not shutil.which(command):
            if os.environ.get("HEARTING_REQUIRE_PIDNS") == "1":
                self.fail(f"{command} is required for this scene")
            self.skipTest(f"{command} is absent here")

    def outside_process(self):
        shared = Path(os.environ["QLF_OUTSIDE"])
        (shared / "wanted").touch()
        return self.own_pid(shared, "outside.pid", unreadable=True)

    def test_a_user_namespace_u1_an_ended_worker_does_not_wait_for_a_process_outside(self):
        self.sandboxed("inside_an_ended_worker")

    def inside_an_ended_worker(self):
        governor, directory, attempt = self.start("untagged")
        outside, outside_start = self.outside_process()
        self.assertEqual(self.finish(governor, directory)[0], 0)
        self.own_pid(directory, "leak.pid")
        _fields, meta = self.row(attempt)
        self.assertIsNone(self.fact(meta))       # it left a helper, so no fact places the denial outside
        read = self.verdicts(meta)
        print(f"U1 launched and judged inside: {read}", flush=True)
        self.assertEqual((read["verdict"][0], read["batch"][0], read["tags"], read["readiness"][0]),
                         ("quiescent", "quiescent", "empty", "ready"))
        self.assertEqual(meta["launch_user_ns"], os.readlink("/proc/self/ns/user"))
        # A row written before the namespace was recorded keeps its wait.
        old = self.verdicts({key: value for key, value in meta.items() if key != "launch_user_ns"})
        self.assertEqual(old["verdict"], ("unverifiable", REASON, f"blocker_pid={outside}"))
        self.assertEqual(old["batch"], old["verdict"])
        env = {key: value for key, value in self.environment(attempt).items() if key != "AGENT_DISPATCH_ATTEMPT_ID"}
        watcher = subprocess.run(
            [sys.executable, "-c", WATCH, str(HERE), str(outside), str(WATCHER), "--jobs", str(self.jobs),
             "--attempt-id", attempt, "--pid", meta["pid"], "--pid-start", meta["pid_start"], "--pgid", meta["pgid"],
             "--interval", "0.02"],
            env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=30)
        self.assertEqual(watcher.returncode, 0, watcher.stderr)
        self.assertTrue(alive(outside, outside_start))
        self.assertEqual(self.row(attempt)[1].get("launch_outcome"), "governed-process-group-drained")

    def test_a_user_namespace_u2_an_attempt_launched_outside_still_waits_when_judged_inside(self):
        code, _tail, meta, directory, _fields = self.run_once("untagged")
        self.own_pid(directory, "leak.pid")
        self.assertEqual((code, self.fact(meta)), (0, None))
        self.assertEqual(self.verdicts(meta)["verdict"][0], "quiescent")
        self.sandboxed("inside_a_foreign_launch", meta)

    def inside_a_foreign_launch(self):
        meta = json.loads((Path(os.environ["QLF_OUTSIDE"]) / "meta.json").read_text(encoding="utf-8"))
        outside, _start = self.outside_process()
        self.assertNotEqual(meta.get("launch_user_ns"), os.readlink("/proc/self/ns/user"))
        read = self.verdicts(meta)
        print(f"U2 launched outside, judged inside: {read}", flush=True)
        self.assertEqual(read["verdict"], ("unverifiable", REASON, f"blocker_pid={outside}"))
        self.assertEqual(read["batch"], read["verdict"])

    def test_a_user_namespace_u3_an_unreadable_child_of_the_attempt_still_waits(self):
        self.sandboxed("inside_an_unreadable_child")

    def inside_an_unreadable_child(self):
        governor, directory, attempt = self.start("tagged-nodump")
        self.outside_process()
        self.assertEqual(self.finish(governor, directory)[0], 0)
        leak, leak_start = self.own_pid(directory, "leak.pid", unreadable=True)
        _fields, meta = self.row(attempt)
        read = self.verdicts(meta)
        print(f"U3 its own unreadable child lives: {read}", flush=True)
        # The child alone: the process outside is not counted beside it (`+1`).
        self.assertEqual(read["verdict"], ("unverifiable", REASON, f"blocker_pid={leak}"))
        self.assertEqual(read["batch"], read["verdict"])
        (directory / "stop-leak").touch()
        deadline = time.monotonic() + 10
        while alive(leak, leak_start) and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertEqual(self.verdicts(meta)["verdict"][0], "quiescent")

    def server_outside(self):
        """Hearting's shared tmux server as a login outside started it, with an experiment of its own:
        (its recorded transport, the launch options for its state root, a tmux client, `compute-hosts`' liveness)."""
        self.required("tmux")
        sockets = Path(tempfile.mkdtemp(prefix="qlf-tmux-", dir="/tmp"))   # a socket path is short
        self.addCleanup(shutil.rmtree, sockets, True)
        env = {key: value for key, value in os.environ.items() if key not in {"TMUX", "TMUX_PANE"}}
        env["TMUX_TMPDIR"] = str(sockets)
        patched = mock.patch.dict(os.environ, env, clear=True)
        patched.start()
        self.addCleanup(patched.stop)
        state = self.base / "gpu" / "gpu-leases.json"
        state.parent.mkdir()
        shared = GPU.tmux_server_name(state)

        def tmux(server, *args):
            return subprocess.run(["tmux", "-L", server, *args], capture_output=True, text=True, timeout=10)

        def stop_servers():
            for socket in sockets.glob("tmux-*/*"):
                tmux(socket.name, "kill-server")
        self.addCleanup(stop_servers)
        self.assertEqual(tmux(shared, "-f", "/dev/null", "new-session", "-d", "-s", "earlier", "sleep 120").returncode, 0)
        spec = importlib.util.spec_from_file_location("compute_hosts", HERE / "compute-hosts.py")
        hosts = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(hosts)
        launch = {"state_path": str(state), "observation": {"gpus": []}, "requested": "", "task": "fixture",
                  "run_id": "fixture-experiment", "run_dir": str(self.base / "run-dir"), "cwd": str(self.base),
                  "inner": "__HEARTING_GPU_SETUP__ && sleep 120"}
        return ({"kind": "hearting-tmux-v1", "server": shared}, launch, tmux,
                lambda run_id, transport: hosts._tmux_session_alive({"ssh_host": "local"}, run_id, transport=transport))

    def test_a_user_namespace_u4_an_experiment_started_inside_stays_where_its_watcher_sees_it(self):
        earlier, launch, tmux, alive_on = self.server_outside()
        self.sandboxed("inside_an_experiment", launch)
        shown = json.loads((self.base / "outside" / "experiment.json").read_text(encoding="utf-8"))
        # Outside, the commands that follow a run find both by the server each one recorded.
        run_id = launch["run_id"]
        self.assertNotEqual(shown["transport"], earlier)
        self.assertTrue(alive_on(run_id, shown["transport"]))
        self.assertTrue(alive_on("earlier", earlier))
        self.assertEqual(self.verdicts(shown["meta"])["verdict"][:2], ("live", "attempt-descendant-live"))
        self.assertEqual(tmux(shown["transport"]["server"], "kill-session", "-t", run_id).returncode, 0)
        self.assertFalse(alive_on(run_id, shown["transport"]))
        self.assertTrue(alive_on("earlier", earlier))

    def test_a_user_namespace_u5_an_experiment_outlives_a_sandbox_a_server_would_end_with(self):
        earlier, launch, _tmux, alive_on = self.server_outside()
        for number, (name, options) in enumerate((("the /proc of outside", ()), ("a /proc of its own", ("--proc", "/proc")))):
            with self.subTest(name):
                launch.update(run_id=f"fixture-{number}", run_dir=str(self.base / f"run-dir-{number}"))
                ended = subprocess.run([*self.sandbox("--unshare-pid", *options), sys.executable, "-c", LAUNCH, str(HERE),
                                        json.dumps(launch)], capture_output=True, text=True, timeout=60)
                self.assertEqual(ended.returncode, 0, ended.stderr)
                went, runs = json.loads(ended.stdout), alive_on(launch["run_id"], json.loads(ended.stdout))
                print(f"U5 own pid namespace, {name}: shared server {went == earlier}, "
                      f"runs after the sandbox ended {runs}", flush=True)
                self.assertEqual((went, runs), (earlier, True))

    def inside_an_experiment(self):
        shared = Path(os.environ["QLF_OUTSIDE"])
        launch = json.loads((shared / "meta.json").read_text(encoding="utf-8"))
        governor, directory, attempt = self.start("untagged")
        self.outside_process()
        started = GPU.launch_compute(
            {**launch, "tmux_environment": {"AGENT_DISPATCH_ATTEMPT_ID": attempt}}, GPU.serialized_payload_source())
        self.assertEqual(self.finish(governor, directory)[0], 0)
        self.own_pid(directory, "leak.pid")
        _fields, meta = self.row(attempt)
        read = self.verdicts(meta)
        print(f"U4 its experiment runs: {read['verdict'][:2]} on {started['tmux_transport']['server']}", flush=True)
        self.assertEqual(read["verdict"][:2], ("live", "attempt-descendant-live"))
        self.assertEqual(read["batch"][:2], read["verdict"][:2])
        (shared / "experiment.json").write_text(
            json.dumps({"meta": meta, "transport": started["tmux_transport"]}), encoding="utf-8")

    # -- W1, W2: the registry lock is only tried briefly; a free one still takes the fact ----------
    def test_w1_w2_a_busy_registry_lock_leaves_no_fact_and_the_end_as_today(self):
        governor, directory, attempt = self.start("nothing", "--exit", "7")
        held, let_go = directory / "held", directory / "let-go"
        holder = subprocess.Popen([sys.executable, "-c", LOCK_HOLDER, f"{self.jobs}.lock", str(held), str(let_go)],
                                  start_new_session=True)
        self.owned.append((holder.pid, D.process_start_ticks(holder.pid)))
        self.addCleanup(lambda: holder.poll() is None and holder.kill() or holder.wait(10))
        self.wait_for(held)
        code, tail = self.finish(governor, directory)
        ended = float((directory / "job-end").read_text()) + tail
        holder.wait(timeout=10)
        print(f"W1 measured: registry lock held 5 s, governor ended {tail:.3f}s after the worker", flush=True)
        # Not awaited: about 1.0 s of tries after its group drains, so the governor ends at least 1.5 s
        # before the holder lets go; the drain's own time varies with the host and the rest is margin.
        self.assertLess(ended, float(let_go.read_text()) - 1.5, "the governor waited for the lock's holder")
        self.assertEqual(code, 7)
        self.assertEqual((directory / "governor.out").read_text(encoding="utf-8"), HANDOFF)
        self.assertEqual((directory / "governor.err").read_text(encoding="utf-8"), "")
        self.assertIsNone(self.fact(self.row(attempt)[1]))
        # W2: with the lock free the same path writes the fact (S1 and S11 too).
        code, _tail, meta, _directory, _fields = self.run_once("nothing")
        self.assertEqual((code, self.fact(meta)), (0, self.leader(meta)))

    # -- W3: a live child ends the governor without the import or the registry lock --------------
    def test_w3_a_live_child_end_opens_no_lock_and_imports_nothing(self):
        for mode, left in (("untagged", True), ("nothing", False)):
            with self.subTest(mode=mode):
                governor, directory, attempt = self.start(mode, seam=COUNTED)
                Path(f"{self.jobs}.lock").unlink()
                code, tail = self.finish(governor, directory)
                err = (directory / "governor.err").read_text(encoding="utf-8")
                meta = self.row(attempt)[1]
                print(f"W3 measured: {mode}, governor ended {tail:.3f}s after the worker, {err.strip()}", flush=True)
                self.assertEqual(code, 0)
                if left:
                    self.own_pid(directory, "leak.pid")
                    self.assertEqual(err, "imports=0\n")
                    self.assertFalse(Path(f"{self.jobs}.lock").exists())   # never opened, so never created
                    self.assertIsNone(self.fact(meta))
                else:                                                       # the counter sees an import made
                    self.assertEqual(err, "imports=1\n")
                    self.assertEqual(self.fact(meta), self.leader(meta))

    # -- W4: the runtime's exit code, with and without the fact ------------------------------------
    def test_w4_the_runtime_exit_code_is_returned_with_and_without_the_fact(self):
        for mode, written in (("nothing", True), ("untagged", False)):
            with self.subTest(mode=mode):
                code, _tail, meta, directory, _fields = self.run_once(mode, "--exit", "7")
                if not written:
                    self.own_pid(directory, "leak.pid")
                self.assertEqual(code, 7)
                self.assertEqual(self.fact(meta), self.leader(meta) if written else None)
                self.assertEqual((directory / "governor.out").read_text(encoding="utf-8"), HANDOFF)

    # -- W5: the real order -- the row is closed and sealed, then the governor's field lands --------
    def test_w5_the_field_after_the_close_and_seal_keeps_them(self):
        code, _tail, meta, _directory, fields = self.run_once("nothing", status="done")
        leader, attempt = self.leader(meta), meta["attempt_id"]
        self.assertEqual((code, self.fact(meta)), (0, leader))
        # No cleanup seal is made while its leader (the governor) lives, so the order is rebuilt on
        # this row: closed and sealed without the field, then the governor's own write.
        closed = fields[5].removesuffix(f",lineage_empty={leader}")
        self.assertNotEqual(closed, fields[5])
        seal = PROCESS._terminal_cleanup_values(D.parse_registry_metadata(closed))
        self.assertTrue(seal.get("cleanup_receipt_digest"))
        with open(f"{self.jobs}.lock", "a", encoding="utf-8") as lock:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
            text = self.jobs.read_text(encoding="utf-8")
            self.jobs.write_text(text.replace("\t".join(fields), "\t".join([*fields[:5], closed])), encoding="utf-8")
        self.assertTrue(D.annotate_attempt_row_if(self.jobs, attempt, seal, lambda _f: True, statuses=CLOSED))
        sealed_fields, sealed = self.row(attempt)
        self.assertEqual(PROCESS._cleanup_receipt_reason(sealed), "attempt-cleanup-proven")
        self.assertTrue(D.annotate_attempt_row_if(
            self.jobs, attempt, {"lineage_empty": leader}, lambda row: leader == ":".join(
                D.parse_registry_metadata(row[5]).get(key, "") for key in ("pid", "pid_start")),
            statuses=CLOSED, lock_tries=6))
        after_fields, after = self.row(attempt)
        self.assertEqual(after_fields[1], "done")
        self.assertEqual(after_fields[5], sealed_fields[5] + f",lineage_empty={leader}")
        self.assertEqual(PROCESS._cleanup_receipt_reason(after), "attempt-cleanup-proven")
        for digest in (PROCESS._cancellation_quiescence_binding_digest, PROCESS._portable_teardown_receipt_digest):
            self.assertEqual(digest(after), digest(sealed))
        self.assertEqual(REGISTRY._immutable_attempt_identity(after_fields),
                         REGISTRY._immutable_attempt_identity(sealed_fields))
        self.assertEqual(D.launched_attempt_identity(after_fields), D.launched_attempt_identity(sealed_fields))

    # -- W6: each narrowing condition of the reader keeps the fact out on its own ------------------
    def test_w6_each_reader_condition_keeps_the_fact_out_on_its_own(self):
        def read(meta, **options):
            observed = D.attempt_tagged_descendants(meta, **options)
            return observed.state, observed.reason, observed.blocker

        gone = self.dead_leader("att-lineage-conditions")
        leader = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        self.owned.append((leader.pid, D.process_start_ticks(leader.pid)))
        self.addCleanup(lambda: leader.poll() is None and leader.kill() or leader.wait(10))
        live = dict(D.process_launch_identity(leader.pid), pgid=str(leader.pid),
                    attempt_id=unique_attempt_id("att-lineage-live"), launch_lifecycle="detached",
                    route_id="rt-lineage-fact", route_node="plan", note="completed-marker")
        late, _start = self.late_unreadable()                      # born after both leaders
        # (a) The fact is on the row while its leader still lives: not used until the leader is gone.
        today = read(live)
        self.assertEqual((today[0], today[2]), ("unverifiable", f"blocker_pid={late}"))
        self.assertEqual(read({**live, "lineage_empty": self.leader(live)}), today)
        leader.terminate()
        leader.wait(timeout=10)
        self.assertEqual(read({**live, "lineage_empty": self.leader(live)})[0], "empty")
        # (b) A host-complete walk passes its own gate, then still keeps a row of another namespace
        # out; a namespace-local row recorded here keeps it out on either walk.
        fact = {"lineage_empty": self.leader(gone)}
        local = {key: value for key, value in gone.items() if not key.startswith("pid_host")}
        rows = {
            "another namespace": ({**local, "pid_observer_ns": "pid:[1]", "pid_ns": "pid:[1]"}, (True,)),
            "namespace-local here": ({**gone, "pid_ns": "pid:[1]", "pid_scope": "namespace-local"}, (True, False)),
        }
        with patch_split(PROCESS, "_current_observer_is_host_like", return_value=True):
            for scene, (row, walks) in rows.items():
                for host_complete in walks:
                    with self.subTest(scene=scene, host_complete=host_complete):
                        today = read(row, host_complete=host_complete)
                        self.assertEqual((today[0], today[2]), ("unverifiable", f"blocker_pid={late}"))
                        self.assertEqual(read({**row, **fact}, host_complete=host_complete), today)
            self.assertEqual(read({**gone, **fact}, host_complete=True)[0], "empty")   # this walk can use it
            # (c) An observer that cannot name its own namespace keeps it out of an old host-visible row.
            legacy = {key: value for key, value in local.items() if key not in ("pid_observer_ns", "pid_ns")}
            real = PROCESS.process_namespace_identity
            with patch_split(PROCESS, "process_namespace_identity",
                             side_effect=lambda pid="self": None if pid == "self" else real(pid)):
                today = read(legacy, host_complete=True)
                self.assertEqual((today[0], today[2]), ("unverifiable", f"blocker_pid={late}"))
                self.assertEqual(read({**legacy, **fact}, host_complete=True), today)


class OldIdentityJoinTest(unittest.TestCase):
    """A join of an earlier release folds an unknown field into the row identity; one retry settles it."""

    def test_an_old_identity_mismatch_settles_on_the_next_tick(self):
        import dispatch_completion_join as JOIN
        temp = tempfile.TemporaryDirectory(prefix="qlf-join-")
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        jobs, log = base / "jobs.log", base / "support.claude.jsonl"
        log.write_text(json.dumps({"type": "system", "subtype": "init"}) + "\n" + json.dumps(
            {"type": "result", "subtype": "success", "is_error": False,
             "result": "artifact: -\nverdict: PASS\nblocker: none"}) + "\n", encoding="utf-8")
        attempt = unique_attempt_id("att-lineage-join")
        meta = {"attempt_id": attempt, "attempt_schema_version": "2", "dispatch_depth": "1",
                "transport": "headless", "execution_surface": "registered-headless",
                "registered_worker": "1", "fallback_hop": "same-harness-headless",
                "worker_type": "support", "unit": "ops/session-tidy-memory",
                "assigned_contract": "session-tidy-memory", "harness": "claude",
                "launch_lifecycle": "detached", "log_file": str(log),
                "pid": "4321", "pid_start": "42", "pgid": "4321",
                "pid_ns": "test-ns", "pid_observer_ns": "test-ns",
                "artifact_root": str(base / ".agent_reports")}
        raw = "\t".join(("2026-12-02T00:00:00Z", "open", str(base), str(base), f"{attempt}-slug",
                         ",".join(f"{key}={value}" for key, value in meta.items())))
        quiet = lambda *_a, **_k: D.ProcessQuiescence("quiescent", "fixture-drained")  # noqa: E731
        old = frozenset(D.ATTEMPT_MUTABLE_METADATA - {"lineage_empty"})
        for release, expected_first in (("old", False), ("new", True)):
            with self.subTest(release=release):
                jobs.write_text(raw + "\n", encoding="utf-8")
                snapshot = JOIN.exact_attempt_row(jobs, attempt)
                jobs.write_text(raw + ",lineage_empty=4321:42\n", encoding="utf-8")   # the governor's write
                patches = [patch_split(JOIN, "attempt_process_quiescence", quiet),
                           mock.patch.object(JOIN, "run_route_completion")]
                if release == "old":
                    patches.append(mock.patch.object(REGISTRY, "ATTEMPT_MUTABLE_METADATA", old))
                for held in patches:
                    held.start()
                try:
                    first = JOIN.settle_finished_attempt(jobs, snapshot)
                    self.assertEqual(first["closed"], expected_first, first)
                    if not expected_first:
                        self.assertEqual(first["reason"], "support-binding-mismatch")
                        second = JOIN.settle_finished_attempt(jobs, JOIN.exact_attempt_row(jobs, attempt))
                        self.assertTrue(second["closed"], second)
                finally:
                    for held in reversed(patches):
                        held.stop()
                self.assertEqual(JOIN.exact_attempt_row(jobs, attempt).status, "done")


if __name__ == "__main__":
    unittest.main()
