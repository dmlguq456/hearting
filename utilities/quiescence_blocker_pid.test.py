#!/usr/bin/env python3
"""A wait on a process that cannot be read names it: `blocker_pid=<pid>` (2026-12-02).

A same-UID process whose environment cannot be read, born after the attempt and not placed
outside it by any rule, holds the attempt's quiescence at `attempt-descendant-unverifiable`.
The verdict and every reason a reader matches stay as they were; the pid the verdict already
saw rides beside them (`blocker`, never the attempt's own `pid`) and is drawn only where a
person reads the wait: the readiness verdict, the next start's gate detail and receipt, the
replacement refusal, and the supervision notice. Two or more read as the first and `+N`.
The notice names them only when every attempt it watches is settling, each pid once, and
says to look only (2026-12-02 review).

Real `/proc` scans over real fixture processes; only the environment read of the blocking
processes is refused, as the kernel does for a non-dumpable process. A refusal the host
itself makes for any other process is held out of every scan, so a real unreadable process
on the test machine never changes what these scenes read.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import errno
import hashlib
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "tools"))
from fixture_processes import unique_attempt_id  # noqa: E402
import dispatch_contract as D  # noqa: E402
import dispatch_replacement as REPLACEMENT  # noqa: E402
import dispatch_supervision as SUPERVISION  # noqa: E402
import route_authority as AUTHORITY  # noqa: E402
from split_module_fixture import patch_split  # noqa: E402

CURRENT = {"attempt_schema_version": "2", "dispatch_depth": "2", "transport": "headless",
           "execution_surface": "registered-headless", "registered_worker": "1",
           "fallback_hop": "same-harness-headless"}
REASON = "attempt-descendant-unverifiable"
SENTENCE = "The wait is on a process whose environment cannot be read: "
LOOK_ONLY = " (possibly another task's process; look only, do not signal it). "


def row(metadata, status="done"):
    pipe = ",".join(f"{key}={value}" for key, value in {**CURRENT, **metadata}.items())
    return f"2026-12-02T00:00:00Z\t{status}\t/r\t/w\tplan\t{pipe}"


class BlockerPidTest(unittest.TestCase):

    def setUp(self):
        # Only the processes this test starts may be refused: a refusal the host makes for
        # any other process during the test window reads as excluded, never as a blocker.
        self.own = set()
        real = D._tag_access_observation
        held = patch_split(D, "_tag_access_observation", side_effect=lambda entry, start="": (
            real(entry, start) if entry.name.isdigit() and int(entry.name) in self.own else ("", "")))
        held.start()
        self.addCleanup(held.stop)
        self.aid, self.plain = self.identity()
        # Unrelated processes born after the attempt: what an unreadable stranger looks like.
        self.late = [self.spawn(), self.spawn()]
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.jobs = self.base / "jobs.log"
        self.row = row({**self.plain, "route_id": "rt-blocker-pid", "route_node": "plan",
                        "note": "completed-marker"})
        self.jobs.write_text(self.row + "\n", encoding="utf-8")
        self.route = {"route_id": "rt-blocker-pid"}
        self.node = {"id": "plan", "kind": "pipeline-stage"}
        self.marker = {"attempt_id": self.aid, "registered_worker": True}

    def identity(self, name="att-blocker-pid"):
        """A detached attempt that already ended: (attempt id, its registry launch identity)."""
        attempt = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
        aid = unique_attempt_id(name)
        plain = dict(D.process_launch_identity(attempt.pid), pgid=str(attempt.pid),
                     attempt_id=aid, launch_lifecycle="detached")
        attempt.terminate()
        attempt.wait(timeout=5)
        return aid, plain

    def spawn(self):
        proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        self.own.add(proc.pid)
        self.addCleanup(proc.wait, 5)
        self.addCleanup(proc.terminate)
        return proc

    def denied(self, procs, error=errno.EACCES):
        """The environment of `procs` cannot be read (EACCES, as for a non-dumpable process)."""
        real = Path.read_bytes
        targets = {f"/proc/{proc.pid}/environ" for proc in procs}

        def read_bytes(path):
            if str(path) in targets:
                raise PermissionError(error, "denied") if error in {errno.EACCES, errno.EPERM} else OSError(error, "io")
            return real(path)
        return mock.patch.object(Path, "read_bytes", read_bytes)

    def readiness(self):
        return D.completion_attempt_readiness(self.route, self.node, self.marker, self.jobs,
                                              registry_lines=[self.row])

    def start_refusal(self, readiness):
        """The next stage's start: the shared gate's refusal as the receipt prints it."""
        route = {"dispatch_contract_version": 3, "route_id": "rt-blocker-gate01",
                 "route_hash": "sha256:" + "9" * 64, "registry_digest": "sha256:" + "a" * 64,
                 "nodes": [{"id": "plan", "depends_on": [], "kind": "pipeline-stage",
                            "completion_gate": "code-plan", "dispatch_depth": 2},
                           {"id": "execute", "depends_on": ["plan"], "kind": "pipeline-stage",
                            "completion_gate": "code-execute", "dispatch_depth": 2}]}
        path = self.base / "route.json"
        path.write_text(json.dumps(route), encoding="utf-8")
        markers = self.base / ".dispatch" / "completion" / route["route_id"]
        markers.mkdir(parents=True, exist_ok=True)
        (markers / "plan.json").write_text(json.dumps(self.marker), encoding="utf-8")
        args = SimpleNamespace(route_file=str(path), route_node="execute", attempt_id="att-execute-new",
                               action="start")
        with patch_split(D, "completion_marker_is_current", return_value=True), \
             patch_split(D, "completion_attempt_readiness", return_value=readiness), \
             patch_split(D, "_sibling_attempt_gate"):
            return AUTHORITY.completion_gate(args, "start", self.base, self.jobs, gate=D.completion_marker_gate)

    def replacement_refusal(self, verdict):
        error = REPLACEMENT._process_error(verdict, {"attempt_id": self.aid})
        decision = AUTHORITY.decide_continuation(action="replacement", status="done",
                                                 metadata={"attempt_id": self.aid}, facts={"process": verdict})
        return error.reason, error.detail, decision.reason, decision.detail

    def owner(self, plain=None, failure_class="pass", note="completed-supervisor"):
        """An attempt (this one by default) as an owner whose supervisor exited (`dispatch_supervision`)."""
        return {**(plain or self.plain), "route_id": "rt-blocker-pid", "route_node": "_owner",
                "worker_type": "owner", "harness": "claude", "workflow_completion": "runtime-v1",
                "failure_class": failure_class, "note": note, "parent_sid": "parent", "parent_attempt_id": "-"}

    def notice(self, *attempts):
        """The parent's supervision notice once a PASS owner's settlement passed its ceiling.

        `attempts` are the watched attempts' registry metadata (the receipt sorts their ids);
        this PASS owner alone by default."""
        attempts = attempts or (self.owner(),)
        notice_jobs = self.base / "notice-jobs.log"
        notice_jobs.write_text("".join(row(meta) + "\n" for meta in attempts), encoding="utf-8")
        receipt = {"schema_version": 1, "kind": SUPERVISION.KIND, "state": "attention",
                   "owner_attempt_id": self.aid, "monitored_attempt_ids": sorted(meta["attempt_id"] for meta in attempts),
                   "recipient_thread_id": "parent", "sealed_batch_id": "", "job_registry": str(notice_jobs),
                   "reason": "supervisor-exited", "obligation_revision": "",
                   "responsible": "supervision-controller", "required_action": "inspect-recovery",
                   "pending_delivery_id": "delivery-x"}
        with mock.patch("codex_dispatch_terminal.terminal_envelope_observed", return_value=False):
            return SUPERVISION.render_text(receipt)

    # -- scene 1: one unreadable unrelated process -------------------------------------------
    def test_one_unreadable_process_is_named_wherever_the_wait_is_read(self):
        blocker = self.late[0]
        word = f"blocker_pid={blocker.pid}"
        with self.denied([blocker]):
            verdict = D.attempt_process_quiescence(self.plain, terminal_receipt=True)
            with D.process_table_scan_scope():   # the batch observer's pass
                batch = D.attempt_process_quiescence(self.plain, terminal_receipt=True)
            readiness = self.readiness()
            reason, code, fields = self.start_refusal(readiness)
            replacement = self.replacement_refusal(verdict)
            text = self.notice()
        # What a person reads first: the next start's receipt detail names the process.
        self.assertEqual((reason, code), ("predecessor-process-unverifiable", 78))
        self.assertEqual(fields["detail"], f"plan:{self.aid}:{REASON}:{word}")
        self.assertEqual(replacement, ("replacement-process-unverifiable", f"{REASON}:{word}",
                                       "replacement-process-unverifiable", f"{REASON}:{word}"))
        self.assertIn(f"{SENTENCE}{word}{LOOK_ONLY}", text)
        self.assertTrue(text.startswith(SUPERVISION.NEEDS_ATTENTION_HEAD), text)
        # The verdicts carry it beside their reason, never in the attempt's own pid slot.
        self.assertEqual((verdict.state, verdict.reason, verdict.pid, getattr(verdict, "blocker", None)),
                         ("unverifiable", REASON, None, word))
        self.assertEqual(getattr(batch, "blocker", None), word)
        self.assertEqual((readiness.state, readiness.reason, readiness.attempt_id, getattr(readiness, "blocker", None)),
                         ("unverifiable", REASON, self.aid, word))

    # -- scene 2: two or more: the first seen and how many more ------------------------------
    def test_more_than_one_reads_as_the_first_and_a_count(self):
        word = f"blocker_pid={min(proc.pid for proc in self.late)}+1"
        with self.denied(self.late):
            verdict = D.attempt_process_quiescence(self.plain, terminal_receipt=True)
            with D.process_table_scan_scope():
                batch = D.attempt_process_quiescence(self.plain, terminal_receipt=True)
            readiness = self.readiness()
            detail = self.start_refusal(readiness)[2]["detail"]
            replacement = self.replacement_refusal(verdict)[1]
        self.assertEqual(detail, f"plan:{self.aid}:{REASON}:{word}")
        self.assertEqual(replacement, f"{REASON}:{word}")
        self.assertEqual([getattr(item, "blocker", None) for item in (verdict, batch, readiness)], [word] * 3)

    # -- scene 3: nothing blocks, or the wait has another cause: today's text to the letter ----
    def test_another_cause_keeps_todays_text(self):
        with self.denied([self.late[0]], errno.EIO):   # an incomplete walk, not a denied environment
            verdict = D.attempt_process_quiescence(self.plain, terminal_receipt=True)
            self.assertEqual((verdict.state, verdict.reason, getattr(verdict, "blocker", "")), ("unverifiable", REASON, ""))
            readiness = self.readiness()
            self.assertEqual(getattr(readiness, "blocker", ""), "")
            self.assertEqual(self.start_refusal(readiness)[2]["detail"], f"plan:{self.aid}:{REASON}")
            self.assertEqual(self.replacement_refusal(verdict),
                             ("replacement-process-unverifiable", REASON, "replacement-process-unverifiable", REASON))
            text = self.notice()
            self.assertNotIn("blocker_pid", text)
            self.assertNotIn("The wait is on a process", text)
        # Nothing unreadable: the attempt is quiescent and the start proceeds past it.
        self.assertEqual(D.attempt_process_quiescence(self.plain, terminal_receipt=True).state, "quiescent")
        self.assertEqual(self.readiness().state, "ready")
        # The attempt's own group still alive, and a missing result marker, keep their words.
        live = D.AttemptReadiness("draining", "local-process-group-live", self.aid)
        reason, code, fields = self.start_refusal(live)
        self.assertEqual((reason, code, fields["detail"]),
                         ("predecessor-process-draining", 78, f"plan:{self.aid}:local-process-group-live"))
        (self.base / ".dispatch" / "completion" / "rt-blocker-gate01" / "plan.json").unlink()
        with patch_split(D, "completion_marker_is_current", return_value=False):
            with self.assertRaises(D.DispatchContractError) as caught:
                D.completion_marker_gate(str(self.base / "route.json"), "execute", "start", self.base, self.jobs,
                                         registry_lines=[], attempt_id="att-execute-new")
        self.assertEqual((caught.exception.reason, caught.exception.detail), ("completion-marker-missing", "plan"))

    # -- scene 4: verdicts, exit codes, registry bytes and seals are today's -----------------
    def test_the_verdict_codes_and_records_do_not_change(self):
        before = hashlib.sha256(self.jobs.read_bytes()).hexdigest()
        with self.denied(self.late):
            verdict = D.attempt_process_quiescence(self.plain, terminal_receipt=True)
            readiness = self.readiness()
            reason, code, _fields = self.start_refusal(readiness)
            owner = D.parse_registry_metadata(row(self.owner()).split("\t")[5])
            with mock.patch("codex_dispatch_terminal.terminal_envelope_observed", return_value=False):
                settle = SUPERVISION._settling_action("done", owner)
        # Whatever rides beside the verdict is outside what a reader compares or keys on.
        self.assertEqual(verdict, D.ProcessQuiescence("unverifiable", REASON))
        self.assertEqual(hash(verdict), hash(D.ProcessQuiescence("unverifiable", REASON)))
        self.assertEqual(readiness, D.AttemptReadiness("unverifiable", REASON, self.aid))
        self.assertIn(verdict.reason, SUPERVISION.SETTLING_PROCESS_REASONS)
        self.assertEqual((reason, code), ("predecessor-process-unverifiable", 78))
        self.assertIn(reason, D.PRELAUNCH_PROCESS_BLOCK_REASONS)
        self.assertEqual(settle, SUPERVISION.SETTLING_PROOF)   # the notice's timing judgment
        self.assertEqual(hashlib.sha256(self.jobs.read_bytes()).hexdigest(), before)   # nothing written

    # -- notice scene 1: another cause beside a settling attempt keeps today's text -----------
    def test_a_notice_with_another_cause_keeps_todays_text_in_either_order(self):
        settling = self.owner()   # PASS, its settlement held by the unreadable process below
        # The failed attempt's id sorts before, then after, this one's (`att-blocker-pid-…`).
        failed = [unique_attempt_id(prefix) for prefix in ("att-blocker-a", "att-blocker-z")]
        self.assertEqual(sorted([*failed, self.aid]), [failed[0], self.aid, failed[1]])
        others = [self.owner({**self.plain, "attempt_id": aid}, failure_class="runtime", note="dead-exact-pid")
                  for aid in failed]
        today = [self.notice(settling, other) for other in others]   # nothing unreadable: no sentence
        with self.denied([self.late[0]]):
            texts = [self.notice(settling, other) for other in others]
            with mock.patch("codex_dispatch_terminal.terminal_envelope_observed", return_value=False):
                held = SUPERVISION._settling_action("done", D.parse_registry_metadata(row(settling).split("\t")[5]))
        self.assertEqual(held, SUPERVISION.SETTLING_PROOF)   # the PASS attempt is held by that process
        self.assertEqual(texts, today)
        for text in texts:
            self.assertTrue(text.startswith(SUPERVISION.NEEDS_ATTENTION_HEAD), text)
            self.assertNotIn("blocker_pid", text)
            self.assertNotIn(SENTENCE, text)

    # -- notice scenes 2 and 3: every attempt settling names the process once, to look at only --
    def test_two_attempts_on_one_process_name_it_once_to_look_at_only(self):
        second, plain = self.identity("att-blocker-second")
        blocker = self.spawn()   # born after both attempts, so no rule places it outside either
        word = f"blocker_pid={blocker.pid}"
        with self.denied([blocker]):
            text = self.notice(self.owner(), self.owner(plain))
        self.assertTrue(text.startswith(SUPERVISION.NEEDS_ATTENTION_HEAD), text)
        self.assertIn(f"reason=supervisor-exited owner={self.aid}. {SENTENCE}{word}{LOOK_ONLY}", text)
        self.assertEqual(text.count("blocker_pid="), 1)
        self.assertIn(second, text)   # both attempts are still the ones to inspect


if __name__ == "__main__":
    unittest.main()
