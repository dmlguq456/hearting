#!/usr/bin/env python3
"""One dispatch start reads the registry about once, and answers as a whole read would.

A real `dispatch-headless.py --start` (a stand-in CLI on PATH) runs in its own
process. The bytes it reads are compared between a small and a large registry,
and another process writes the registry while the launch is under way: between
the reads that precede registration, and between those that precede the spawn.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
MODEL_ARGS = {
    "claude": ("--model", "claude-test", "--effort", "low"),
    "codex": ("--model", "gpt-test", "--reasoning", "low"),
    "opencode": ("--model", "opencode-test", "--variant", "low"),
}
HARNESSES = tuple(MODEL_ARGS)
ATTEMPT = "att-held-launch-0001"
LARGE_ROWS = 1200           # about 4 MB, far above what a launch reads besides the registry

# The launcher process: the adapter's own main(), with the runtime projection checks
# of an installed home stubbed out and one hook before registration or the spawn.
LAUNCHER = r'''
import importlib.util, io, json, os, subprocess, sys
from contextlib import redirect_stdout
from unittest import mock
root, harness, jobs, during, when = sys.argv[1:6]
argv = json.loads(sys.argv[6])
sys.path.insert(0, root + "/utilities")
spec = importlib.util.spec_from_file_location("launcher", root + "/adapters/" + harness + "/bin/dispatch-headless.py")
wrapper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wrapper)
real_spawn, real_claim = wrapper.spawn_claimed_attempt, wrapper.claim_attempt_row

def write_meanwhile(moment):
    if during and when == moment:
        subprocess.run([sys.executable, "-c", during, root, jobs], check=True)

def claim_attempt_row(*args, **kwargs):
    write_meanwhile("register")
    return real_claim(*args, **kwargs)

def spawn_claimed_attempt(*args, **kwargs):
    spawn = kwargs["spawn"]
    def writing_spawn(gate):
        write_meanwhile("spawn")
        return spawn(gate)
    kwargs["spawn"] = writing_spawn
    return real_spawn(*args, **kwargs)

patches = [mock.patch.object(wrapper, "spawn_claimed_attempt", spawn_claimed_attempt),
           mock.patch.object(wrapper, "claim_attempt_row", claim_attempt_row)]
for name, value in (("check_runtime_projection", 0), ("ensure_runtime_home_projection", None)):
    if hasattr(wrapper, name):
        patches.append(mock.patch.object(wrapper, name, return_value=value))
if hasattr(wrapper, "opencode_context"):      # asks the installed CLI for its model limits
    limits = {"context": 1000, "input": 1000, "output": 100}
    patches.append(mock.patch.object(wrapper.opencode_context, "prepare_launch_context", return_value={
        "model": "opencode-test", "variant": "low", "config_content": "{}", "catalog_limits": limits,
        "configured_limits": limits, "native_limits": limits, "applied_limits": limits, "final_limits": limits,
        "runtime_version": None, "compaction_policy": dict.fromkeys((
            "state", "enabled", "trigger_tokens", "output_allowance_tokens", "configured_reserve_tokens",
            "effective_reserve_tokens", "reason"))}))
for patch in patches:
    patch.start()
out = io.StringIO()
with redirect_stdout(out):
    code = wrapper.main(["dispatch-headless.py", *argv])
# This thread alone: the process totals also take in every child it waits for.
rchar = next(int(line.split()[1]) for line in open("/proc/thread-self/io") if line.startswith("rchar:"))
print(json.dumps({"code": code, "out": out.getvalue(), "rchar": rchar}))
'''

# Writers that run as another process while the launch is between two reads.
APPEND = r'''
import sys, fcntl
from pathlib import Path
sys.path.insert(0, sys.argv[1] + "/utilities")
import dispatch_contract as D
jobs = Path(sys.argv[2])
with open(str(jobs) + ".lock", "a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    D._append_registry_rows(jobs, ["2026-12-23T00:00:00Z\tdone\t/r\t/w\tother\tattempt_schema_version=2,attempt_id=att-written-meanwhile"])
'''
REWRITE = r'''
import sys, fcntl
from pathlib import Path
sys.path.insert(0, sys.argv[1] + "/utilities")
import dispatch_contract as D
jobs = Path(sys.argv[2])
with open(str(jobs) + ".lock", "a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    lines = jobs.read_text().splitlines()
    lines[0] += ",note=rewritten-meanwhile"
    D._atomic_registry_replace(jobs, lines)
'''
# An unrecorded rewrite of the same file that also grows it: nothing but the bytes tells.
OVERWRITE_IN_PLACE = r'''
import sys, fcntl
from pathlib import Path
jobs = Path(sys.argv[2])
with open(str(jobs) + ".lock", "a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    lines = jobs.read_text().splitlines()
    lines[0] += ",note=overwritten-meanwhile"
    jobs.write_text("\n".join(lines) + "\n")
'''
# The same attempt, registered and claimed by another launcher first.
CLAIM_OURS = r'''
import sys, fcntl
from pathlib import Path
sys.path.insert(0, sys.argv[1] + "/utilities")
import dispatch_contract as D
jobs = Path(sys.argv[2])
with open(str(jobs) + ".lock", "a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    D._append_registry_rows(jobs, ["2026-12-23T00:00:00Z\topen\t/r\t/w\tother\tattempt_schema_version=2,attempt_id=''' + ATTEMPT + r''',launch_claimed=1"])
'''
CLOSE_PARENT = r'''
import sys, fcntl
from pathlib import Path
sys.path.insert(0, sys.argv[1] + "/utilities")
import dispatch_contract as D
jobs = Path(sys.argv[2])
with open(str(jobs) + ".lock", "a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    lines = [line.replace("\topen\t", "\tdone\t", 1) if "attempt_id=att-parent-fixture," in line else line
             for line in jobs.read_text().splitlines()]
    D._atomic_registry_replace(jobs, lines)
'''
CLOSE_OURS = r'''
import sys, fcntl
from pathlib import Path
sys.path.insert(0, sys.argv[1] + "/utilities")
import dispatch_contract as D
jobs = Path(sys.argv[2])
with open(str(jobs) + ".lock", "a") as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    lines = [line.replace("\topen\t", "\tdone\t", 1) + ",note=closed-meanwhile"
             if "attempt_id=''' + ATTEMPT + r'''," in line else line for line in jobs.read_text().splitlines()]
    D._atomic_registry_replace(jobs, lines)
'''


@unittest.skipUnless(Path("/proc/thread-self/io").is_file(), "needs /proc I/O accounting")
class LaunchRegistryReadTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.parent = subprocess.Popen(["sleep", "120"])
        self.addCleanup(lambda: (self.parent.kill(), self.parent.wait()))
        self.parent_start = (Path("/proc") / str(self.parent.pid) / "stat").read_text().split()[21]

    def launch(self, harness, *, rows=0, during="", when="spawn"):
        root = Path(tempfile.mkdtemp(dir=self.base))
        fakebin = root / "bin"
        fakebin.mkdir()
        (fakebin / harness).write_text("#!/bin/sh\n[ \"$1\" = --version ] && echo 1.18.34\nexit 0\n", encoding="utf-8")
        (fakebin / harness).chmod(0o755)
        repo = root / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        art = root / ".agent_reports"
        art.mkdir()
        jobs = root / "jobs.log"
        filler = ",".join(f"field_{i}=" + "x" * 80 for i in range(36))
        history = "".join(
            f"2026-07-23T00:00:00Z\tdone\t/r\t/w\told-{i}\tattempt_schema_version=2,"
            f"attempt_id=att-history-{i:06d},{filler}\n" for i in range(rows))
        jobs.write_text(
            history
            + f"2026-07-23T00:00:00Z\topen\t{repo}\t{repo}\towner\t"
            "attempt_schema_version=2,dispatch_depth=1,transport=headless,"
            "execution_surface=registered-headless,registered_worker=1,"
            f"fallback_hop=same-harness-headless,worker_type=owner,harness={harness},"
            f"runtime_sandbox=fixture,attempt_id=att-parent-fixture,pid={self.parent.pid},"
            f"pid_start={self.parent_start}\n")
        argv = ["--start", "--worktree", str(repo), "--slug", "held-launch",
                "--capability", "autopilot-code", "--capability-mode", "dev", "--worker-mode", "dev/backend",
                "--intensity", "standard", "--dispatch-depth", "2", "--parent", "owner",
                "--worker-role", "code-plan", "--owner", "autopilot-code", "--jobs", str(jobs),
                "--log-dir", str(root / "logs"), "--attempt-id", ATTEMPT,
                "--parent-harness", harness, "--parent-transport", "headless", "--parent-sandbox", "fixture",
                "--launch-authority", "conductor", "--nested-eligibility", "supported",
                "--eligibility-source", f"{harness}-fixture", "--fallback-ordinal", "1",
                *MODEL_ARGS[harness]]
        env = {key: value for key, value in os.environ.items()
               if key in ("PATH", "TMPDIR", "LANG") or key.startswith("HEARTING_TEST")}
        env.update({"PATH": str(fakebin) + os.pathsep + env.get("PATH", ""), "HOME": str(root),
                    "AGENT_HOME": str(ROOT), "AGENT_ARTIFACT_ROOT": str(art), "AGENT_DISPATCH_JOBS": str(jobs),
                    "AGENT_DISPATCH_ATTEMPT_ID": "att-parent-fixture", "XDG_STATE_HOME": str(root / "state"),
                    "PYTHONDONTWRITEBYTECODE": "1"})     # both launches load the same module bytes
        size = jobs.stat().st_size
        result = subprocess.run(
            [sys.executable, "-c", LAUNCHER, str(ROOT), harness, str(jobs), during, when, json.dumps(argv)],
            env=env, capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr[-3000:])
        report = json.loads(result.stdout.splitlines()[-1])
        report.update(size=size, jobs=jobs, rows=jobs.read_text().splitlines())
        return report

    def ours(self, report):
        matches = [line for line in report["rows"] if f"attempt_id={ATTEMPT}," in line]
        self.assertEqual(len(matches), 1, report["out"][-2000:])
        return matches[0].split("\t")

    def test_a_larger_registry_is_not_read_again_at_every_step(self):
        # One whole read, and a second where another process wrote within the last 0.1 s.
        # Reading it at every step costs 17 to 21 times the added rows.
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                small, large = self.launch(harness), self.launch(harness, rows=LARGE_ROWS)
                for report in (small, large):
                    self.assertEqual(report["code"], 0, report["out"][-2000:])
                    self.assertIn("launch_started=1", self.ours(report)[5])
                extra = large["size"] - small["size"]
                self.assertLess(large["rchar"] - small["rchar"], 3 * extra,
                                f"read {(large['rchar'] - small['rchar']) / extra:.1f}x the added rows")

    def test_rows_written_by_another_process_during_the_launch_are_kept(self):
        for harness in HARNESSES:
            for name, writer, expected in (
                    ("append", APPEND, "att-written-meanwhile"),
                    ("replace", REWRITE, "note=rewritten-meanwhile"),
                    ("overwrite-in-place", OVERWRITE_IN_PLACE, "note=overwritten-meanwhile")):
                with self.subTest(harness=harness, writer=name):
                    report = self.launch(harness, rows=3, during=writer)
                    self.assertEqual(report["code"], 0, report["out"][-2000:])
                    self.assertIn(expected, "\n".join(report["rows"]))
                    self.assertEqual(len(report["rows"]), 5 + (name == "append"))
                    self.assertIn("launch_started=1", self.ours(report)[5])

    def test_an_attempt_closed_during_the_launch_is_not_started(self):
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                report = self.launch(harness, rows=3, during=CLOSE_OURS)
                self.assertNotEqual(report["code"], 0, report["out"][-2000:])
                fields = self.ours(report)
                self.assertEqual(fields[1], "done")
                self.assertIn("note=closed-meanwhile", fields[5])
                self.assertNotIn("launch_started=1", fields[5])

    def test_registration_answers_from_what_another_process_just_wrote(self):
        for harness in HARNESSES:
            with self.subTest(harness=harness, writer="same attempt claimed"):
                report = self.launch(harness, rows=3, during=CLAIM_OURS, when="register")
                fields = self.ours(report)      # no second registration of the attempt
                self.assertEqual(fields[4], "other")
                self.assertNotIn("launch_started=1", "\n".join(report["rows"]))
            with self.subTest(harness=harness, writer="parent closed"):
                report = self.launch(harness, rows=3, during=CLOSE_PARENT, when="register")
                self.assertNotEqual(report["code"], 0, report["out"][-2000:])
                self.assertNotIn("launch_started=1", "\n".join(report["rows"]))


if __name__ == "__main__":
    unittest.main()
