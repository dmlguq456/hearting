"""A reopened session takes over the routes it left running; synthetic records only.

No real route is started and no process outlives a test: `subprocess.Popen` and
`subprocess.run` are replaced, and the registry and state live in an
isolated root.
"""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
import os
from pathlib import Path
import subprocess
import sys
import types
import unittest
from types import SimpleNamespace
import time
from unittest import mock
ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools"), str(ROOT / "tools/memory/tests")]
from tidy_isolation import isolated_env
from fleet import route_chain
import session_resume
import session_route_resume as srr
import session_tidy as st
import capability_route_close
import dispatch_registry_cache

SID = "11111111-aaaa-bbbb-cccc-000000000001"
OTHER = "22222222-aaaa-bbbb-cccc-000000000002"


class _Base(unittest.TestCase):
    def setUp(self):
        self.iso = isolated_env()
        self.addCleanup(self.iso.cleanup)
        self.env = self.iso.patched_environ()
        self.env.__enter__()
        self.addCleanup(self.env.__exit__, None, None, None)

        os.environ["FLEET_SESSION_REGISTRY_DIR"] = str(self.iso.root / "registry")
        self.jobs = self.iso.root / "dispatch" / "jobs.log"
        self.jobs.parent.mkdir()
        os.environ["AGENT_DISPATCH_JOBS"] = str(self.jobs)
        for name in ("FLEET_SESSION_REGISTRY_DIR", "AGENT_DISPATCH_JOBS"):
            self.addCleanup(os.environ.pop, name, None)
        dispatch_registry_cache.clear_cache()
        self.addCleanup(dispatch_registry_cache.clear_cache)
        self.routes = self.iso.root / "routes"
        self.routes.mkdir()
        self.serial = 0

    def route(self, name, *, sid=SID, exists=True, closed=False, owner=None):
        """Route `name`'s file; `owner` adds this session's owner attempt in that status."""
        path = self.routes / f"{name}.json"
        if exists:
            path.write_text(json.dumps({"route_id": "rt-" + name, "route_hash": "sha256:" + name}))
        if closed:
            capability_route_close.outcome_path(path).write_text("{}")
        if owner:
            self.attempt(name, owner, parent_sid=sid)
        return str(path)

    def attempt(self, name, status, *, worker_type="owner", parent_sid=SID, attempt_id=None):
        """One dispatch registry row of route `name` (the real six-field shape)."""
        self.serial += 1
        attempt_id = attempt_id or f"att-{name}-{self.serial}"
        if worker_type == "owner":
            meta = {"route_id": "rt-" + name, "route_hash": "sha256:" + name,
                    "route_file": self.routes / f"{name}.json"}
        else:
            meta = {"owner_route_id": "rt-" + name, "owner_route_hash": "sha256:" + name,
                    "owner_route_file": self.routes / f"{name}.json",
                    "route_id": "rt-" + name, "route_hash": "sha256:" + name}
        meta.update(attempt_schema_version="2", attempt_id=attempt_id, worker_type=worker_type,
                    parent_sid=parent_sid, dispatch_depth="1" if worker_type == "owner" else "2")
        row = "\t".join(["2026-11-13T00:00:00Z", status, "/w", "/w", f"{name}-{worker_type}",
                         ",".join(f"{k}={v}" for k, v in meta.items())])
        with self.jobs.open("a", encoding="utf-8") as handle:
            handle.write(row + "\n")
        dispatch_registry_cache.clear_cache()
        return attempt_id


class OpenRoutesTest(_Base):
    def test_open_routes_oldest_first_unique_and_running_only(self):
        # The registry alone names them: a window reopened on another server has no route-chain ledger.
        oldest = self.route("z", owner="running")
        self.attempt("z", "running", worker_type="stage")       # another attempt of one route collapses
        self.route("closed", closed=True, owner="running")      # has an outcome
        self.route("gone", exists=False, owner="running")       # file vanished
        self.route("other", sid=OTHER, owner="running")         # another session launched it
        newest = self.route("a", owner="open")
        self.assertEqual(srr.open_routes("claude", SID), [oldest, newest])

    def test_compose_only_route_is_left_alone(self):
        # Composed but never started (folded, or replaced by another route): no attempt.
        self.route("composed")
        self.assertEqual(srr.open_routes("claude", SID), [])

    def test_route_whose_owner_ended_is_left_alone(self):
        for status in ("done", "killed", "cancelled"):
            self.route("ended-" + status, owner=status)
        # An orphan stage row does not reopen a route whose owner ended.
        self.route("orphan", owner="done")
        self.attempt("orphan", "running", worker_type="stage", parent_sid="dispatch-att-orphan")
        self.assertEqual(srr.open_routes("claude", SID), [])

    def test_latest_owner_decides(self):
        replaced = self.route("replaced", owner="done")
        self.attempt("replaced", "running")                   # its replacement still runs
        self.route("over", owner="running")
        first = self.attempt("over", "done")                  # the latest owner ended
        self.assertTrue(first)
        self.assertEqual(srr.open_routes("claude", SID), [replaced])

    def test_route_another_session_launched_is_left_alone(self):
        self.route("handed", owner=None)
        self.attempt("handed", "running", parent_sid=OTHER)
        self.assertEqual(srr.open_routes("claude", SID), [])

    def test_owner_less_route_counts_while_its_legs_run(self):
        legs = self.route("legs")
        self.attempt("legs", "running", worker_type="stage")
        self.route("legs-done")
        self.attempt("legs-done", "done", worker_type="stage")
        self.assertEqual(srr.open_routes("claude", SID), [legs])

    def test_no_attempt_or_registry_no_routes(self):
        self.assertEqual(srr.open_routes("claude", SID), [])
        self.assertEqual(srr.open_routes("codex", SID), [])
        os.environ["AGENT_DISPATCH_JOBS"] = str(self.iso.root / "absent" / "jobs.log")
        self.route("a")
        self.assertEqual(srr.open_routes("claude", SID), [])


class ChildEnvTest(_Base):
    def test_child_env_anchors_exactly_this_session(self):
        base = {"PATH": "/usr/bin", "AGENT_DISPATCH_DEPTH": "2", "AGENT_DISPATCH_CHILD": "1",
                "AGENT_DISPATCH_CURRENT_HARNESS": "codex", "AGENT_SESSION_ROLE": "worker",
                "CODEX_THREAD_ID": "stale-codex", "OPENCODE_SESSION_ID": "stale-oc",
                "CLAUDE_SESSION_ID": "stale-claude"}
        with mock.patch.dict(os.environ, base, clear=True):
            env = srr.child_env("claude", SID)
        for name in ("AGENT_DISPATCH_DEPTH", "AGENT_DISPATCH_CHILD", "AGENT_DISPATCH_CURRENT_HARNESS",
                     "AGENT_SESSION_ROLE", "CODEX_THREAD_ID", "OPENCODE_SESSION_ID", "CLAUDE_SESSION_ID"):
            self.assertNotIn(name, env)
        self.assertEqual(env["PATH"], "/usr/bin")
        self.assertEqual(env["AGENT_DISPATCH_CALLER_HARNESS"], "claude")
        from harness_capabilities import session_env
        self.assertEqual(env[session_env()["claude"][0]], SID)
        # The depth-0 writer anchor the real `start` computes is exactly this session.
        self.assertEqual(route_chain.writer_identity(env), ("claude", SID))

    def test_every_harness_resolves_to_its_own_identity(self):
        for harness in srr.HARNESSES:
            with mock.patch.dict(os.environ, {"PATH": "/usr/bin", "CLAUDE_SESSION_ID": "x"}, clear=True):
                env = srr.child_env(harness, SID)
            self.assertEqual(route_chain.writer_identity(env), (harness, SID), harness)


class ResumeCommandTest(_Base):
    """The entry's one question: is this argv a reopening command, and which session?"""

    def test_explicit_sid_forms_for_each_harness(self):
        self.assertEqual(srr.resume_command("claude", ["--resume", SID]), (True, SID))
        self.assertEqual(srr.resume_command("claude", ["-r", SID]), (True, SID))
        self.assertEqual(srr.resume_command("claude", ["--model", "x", "--resume=" + SID]), (True, SID))
        self.assertEqual(srr.resume_command("codex", ["resume", SID]), (True, SID))
        self.assertEqual(srr.resume_command("codex", ["-c", "model=o", "resume", SID]), (True, SID))
        self.assertEqual(srr.resume_command("opencode", ["--session", SID]), (True, SID))
        self.assertEqual(srr.resume_command("opencode", ["-s=" + SID]), (True, SID))

    def test_sidless_reopening_forms_for_each_harness(self):
        self.assertEqual(srr.resume_command("claude", ["--continue"]), (True, None))
        self.assertEqual(srr.resume_command("claude", ["--resume"]), (True, None))
        self.assertEqual(srr.resume_command("codex", ["resume", "--last"]), (True, None))
        self.assertEqual(srr.resume_command("codex", ["resume"]), (True, None))
        self.assertEqual(srr.resume_command("opencode", ["--continue"]), (True, None))
        self.assertEqual(srr.resume_command("opencode", ["--last"]), (True, None))
        self.assertEqual(srr.resume_command("opencode", ["-c"]), (True, None))

    def test_new_fork_and_utility_commands_are_not_reopenings(self):
        for harness, args in (
                ("claude", []), ("claude", ["--session-id", SID]), ("claude", ["--resume", SID, "--fork-session"]),
                ("claude", ["--help"]), ("claude", ["--", "--resume", SID]),
                ("codex", []), ("codex", ["fork", SID]), ("codex", ["exec", "resume", SID]),
                ("codex", ["resume", SID, "--fork"]),
                ("opencode", []), ("opencode", ["run", "--session", SID]),
                ("opencode", ["--session", SID, "--fork"]), ("opencode", ["serve"])):
            self.assertEqual(srr.resume_command(harness, args), (False, None), (harness, args))
        self.assertEqual(srr.resume_command("nope", ["--resume", SID]), (False, None))


class SpawnFromEntryTest(_Base):
    def spawn(self, harness="claude", args=("--resume", SID), env=None):
        with mock.patch.object(srr.subprocess, "Popen") as popen:
            result = srr.spawn_from_entry(harness, list(args), env={} if env is None else env, parent_pid=4242)
        return result, popen

    def test_resume_detaches_run_without_waiting(self):
        result, popen = self.spawn()
        self.assertTrue(result)
        self.assertEqual(popen.call_count, 1)
        command, kwargs = popen.call_args.args[0], popen.call_args.kwargs
        self.assertEqual(command[1:], [str(Path(srr.__file__).resolve()), "run", "--harness", "claude",
                                       "--sid", SID, "--parent-pid", "4242"])
        self.assertTrue(kwargs["start_new_session"] and kwargs["close_fds"])
        self.assertEqual(kwargs["stdin"], subprocess.DEVNULL)

    def test_sidless_resume_detaches_with_the_entry_pid(self):
        result, popen = self.spawn("codex", ("resume", "--last"))
        self.assertTrue(result)
        command = popen.call_args.args[0]
        self.assertEqual(command[1:][1:], ["run", "--harness", "codex", "--parent-pid", "4242"])

    def test_new_session_worker_and_already_spawned_spawn_nothing(self):
        for args, env in (((), None), (("--session-id", SID), None),
                          (("--resume", SID), {"AGENT_DISPATCH_DEPTH": "1"}),
                          (("--resume", SID), {srr.SPAWN_MARKER: "1"})):
            result, popen = self.spawn(args=args, env=env if env is not None else {})
            self.assertFalse(result, args)
            popen.assert_not_called()

    def test_failures_are_swallowed(self):
        with mock.patch.object(srr.subprocess, "Popen", side_effect=OSError("no exec")):
            self.assertFalse(srr.spawn_from_entry("claude", ["--resume", SID], env={}, parent_pid=4242))
        self.assertFalse(srr.spawn_from_entry("nope", ["--resume", SID], env={}, parent_pid=4242))
        self.assertFalse(srr.spawn_from_entry("claude", ["--continue"], env={}, parent_pid=None))


class ClaimOnceTest(_Base):
    """`run` looks up and marks once per opening, then starts.

    An opening is identified by its entry process (pid + birth), never by the
    hook's ledger row: at entry time that row is still the previous opening's
    (or absent), and deduping on it skipped every second reopening.
    """

    def record_resume(self, seq, ts=100.0):
        seat = session_resume._seat("claude", SID)
        st._append_ledger_entry(seat, {"event": "start", "harness": "claude", "sid": SID,
                                       "source": "resume", "ts": ts, "session_seq": seq, "prompt_seq": seq})

    def opening(self, harness="claude"):
        """One entry process of a window opening: a real pid with a real birth tick."""
        child = subprocess.Popen(["bash", "-c", f"exec -a {harness} {sys.executable} -c 'import time; time.sleep(30)'"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(child.wait, 5)
        self.addCleanup(child.kill)
        return child

    def prior_mark(self, harness, pid):
        """The previous opening's takeover mark, as `run` left it in the ledger."""
        seat = session_resume._seat(harness, SID)
        st._append_ledger_entry(seat, {"event": srr.EVENT, "harness": harness, "sid": SID,
                                       "ts": 1.0, "launch_process": srr._launch_key(pid)})

    def completed(self):
        return subprocess.CompletedProcess([], 0, stdout="", stderr="")

    def test_previous_openings_mark_does_not_skip_this_opening(self):
        # The ledger's newest resume row at entry time is the previous
        # opening's, and this opening's start row is not recorded yet (the
        # hook runs seconds later, at the first turn, or never). The previous
        # mark must not skip this takeover — for every harness.
        for harness in srr.HARNESSES:
            route = self.route(harness + "-prev", owner="running")
            self.prior_mark(harness, self.opening(harness).pid)
            current = self.opening(harness)
            _seat_key, _raw, rows = session_resume._ledger(harness, SID)
            self.assertFalse([r for r in rows if r.get("event") == "start"], harness)
            with mock.patch.object(srr.subprocess, "run", return_value=self.completed()) as run:
                results = srr.run(harness, SID, parent_pid=current.pid)
            self.assertEqual([r["state"] for r in results], ["started"], harness)
            self.assertEqual(run.call_count, 1, harness)
            capability_route_close.outcome_path(route).write_text("{}")

    def test_two_openings_without_any_start_row_both_take_over(self):
        # The hook was cancelled twice running: no start row was ever recorded,
        # yet two different openings each take over (a repeat `start` on the
        # same route is `start`'s own no-op judgment, not this mark's).
        self.route("a", owner="running")
        with mock.patch.object(srr.subprocess, "run", return_value=self.completed()) as run:
            self.assertEqual(len(srr.run("claude", SID, parent_pid=self.opening().pid)), 1)
            self.assertEqual(len(srr.run("claude", SID, parent_pid=self.opening().pid)), 1)
        self.assertEqual(run.call_count, 2)
        _seat_key, _raw, rows = session_resume._ledger("claude", SID)
        self.assertFalse([r for r in rows if r.get("event") == "start"])

    def test_same_opening_twice_starts_once(self):
        # The same entry process again (its re-exec) is the same opening.
        self.route("a", owner="running")
        current = self.opening()
        with mock.patch.object(srr.subprocess, "run", return_value=self.completed()) as run:
            self.assertEqual(len(srr.run("claude", SID, parent_pid=current.pid)), 1)
            self.assertEqual(srr.run("claude", SID, parent_pid=current.pid), [])
        self.assertEqual(run.call_count, 1)

    def test_no_running_route_marks_nothing(self):
        self.record_resume(3)
        self.assertEqual(srr.run("claude", SID), [])
        _seat_key, _raw, rows = session_resume._ledger("claude", SID)
        self.assertFalse([r for r in rows if r.get("event") == srr.EVENT])

    def test_ledger_mark_is_ignored_by_resume_lookup(self):
        self.route("a", owner="running")
        self.record_resume(3)
        self.assertEqual(session_resume._resume("claude", SID)["session_seq"], 3)
        with mock.patch.object(srr.subprocess, "run", return_value=self.completed()):
            srr.run("claude", SID)
        self.assertEqual(session_resume._resume("claude", SID)["session_seq"], 3)

    def test_sidless_run_resolves_the_proven_native_sid(self):
        self.route("a", owner="running")
        child = subprocess.Popen(["bash", "-c", f"exec -a claude {sys.executable} -c 'import time; time.sleep(30)'"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(child.wait, 5)
        self.addCleanup(child.kill)
        with mock.patch.object(srr, "_proven_sid", return_value=SID), \
             mock.patch.object(srr.subprocess, "run", return_value=self.completed()) as run:
            results = srr.run("claude", parent_pid=os.getpid())
        self.assertEqual([r["state"] for r in results], ["started"])
        self.assertEqual(run.call_count, 1)

    def test_lookup_failure_propagates_to_the_cli_boundary(self):
        # `main` swallows it (the detached child ends quietly); `run` itself
        # does not pretend a failed lookup took anything over.
        self.route("a", owner="running")
        with mock.patch.object(srr, "open_routes", side_effect=RuntimeError("boom")):
            with self.assertRaises(RuntimeError):
                srr.run("claude", SID)
            self.assertEqual(srr.main(["run", "--harness", "claude", "--sid", SID]), 0)
        self.assertEqual(srr.run("nope", SID), [])
        self.assertEqual(srr.run("claude"), [])


class RunTest(_Base):
    def completed(self, code=0, err=""):
        return subprocess.CompletedProcess([], code, stdout="", stderr=err)

    def test_starts_each_running_route_oldest_first_and_records_result(self):
        first = self.route("a", owner="running")
        second = self.route("b", owner="open")
        self.route("done", closed=True, owner="running")
        self.route("never")
        self.route("ended", owner="done")
        with mock.patch.object(srr.subprocess, "run", return_value=self.completed()) as run:
            results = srr.run("claude", SID)
        commands = [c.args[0] for c in run.call_args_list]
        self.assertEqual([c[-1] for c in commands], [first, second])
        for command in commands:
            self.assertEqual(command[2:4], ["start", "--route"])
            self.assertTrue(command[1].endswith("capability-route.py"))
        self.assertEqual([r["state"] for r in results], ["started", "started"])
        path = srr._result_path("claude", SID)
        self.assertEqual(oct(path.stat().st_mode & 0o777), "0o600")
        record = json.loads(path.read_text())
        self.assertEqual([r["route_id"] for r in record["routes"]], ["rt-a", "rt-b"])

    def test_a_refused_route_does_not_stop_the_next(self):
        self.route("a", owner="running")
        self.route("b", owner="running")
        answers = [self.completed(2, "work-parent-recovery-required"), self.completed(0)]
        with mock.patch.object(srr.subprocess, "run", side_effect=answers) as run:
            results = srr.run("claude", SID)
        self.assertEqual(run.call_count, 2)
        self.assertEqual([r["state"] for r in results], ["refused", "started"])
        self.assertIn("work-parent-recovery-required", results[0]["reason"])

    def test_a_blocked_start_is_not_recorded_started_and_notifies_once(self):
        # `start` exits 0 even when the route refuses the takeover; its result
        # state is the refusal. The record must say so, and the session gets
        # one notice through the existing notice path (same key on a repeat).
        self.route("a", owner="running")
        blocked = subprocess.CompletedProcess(
            [], 0,
            stdout=json.dumps({"state": "needs-attention",
                               "reason": "replacement-owner-child-unsettled",
                               "required_action": "resume-later"}) + "\nnext: retry later\n",
            stderr="")
        with mock.patch.object(srr.subprocess, "run", return_value=blocked), \
             mock.patch("session_notice.notify") as notify:
            results = srr.run("claude", SID)
        self.assertEqual(results[0]["state"], "needs-attention")
        self.assertEqual(results[0]["reason"], "replacement-owner-child-unsettled")
        record = json.loads(srr._result_path("claude", SID).read_text())
        self.assertEqual(record["routes"][0]["state"], "needs-attention")
        notify.assert_called_once()
        key = notify.call_args.kwargs["key"]
        self.assertEqual(key, "route-resume-blocked:rt-a")
        # The notice text follows the user's declared language (the shared
        # catalog `session_resume` uses), carrying the route and the reason.
        translate = st._ui_translator()
        self.assertEqual(notify.call_args.kwargs["subject"], translate("route-resume.blocked.subject"))
        self.assertEqual(notify.call_args.kwargs["text"],
                         translate("route-resume.blocked.text", route_id="rt-a",
                                   reason="replacement-owner-child-unsettled"))
        with mock.patch.object(srr.subprocess, "run", return_value=blocked), \
             mock.patch("session_notice.notify") as again:
            self.assertEqual(srr.run("claude", SID), [])   # same opening: not started again
        again.assert_not_called()
        # A later, different opening (a new entry process) takes over again and
        # reuses the same notice key, so the session still hears it once.
        child = subprocess.Popen(["bash", "-c", f"exec -a claude {sys.executable} -c 'import time; time.sleep(30)'"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(child.wait, 5)
        self.addCleanup(child.kill)
        with mock.patch.object(srr.subprocess, "run", return_value=blocked), \
             mock.patch("session_notice.notify") as again:
            srr.run("claude", SID, parent_pid=child.pid)
        self.assertEqual(again.call_args.kwargs["key"], key)

    def test_timeout_and_exec_failure_are_recorded_and_the_walk_continues(self):
        self.route("a", owner="running")
        self.route("b", owner="running")
        answers = [subprocess.TimeoutExpired("x", srr.START_TIMEOUT), OSError("no exec")]
        with mock.patch.object(srr.subprocess, "run", side_effect=answers):
            results = srr.run("claude", SID)
        self.assertEqual([r["state"] for r in results], ["timeout", "error"])

    def test_no_running_route_does_nothing(self):
        with mock.patch.object(srr.subprocess, "run") as run:
            self.assertEqual(srr.run("claude", SID), [])
        run.assert_not_called()
        self.assertFalse(srr._result_path("claude", SID).exists())

    def test_a_reopened_codex_window_has_its_number_reported_once_ahead_of_its_routes(self):
        from fleet import herdr_projection
        order = []
        with mock.patch.object(herdr_projection, "_defer_until_proven",
                               side_effect=lambda *a, **k: order.append((a, k))), \
             mock.patch.object(srr, "run", side_effect=lambda *_a, **_k: order.append("routes")):
            for pane, argv, reported in (("w1:p1", ["codex", "--sid", SID], True), ("w1:p1", ["claude", "--sid", SID], False),
                                         ("w1:p1", ["codex", "--parent-pid", "4242"], False), ("", ["codex", "--sid", SID], False)):
                with self.subTest(pane=pane, argv=argv), mock.patch.dict(os.environ, {"HERDR_PANE_ID": pane}):
                    order.clear()
                    self.assertEqual(srr.main(["run", "--harness", *argv]), 0)
                    self.assertEqual(order, [((SID, True), {"reopened": True})] * reported + ["routes"])

    def test_an_opening_carries_its_watches_on_once_it_is_proven_open(self):
        opened = []
        steward = types.SimpleNamespace(loader=types.SimpleNamespace(
            exec_module=lambda module: setattr(module, "session_reopened", lambda *who: opened.append(who))),
            name="_reopened_steward")
        with mock.patch.object(srr, "run", side_effect=RuntimeError("a refused route keeps no watch")), \
             mock.patch.object(srr.importlib.util, "spec_from_file_location", return_value=steward), \
             mock.patch.object(srr.importlib.util, "module_from_spec", return_value=types.SimpleNamespace()), \
             mock.patch.object(srr, "_wait_sid", side_effect=[SID, None]) as proven:
            for argv in (["--sid", SID, "--parent-pid", "4242"], ["--parent-pid", "4242"], ["--sid", SID]):
                self.assertEqual(srr.main(["run", "--harness", "claude", *argv]), 0)
        self.assertEqual(opened, [("claude", SID)])      # proven, never proven, no window process
        self.assertEqual(proven.call_count, 2)

    def test_a_reopened_codex_window_is_asked_about_its_cut_turn_once_it_is_proven_open(self):
        import session_resume
        with mock.patch.object(srr, "run"), mock.patch.object(srr, "_watches_go_on"), \
             mock.patch.object(srr, "_wait_sid", side_effect=lambda _h, pid: SID if pid == 4242 else None), \
             mock.patch("fleet.collectors.codex._control_socket", return_value="socket"), \
             mock.patch.object(session_resume, "codex_reopened", side_effect=OSError("service away")) as asked:
            for argv in (["codex", "--sid", SID, "--parent-pid", "4242"], ["codex", "--sid", SID, "--parent-pid", "1"],
                         ["codex", "--sid", SID], ["claude", "--sid", SID, "--parent-pid", "4242"]):
                self.assertEqual(srr.main(["run", "--harness", *argv]), 0)
        asked.assert_called_once_with(SID, srr._launch_key(4242), "socket", cwd=os.getcwd())

    def test_main_never_raises(self):
        with mock.patch.object(srr, "run", side_effect=RuntimeError("boom")):
            self.assertEqual(srr.main(["run", "--harness", "claude", "--sid", SID]), 0)


class OldCallSitesGoneTest(_Base):
    """The takeover has the one entry caller now: neither the SessionStart hook's
    tail nor OpenCode's resume report starts a route (or marks one)."""

    def setUp(self):
        super().setUp()
        for target, value in (("peer_obligations.request_obligation_recovery", False),
                              ("peer_obligations.ensure_normal_runner", False),
                              ("session_resume.open_work", False)):
            patcher = mock.patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def record_start(self, harness, source):
        seat = session_resume._seat(harness, SID)
        st._append_ledger_entry(seat, {"event": "start", "harness": harness, "sid": SID, "source": source,
                                       "ts": 100.0, "session_seq": 1, "prompt_seq": 0})

    def hook(self, harness, source, env=None):
        with mock.patch.object(st, "_run_hook", return_value=""), \
             mock.patch("session_resume.register", return_value=None) as register:
            st.run_hook(harness, "start", SID, source=source, env=env)
        return register

    def test_hook_resume_starts_and_marks_nothing_for_each_harness(self):
        for harness in srr.HARNESSES:
            self.record_start(harness, "resume")
            self.route("a", owner="running")
            with mock.patch.object(srr.subprocess, "Popen") as popen, \
                 mock.patch.object(srr.subprocess, "run") as run:
                register = self.hook(harness, "resume")
            register.assert_called_once()
            popen.assert_not_called()
            run.assert_not_called()
            _seat_key, _raw, rows = session_resume._ledger(harness, SID)
            self.assertFalse([r for r in rows if r.get("event") == srr.EVENT], harness)

    def test_opencode_resume_report_starts_and_marks_nothing(self):
        self.route("a", owner="running")
        child = subprocess.Popen(["bash", "-c", f"exec -a opencode {sys.executable} -c 'import time; time.sleep(30)' -s {SID}"],
                                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        self.addCleanup(child.wait, 5)
        self.addCleanup(child.kill)
        end = time.monotonic() + 5
        while time.monotonic() < end and Path(f"/proc/{child.pid}/cmdline").read_bytes().split(b"\0")[0] != b"opencode":
            time.sleep(.02)
        start = Path(f"/proc/{child.pid}/stat").read_text().rsplit(") ", 1)[1].split()[19]
        from fleet.collectors import opencode
        with mock.patch("os.getppid", return_value=child.pid), \
             mock.patch.object(opencode, "session_of_process", return_value=(SID, "opencode-tui-selection")), \
             mock.patch.object(srr.subprocess, "Popen") as popen, \
             mock.patch.object(srr.subprocess, "run") as run, \
             mock.patch("session_resume.register", return_value=None) as register:
            session_resume.record_opencode_resume({"harness": "opencode", "pid": child.pid, "start": start, "sid": SID})
        register.assert_called_once()
        popen.assert_not_called()
        run.assert_not_called()
        _seat_key, _raw, rows = session_resume._ledger("opencode", SID)
        self.assertFalse([r for r in rows if r.get("event") == srr.EVENT])

    def test_register_alone_starts_nothing(self):
        # `register` is also the steward's periodic pass: it never starts a route.
        self.record_start("claude", "resume")
        self.route("a", owner="running")
        with mock.patch.object(srr.subprocess, "Popen") as popen, \
             mock.patch.object(srr.subprocess, "run") as run, \
             mock.patch("session_resume.observation", return_value="completed"):
            self.assertIsNone(session_resume.register("claude", SID, source="resume"))
        popen.assert_not_called()
        run.assert_not_called()

    def test_steward_pass_starts_no_route(self):
        """The review probe's shape: a live session whose last start was a resume, one route
        never started and one still running; two steward inbox passes spawn nothing."""
        import peer_steward_duties as duties
        import session_notice
        self.route("abandoned")
        self.route("running", owner="running")
        seat = st.resolve_seat("claude", env={}, sid=SID)
        with st.session_state_lock(seat):
            st.record_event(seat, "claude", SID, "start", source="resume", now=1793936400)
        root = session_notice._registry().parent
        with mock.patch.object(srr.subprocess, "Popen") as popen, \
             mock.patch.object(srr.subprocess, "run") as run, \
             mock.patch.object(duties, "_live_recipients", return_value={("claude", SID)}), \
             mock.patch("dispatch_seat_handover.lineage_graph", return_value=SimpleNamespace(edges=[])), \
             mock.patch("dispatch_recipient_inbox.read_inbox", return_value=None), \
             mock.patch.object(duties, "_prefill_recipient_inbox", return_value=True):
            for _ in range(2):
                duties._prefill_live_inboxes(root, deadline_ns=time.monotonic_ns() + 10**10)
        popen.assert_not_called()
        run.assert_not_called()
        _seat_key, _raw, rows = session_resume._ledger("claude", SID)
        self.assertFalse([r for r in rows if r.get("event") == srr.EVENT])


class EntrySpawnTest(_Base):
    """The session-shell entry detaches the takeover before exec and never waits."""

    @classmethod
    def setUpClass(cls):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "shell_entry_route_resume", ROOT / "utilities/session-shell/entry.py")
        cls.entry = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.entry)

    def setUp(self):
        super().setUp()
        self.addCleanup(os.environ.pop, self.entry.ROUTE_RESUME_SPAWNED, None)

    def test_spawn_failure_is_swallowed_and_opens_normally(self):
        with mock.patch.object(srr, "spawn_from_entry", side_effect=RuntimeError("boom")):
            self.entry._spawn_route_resume("claude", ["--resume", SID])
        self.assertNotIn(self.entry.ROUTE_RESUME_SPAWNED, os.environ)

    def test_spawned_marker_blocks_the_reexec_second_spawn(self):
        with mock.patch.object(srr, "spawn_from_entry", return_value=True) as spawn:
            self.entry._spawn_route_resume("claude", ["--resume", SID])
            self.entry._spawn_route_resume("claude", ["--resume", SID])
        spawn.assert_called_once()
        self.assertEqual(os.environ[self.entry.ROUTE_RESUME_SPAWNED], "1")

    def test_entry_execs_the_native_cli_without_the_marker(self):
        seen = {}

        def fake_execvpe(executable, command, env):
            seen["env"] = dict(env)
            raise SystemExit(7)

        for failure in (False, True):
            seen.clear()
            os.environ.pop(self.entry.ROUTE_RESUME_SPAWNED, None)
            spawn = mock.Mock(side_effect=RuntimeError("boom") if failure else True)
            with mock.patch.object(srr, "spawn_from_entry", spawn), \
                 mock.patch.object(sys, "stdin", SimpleNamespace(isatty=lambda: False)), \
                 mock.patch.object(self.entry.os, "execvpe", fake_execvpe):
                with self.assertRaises(SystemExit) as raised:
                    self.entry.main(["claude", "/bin/true", "--resume", SID])
            self.assertEqual(raised.exception.code, 7)
            self.assertNotIn(self.entry.ROUTE_RESUME_SPAWNED, seen["env"])
            self.assertNotIn(self.entry.ROUTE_RESUME_SPAWNED, os.environ)


if __name__ == "__main__":
    unittest.main()
