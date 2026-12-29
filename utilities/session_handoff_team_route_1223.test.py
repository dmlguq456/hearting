#!/usr/bin/env python3
"""A handoff while a team route runs: the stages go on with their owner, and the old window closes at once.

A stage's registry row keeps the session it was launched for, also after its owner was handed on; the
retire reads whose work it is from the owner. Real ``handoff`` and ``handoff accept`` (and ``request
--route``), ledgers, registry and retire checks; the windows and the keys are the fixture's stand-ins.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import importlib.util
import io
import json
from pathlib import Path
import subprocess
from types import SimpleNamespace
import unittest
from unittest import mock

_SPEC = importlib.util.spec_from_file_location("team_route_same_seat_fixture",
                                               Path(__file__).with_name("session_handoff_same_seat_1222.test.py"))
same_seat = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = same_seat
_SPEC.loader.exec_module(same_seat)
base, routes, without_its_tests = same_seat.base, same_seat.routes, same_seat.without_its_tests
from dispatch_contract import process_start_ticks  # noqa: E402
from harness_capabilities import parent_completion  # noqa: E402
import peer_obligations  # noqa: E402


def worker(case):
    """A live process standing for a running worker, gone with its test: the columns its row names it by."""
    process = subprocess.Popen(["sleep", "600"])
    case.addCleanup(process.wait)
    case.addCleanup(process.kill)
    return {"pid": process.pid, "pid_start": process_start_ticks(process.pid),
            "pid_ns": os.readlink("/proc/self/ns/pid"), "pid_scope": "host-visible"}


def waits(session, harness, jobs):
    """What a retire of ``session``'s window waits on for its registered work: ``{attempt: reason}``."""
    work, state = peer_obligations.bound_work_for_pane("w1:p1", harness, session, jobs=jobs, retiring=True)
    return {row.attempt_id: row.reason for row in work} if state == "observed" else state


class HandedOn(without_its_tests(same_seat.OwnSeatBase)):
    harness = "claude"

    def team(self, name, *, parent="predecessor"):
        """A running team route as the runtime registers it: its owner (depth 1) and one stage (depth 2)."""
        doc = {"nodes": [{"id": "execute", "terminal": True}], "name": name}
        doc["route_hash"] = routes.route_hash(doc)
        doc["route_id"] = routes.route_id_from_hash(doc["route_hash"])
        path = self.tmp_root / f"{doc['route_id']}.json"
        path.write_text(json.dumps(doc))
        owner = {"attempt_id": f"att-{name}", "dispatch_depth": "1", "worker_type": "owner", "harness": self.harness,
                 "parent_sid": parent, "parent_harness": self.harness, "registered_worker": "1", "launch_started": "1",
                 "parent_completion_delivery": parent_completion(self.harness)["carrier"],
                 "workflow_completion": "runtime-v1", "owner_route_file": str(path),
                 "owner_route_id": doc["route_id"], "owner_route_hash": doc["route_hash"], **worker(self)}
        stage = {"attempt_id": f"att-{name}-execute", "dispatch_depth": "2", "worker_type": "stage",
                 "harness": self.harness, "parent_attempt_id": owner["attempt_id"], "parent_sid": parent,
                 "parent_harness": self.harness, "parent_completion_delivery": "parent-runtime-supervised",
                 "registered_worker": "1", "launch_started": "1", "route_file": str(path),
                 "route_id": doc["route_id"], "route_hash": doc["route_hash"], "route_node": "execute", **worker(self)}
        with self.jobs_path.open("a") as registry:
            for row in (owner, stage):
                registry.write("2026-12-23T00:00:00Z\trunning\t0\tjob\tlog\t"
                               + ",".join(f"{key}={value}" for key, value in row.items()) + "\n")
        return owner["attempt_id"], stage["attempt_id"]

    @contextlib.contextmanager
    def old_window(self):
        """w1:p1 as its retire looks at it: idle, an empty box, its own shell. The registered work is read for real."""
        s, sent = self.steward, []
        me = os.getpid()
        info = {"pane_id": "w1:p1", "shell_pid": me, "foreground_process_group_id": me, "foreground_processes": []}
        with mock.patch.object(s, "_retire_pane_info", return_value=info), \
             mock.patch.object(s, "_retire_subject_state", return_value="live"), \
             mock.patch.object(s, "_retire_seat", return_value=None), \
             mock.patch.object(s, "_read_screen", return_value=["an empty box"]), \
             mock.patch.object(s, "_native_trust_reason", return_value=None), \
             mock.patch.object(s, "_screen_ready", return_value=None), \
             mock.patch.object(s, "_tmux_input_refusal", return_value=None), \
             mock.patch.object(s, "_retire_input_arrived", return_value=""), \
             mock.patch.object(s, "_send_retire_keys",
                               side_effect=lambda *args: (sent.append(args[2]) or (1, "stopped-by-the-test", False))), \
             contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            yield sent

    def accepted(self):
        """The successor's own ``handoff accept``; its line answers from the retire's real checks."""
        row, = self._pending_handoffs()
        seat = self.tidy.session_seat(self.tidy._pane_seat_of("w1:p2"), self.harness, "successor")
        with self.old_window(), mock.patch.object(self.tidy, "resolve_caller",
                                                  return_value=(seat, self.harness, "successor")):
            code, lines, err = self._run(["handoff", "accept", row["ref"]])
        self.assertEqual(code, 0, (lines, err))
        return lines[-1], base.peer_message._read_pending(row["ref"])["acceptance"]["retire_id"]

    def look(self, duty_id):
        """The runner's next look at the booked retire: the keys it sent, and what it waits on."""
        with self.old_window() as sent:
            self.steward._resume_retire_obligation(self.store.get(duty_id), self.store)
        return sent, self.store.get(duty_id)["observation"].get("reason")

    def test_the_old_window_closes_while_the_stages_run_on(self):
        owner, stage = self.team("handed")
        before = self.jobs_path.read_bytes()
        self.assertEqual(waits("predecessor", self.harness, self.jobs_path),
                         {owner: "registered-process-live", stage: "registered-process-live"})
        self.assertEqual(self.hand_off(self.harness, self.harness)[0], 0)
        said, duty_id = self.accepted()
        self.assertEqual(said, "say=이 자리를 이어받았습니다. 앞 창은 곧 저절로 닫힙니다.")
        self.assertEqual(self.look(duty_id)[0], ["w1:p1"])
        self.assertEqual(waits("predecessor", self.harness, self.jobs_path), {})
        self.assertEqual(waits("successor", self.harness, self.jobs_path),
                         {owner: "registered-process-live", stage: "registered-process-live"},
                         "both are the new window's work, and it stays open for them")
        self.assertEqual(self.jobs_path.read_bytes(), before, "no row is rewritten")

    def test_a_team_route_that_was_not_handed_on_keeps_the_window_open(self):
        self.assertEqual(self.hand_off(self.harness, self.harness)[0], 0)
        _said, duty_id = self.accepted()
        owner, stage = self.team("kept")          # taken up after the acceptance: still this window's own
        self.assertEqual(self.look(duty_id), ([], "bound-registered-work-pending"))
        self.assertEqual(waits("predecessor", self.harness, self.jobs_path),
                         {owner: "registered-process-live", stage: "registered-process-live"})


class RouteGoesOn(without_its_tests(routes.Cases)):

    def test_the_completion_reaches_the_successor_once_and_the_old_window_is_not_asked(self):
        A, B, h = routes.A, routes.B, self.harness
        meta = self.team("live")
        routes.handover.record_retire_handover(A, h, B, h, jobs=self.jobs,
                                               successor_seat=routes.st._pane_seat_of("w1:pB"))
        self.liveness[A] = lambda: self.fail("the closed window was looked for")
        self.finish("att-live-execute")           # the stage's end is its owner's to read
        self.assertEqual((self.sweep(A), self.sweep(B)), ([], []))
        self.ends(meta)
        self.assertEqual((self.sweep(B), self.sweep(B), self.sweep(A)), (["att-live"], [], []))

    def test_a_team_route_given_by_request_leaves_with_its_stages(self):
        A, B, h = routes.A, routes.B, self.harness
        self.team("given", **worker(self))
        self.team("kept", **worker(self))
        with mock.patch("dispatch_contract.observed_attempt_liveness",
                        side_effect=lambda status, _meta: SimpleNamespace(
                            process_state="live" if status == "running" else "quiescent")):
            both = {f"att-{name}{leg}": "registered-process-live" for name in ("given", "kept") for leg in ("", "-execute")}
            self.assertEqual(waits(A, h, self.jobs), both)
            self.assertEqual(self.hand(B, "rt-given")[0], 0)
            self.assertEqual(waits(A, h, self.jobs), {k: v for k, v in both.items() if "kept" in k})


for _harness in ("claude", "codex", "opencode"):
    for _case, _bases in ((HandedOn, (HandedOn,)), (RouteGoesOn, (RouteGoesOn, unittest.TestCase))):
        _name = f"{_case.__name__}{_harness.title()}Test"
        globals()[_name] = type(_name, _bases, {"harness": _harness})
del HandedOn, RouteGoesOn, _case, _bases       # only the per-harness classes run


if __name__ == "__main__":
    unittest.main()
