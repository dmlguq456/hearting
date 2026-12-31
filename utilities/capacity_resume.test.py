#!/usr/bin/env python3
"""One `start` resumes an owner that stopped at a usage limit (no model calls).

`work_start.start_work` and the real `dispatch_replacement.advance/claim/admission`
run end to end. Only the route file, the reuse snapshot and process probes are
replaced, and the launcher is a function that registers the replacement row the way
the adapter does (through `replacement_row`, so admission is the production one).
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
from datetime import datetime, timezone
from itertools import product
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest import mock
from types import SimpleNamespace

import capacity_auto_resume as CA
import dispatch_contract as D
import dispatch_replacement as R
import work_start as W
from dispatch_completion_join import CurrentDeliveryState
from split_module_fixture import patch_split
os.environ.setdefault("HEARTING_CAPACITY_PROBE_CLI", os.devnull)  # never ask a real Claude login

ARM = CA.arm  # setUp replaces it; the answer-kept tests below arm for real
REAL_QUIESCENCE = D.attempt_process_quiescence
LIMITED = "resets 2099-01-01 00:00 (UTC)"
FREE = "resets 2020-01-01 00:00 (UTC)"


class CapacityResumeTest(unittest.TestCase):
    def test_resumed_completion_keeps_the_report_before_the_notice_limit(self):
        import session_notice as notice
        import work_intent
        report = self.root / "작업 결과.md"
        report.write_text("# Result\n")
        for lang in ("ko", "en"):
            with self.subTest(lang=lang), mock.patch("session_identity.identity", return_value=SimpleNamespace(
                    known=True, session_id="session", harness="claude")), mock.patch.object(notice, "_retain") as retain:
                summary = work_intent.completion_summary(self.route, report,
                    t=work_intent._ui_text().translator(lang), seen="x" * notice.MAX_TEXT)
                self.assertNotIn(str(report), summary[:notice.MAX_TEXT])
                CA._notify({"route_id": "rt-cap", "retry_at": lang, "jobs": str(self.jobs)},
                           {"state": "completed", "unit_attempt_id": "att-resumed", "summary": summary})
                shown = retain.call_args.args[-1]["receipt"]["text"]
                self.assertIn(str(report), shown)
                self.assertLess(shown.index(str(report)), shown.index("xxx"))

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.jobs = self.root / "jobs.log"
        self.jobs.touch()
        self.route = {"route_id": "rt-cap", "route_hash": "sha256:cap", "slug": "task",
                      "artifact_root": str(self.root / "artifacts"), "cwd": str(self.root),
                      "capability": "autopilot-code", "effective_intensity": "standard", "owner_model_profile": "deep",
                      "work_request": {"text": "the raw task", "owner_harness": "claude"}, "nodes": []}
        self.path = self.root / "route.json"
        self.path.write_text(json.dumps(self.route))
        self.calls = []
        self.launch_error = None
        self.ready = False
        self.statuses = {}
        self.launch_home = None
        self.reuse_snapshot = R._reuse_snapshot
        for patcher in (
                mock.patch.object(W, "default_parent_session_id", return_value="parent"),
                # These fixtures drive start synchronously; a pause must not leave a detached timer.
                mock.patch("capacity_auto_resume.arm", return_value=None),
                mock.patch.object(W, "join_selected_attempts", side_effect=self.observe),
                mock.patch.object(W, "current_delivery_state", side_effect=self.delivery),
                mock.patch.object(R, "_route", return_value=(self.path, self.route)),
                mock.patch.object(R, "_logical_key", side_effect=lambda r, m: {
                    "root_route_id": "rt-root", "node": "__owner__" if m.get("worker_type") == "owner" else m["route_node"]}),
                mock.patch.object(R, "_reuse_snapshot", return_value={
                    "completed": [], "cycle_id": "cyc", "producer_id": "prod", "gates": []}),
                patch_split(D, "attempt_process_quiescence", side_effect=self.quiescence),
                mock.patch.object(D, "resolve_attempt_cleanup", side_effect=self.cleanup),
                mock.patch("artifact_producer.prepare_route_artifact_env", return_value={})):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.quiet = {}
        self.cleaned = []
        self.cleanup_settles = True
        self.owner = self.seed_owner("att-owner", note="dead-capacity", failure_class="capacity",
                                     result=LIMITED)

    # -- fixtures ------------------------------------------------------------------
    def observe(self, **kw):
        return {"state": "ready" if self.ready else "timeout", "children": []}

    def delivery(self, jobs, aid, **kw):
        fields = dict(marker={"artifact": "/exact/report.md"}, marker_digest="sha256:marker",
                      row_revision="1", row_digest="sha256:row", status="done", verdict="PASS",
                      quiescent=True, owned_children=0, advanced=False, completion_proven=True)
        fields.update(self.statuses.get(aid, {}))
        return CurrentDeliveryState(**fields)

    def quiescence(self, meta, terminal_receipt=False):
        row = self.rows().get(meta.get("attempt_id"))
        # The mocked launcher registers a running process without spawning it.
        default = ("live", "mock-owner-running", 12) if (
            row and row[0][1] in {"open", "running"} and meta.get("launch_claimed") == "1"
        ) else ("quiescent", "process-absent", None)
        state = self.quiet.get(meta.get("attempt_id"), default)
        return SimpleNamespace(state=state[0], reason=state[1], pid=state[2])

    def cleanup(self, jobs, aid, apply=False):
        self.cleaned.append((aid, apply))
        if self.cleanup_settles:
            self.quiet[aid] = ("quiescent", "cleanup-proven", None)
        return {"attempt_id": aid, "settled": self.cleanup_settles}

    def write(self, meta, status="done", stamp=None, append=True):
        stamp = stamp or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        line = (stamp + "\t" + status + "\t" + str(self.root) + "\t" + str(self.root) + "\ttask\t"
                + ",".join(k + "=" + v for k, v in meta.items()) + "\n")
        with self.jobs.open("a" if append else "w") as f:
            f.write(line)

    def rows(self):
        return R._rows(self.jobs.read_text().splitlines())

    def set_status(self, aid, status, **changes):
        lines = []
        for line in self.jobs.read_text().splitlines():
            fields = line.split("\t")
            if len(fields) == 6 and D.row_has_attempt(fields[5], aid):
                fields[1] = status
                if changes:
                    meta = {**D.parse_registry_metadata(fields[5]), **changes}
                    fields[5] = ",".join(k + "=" + v for k, v in meta.items())
                line = "\t".join(fields)
            lines.append(line)
        self.jobs.write_text("\n".join(lines) + "\n")

    def seed_owner(self, aid, *, note, failure_class, result=None, harness="claude", **extra):
        log = self.root / (aid + ".log")
        log.write_text("")  # a silent death left no result to settle
        if result is not None:
            log.write_text(json.dumps({"type": "result", "is_error": True, "api_error_status": 429,
                "session_id": "s", "result": "You've hit your session limit · " + result}) + "\n")
        meta = {"attempt_schema_version": "2", "dispatch_depth": "1", "transport": "headless",
                "execution_surface": "registered-headless", "registered_worker": "1",
                "fallback_hop": "same-harness-headless", "attempt_id": aid, "route_id": self.route["route_id"],
                "route_hash": self.route["route_hash"], "route_node": "owner", "worker_type": "owner",
                "parent_sid": "parent", "harness": harness, "model_profile": "deep", "note": note, "failure_class": failure_class,
                "launch_outcome": "never-launched", "log_file": str(log), "artifact_root": str(self.root / "artifacts"),
                "launch_started": "1", "parent_completion_delivery": "codex-native-queue", **extra}
        args = SimpleNamespace(attempt_id=aid, jobs_path=self.jobs, worktree=str(self.root),
                               route_id=meta["route_id"], route_node=meta["route_node"], model_profile="deep",
                               replacement_input_argv=["--start", "--attempt-id", aid, "--prompt-text", "the raw task"])
        if harness == "opencode":
            args.opencode_config_content = json.dumps({
                "permissions": [{"action": "read", "resource": "*", "effect": "allow"}],
                "agents": {},
            })
        meta.update(D.parse_registry_metadata(R.seal_launch_input(args, harness, "the raw task")))
        self.write(meta, stamp=datetime.fromtimestamp(time.time() - 3600, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"))
        return meta

    def reseed(self, **kw):
        """Replace the default capacity owner with another terminal owner."""
        import shutil
        self.jobs.write_text("")
        self.quiet, self.cleaned = {}, []
        shutil.rmtree(R._directory(self.jobs), ignore_errors=True)
        self.owner = self.seed_owner("att-owner", **kw)

    def seal_under(self, home):
        """Re-seal the source owner's input as an older installed release."""
        (R._directory(self.jobs) / "inputs" / "att-owner.json").unlink()
        with patch_split(R, "ROOT", home):
            args = SimpleNamespace(attempt_id="att-owner", jobs_path=self.jobs, worktree=str(self.root),
                                   route_id="rt-cap", route_node="owner", model="old-model", model_profile="deep",
                                   replacement_input_argv=["--start", "--attempt-id", "att-owner", "--prompt-text", "the raw task"])
            fragment = R.seal_launch_input(args, "claude", "the raw task")
        self.set_status("att-owner", "done", **D.parse_registry_metadata(fragment))

    def launcher(self, command, **kwargs):
        """Register the replacement row like the adapter: real sealing and real admission."""
        self.calls.append(command)
        if self.launch_error:
            return subprocess.CompletedProcess(command, 1, "", self.launch_error)
        argv = command[2:]

        def value(flag):
            return argv[argv.index(flag) + 1]
        aid, prior = value("--attempt-id"), value("--automatic-retry-of")
        source = self.rows()[prior][1]
        task = Path(value("--prompt-file")).read_text()
        unit = source.get("capability") == "unit"
        candidate_harness = getattr(self, "target_harness", None) or source["harness"]
        raw_argv = list(argv)
        if unit:
            index = raw_argv.index("--route-evidence")
            del raw_argv[index:index + 2]  # the selector consumes this before invoking the adapter
        args = SimpleNamespace(attempt_id=aid, jobs_path=self.jobs, worktree=value("--worktree"),
                               route_id=source["route_id"], route_node=source["route_node"], replacement_input_argv=raw_argv,
                               **{"model_profile": source["model_profile"], **(self.candidate_args or {})})
        if candidate_harness == "opencode" and not hasattr(args, "opencode_config_content"):
            args.opencode_config_content = json.dumps({
                "permissions": [{"action": "read", "resource": "*", "effect": "allow"}],
                "agents": {},
            })
        meta = {k: v for k, v in source.items() if k not in {
            "note", "failure_class", "launch_outcome", "replacement_input_digest", "replacement_family_id",
            "replacement_attempt_id", "replacement_claim_digest", "replacement_original_attempt_id",
            "replacement_ordinal", "automatic_retry_of", "log_file", "cleanup_receipt_digest"}}
        meta.update(attempt_id=aid, automatic_retry_of=prior, launch_claimed="1", log_file=str(self.root / (aid + ".log")))
        if getattr(self, "target_harness", None):
            meta.update(harness=candidate_harness)   # the selector placed the successor on another harness
        if unit:
            meta.update(harness=candidate_harness, continues_attempt_id=prior, turn=value("--turn"))
        meta.update(D.parse_registry_metadata(R.seal_launch_input(args, candidate_harness, task)))
        stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        row = (stamp + "\topen\t12\tparent\ttask\t" + ",".join(k + "=" + v for k, v in meta.items()))
        with R._locked(self.jobs) as lines:
            row, _ = R.replacement_row(self.jobs, lines, row)
            with self.jobs.open("a") as f:
                f.write(row + "\n")
        return subprocess.CompletedProcess(command, 0, "registered=1 started=1 child_spawned=1\n", "")

    candidate_args = None

    def start(self, *, run=None, **kw):
        return W.start_work(self.route, self.path, self.jobs, run=run or self.launcher, **kw)

    def claims(self):
        return sorted((R._directory(self.jobs) / "claims").glob("*.json")) if (R._directory(self.jobs) / "claims").exists() else []

    def set_limit(self, aid, text):
        (self.root / (aid + ".log")).write_text(json.dumps({"type": "result", "is_error": True,
            "api_error_status": 429, "session_id": "s", "result": "You've hit your session limit · " + text}) + "\n")

    def replacement_id(self, original="att-owner"):
        return next(a for a, (_, m) in self.rows().items() if m.get("automatic_retry_of") == original)

    # -- 1: usage limit pauses; one start after it lifts resumes to completion -------
    def test_capacity_dead_owner_waits_during_limit_then_one_start_resumes_to_completion(self):
        # A current explicit pin holds at that harness's real limit. Unpinned
        # replacements use ordinary selection instead of waiting on the old one.
        self.route["selection_pins"] = {"owner": {"harness": "claude"}}
        for _ in range(2):
            result = self.start()
            self.assertEqual(result["state"], "waiting-capacity", result)
            self.assertEqual(result["required_action"], "resume-after-capacity")
            self.assertEqual(result["reason"], "owner-capacity-wait")
            self.assertTrue(result["retry_at"].startswith("2099-01-01"), result)
            self.assertNotIn("parent_next", result)
            self.assertIn("usage gate reports capacity again", result["next_step"])
        self.assertEqual((self.calls, self.claims()), ([], []))
        self.assertFalse((R._directory(self.jobs) / "by-source").exists())
        self.set_limit("att-owner", FREE)
        result = self.start()
        self.assertEqual(result["state"], "running", result)
        self.assertEqual(len(self.calls), 1)
        replacement = self.replacement_id()
        self.assertEqual(self.rows()[replacement][1]["automatic_retry_of"], "att-owner")
        self.set_status(replacement, "done", note="completed", failure_class="pass", verdict="PASS")
        self.ready = True
        with mock.patch("dispatch_terminal_commit.owner_workflow_gaps", return_value={}):
            result = self.start()
        self.assertEqual(result["state"], "completed", result)
        self.start()
        self.assertEqual(len(self.calls), 1)

    def test_an_unpinned_limited_owner_reaches_the_ordinary_owner_selector(self):
        result = self.start()
        self.assertEqual(result["state"], "running", result)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][1], str(R.ROOT / "utilities/dispatch-owner.py"))
        self.assertNotIn("--adapter", self.calls[0])

    def test_codex_pin_waits_for_usable_credits_then_launches_one_successor(self):
        if str(R.ROOT / "tools") not in sys.path:
            sys.path.insert(0, str(R.ROOT / "tools"))
        from fleet.collectors import usage_cache
        # This fixture drives start synchronously; do not leave a detached timer.
        with mock.patch.dict(os.environ, {
                "FLEET_USAGE_STATE_DIR": str(self.root / "usage"),
                "HARNESS_CAPACITY_SCORES": "", "CODEX_HOME": str(self.root / "codex")}), \
                mock.patch("capacity_auto_resume.arm", return_value=None):
            self.reseed(note="dead-capacity", failure_class="capacity", harness="codex")
            self.route["selection_pins"] = {"owner": {"harness": "codex"}}
            self.route["work_request"]["owner_harness"] = "codex"
            reset = int(time.time()) + 86400
            windows = {"windows": [["7d", 100, reset]]}
            for metadata in ({"credits": {"has_credits": False, "unlimited": False}},
                             {"credits": {"has_credits": True}, "spend_control_reached": True}):
                self.assertTrue(usage_cache.record("codex", {**windows, **metadata}))
                waiting = self.start()
                self.assertEqual(waiting["state"], "waiting-capacity", waiting)
                self.assertEqual(waiting["reason"], "owner-capacity-wait")
                self.assertEqual((self.calls, self.claims()), ([], []))
            self.assertTrue(usage_cache.record("codex", {**windows,
                "credits": {"has_credits": True, "unlimited": False, "balance": "56446.1701575000"},
                "spend_control_reached": None}))
            result = self.start()
            self.assertEqual(result["state"], "running", result)
            self.assertEqual(len(self.calls), 1)
            self.assertEqual(len(self.claims()), 1)
            successor = self.replacement_id()
            self.assertEqual(self.rows()[successor][1]["harness"], "codex")
            self.start()
            self.assertEqual(self.replacement_id(), successor)
            self.assertEqual((len(self.calls), len(self.claims())), (1, 1))

    # -- 2: a cleanup-pending child is settled by start, not by hand ------------------
    def _owner_with_child(self, child_state=("unverifiable", "post-exit-receipt-incomplete", None)):
        self.reseed(note="dead-exact-pid", failure_class="contract")
        child = {**self.owner, "attempt_id": "att-child", "parent_attempt_id": "att-owner",
                 "worker_type": "stage", "dispatch_depth": "2", "route_node": "execute",
                 "note": "dead-exact-pid", "failure_class": "contract"}
        child.pop("replacement_input_digest")
        self.write(child)
        self.quiet["att-child"] = child_state

    def test_owner_with_cleanup_pending_child_is_replaced_by_one_start(self):
        self._owner_with_child()
        result = self.start()
        self.assertEqual(result["state"], "running", result)
        self.assertEqual(self.cleaned, [("att-child", True)])
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.rows()[self.replacement_id()][1]["automatic_retry_of"], "att-owner")

    def test_unproven_child_cleanup_still_blocks_the_replacement(self):
        self._owner_with_child()
        self.cleanup_settles = False
        self.ready = True
        result = self.start()
        self.assertEqual(result["reason"], "replacement-owner-child-unsettled", result)
        self.assertEqual((self.cleaned, self.calls, self.claims()), ([("att-child", True)], [], []))

    def test_a_proven_dead_open_child_is_settled_by_one_start(self):
        # The reboot shape: the owner's stage child row is still open, but the
        # process proof already shows it dead (host-reboot). One start closes it
        # through the exact-dead reconcile and launches the replacement; a
        # second start closes and launches nothing again.
        self.reseed(note="dead-exact-pid", failure_class="contract")
        child = {**self.owner, "attempt_id": "att-child", "parent_attempt_id": "att-owner",
                 "worker_type": "stage", "dispatch_depth": "2", "route_node": "execute",
                 "note": "dead-exact-pid", "failure_class": "contract"}
        child.pop("replacement_input_digest")
        self.write(child, status="open")
        self.quiet["att-child"] = ("quiescent", "host-reboot", None)
        settled = []

        def reconcile(jobs, row):
            settled.append(row.attempt_id)
            self.set_status("att-child", "done")
            return {"attempt_id": row.attempt_id, "closed": True, "reason": "host-reboot"}

        with mock.patch("dispatch_completion_join.exact_attempt_row",
                        side_effect=lambda jobs, attempt: SimpleNamespace(attempt_id=attempt)), \
             mock.patch("dispatch_completion_join.reconcile_exact_dead_attempt", side_effect=reconcile):
            result = self.start()
            self.assertEqual(result["state"], "running", result)
            self.assertEqual(settled, ["att-child"])
            self.assertEqual(self.cleaned, [("att-child", True)])
            self.assertEqual(len(self.calls), 1)
            again = self.start()
            self.assertEqual(again["state"], "running", again)
            self.assertEqual((settled, len(self.calls)), (["att-child"], 1))

    def test_a_runtime_dead_owner_with_an_unsettled_child_shows_the_refusal_not_owner_failed(self):
        # The runtime ended under this owner (no FAIL/BLOCKED verdict of its
        # own) and its child is still unsettled: the start must name the
        # replacement refusal, not tell the person the owner ended FAIL.
        self._provider_error_owner()
        self.set_status("att-owner", "done", supervisor_lease="flock-v1",
                        supervisor_lease_file="/unused")
        child = {**self.owner, "attempt_id": "att-child", "parent_attempt_id": "att-owner",
                 "worker_type": "stage", "dispatch_depth": "2", "route_node": "execute",
                 "note": "dead-exact-pid", "failure_class": "contract"}
        child.pop("replacement_input_digest")
        self.write(child, status="open")
        self.quiet["att-child"] = ("live", "attempt-descendant-live", 99)
        result = self.start()
        self.assertEqual(result["reason"], "replacement-owner-child-unsettled", result)
        self.assertNotIn("owner ended FAIL", result["next_step"])
        self.assertEqual((self.calls, self.claims()), ([], []))

    # -- 3: the sealed release is not the installed one --------------------------------
    def _drift_setup(self):
        import hearting_gates
        hearting_gates._REPORTED.clear()
        self.set_limit("att-owner", FREE)
        self.seal_under(self.root / "releases" / "vOLD")  # the old release folder does not exist
        self.candidate_args = {"model": "new-model"}

    def test_sealed_release_differs_from_installed_runtime_one_start_replaces(self):
        import contextlib
        import io
        self._drift_setup()
        stderr = io.StringIO()
        with contextlib.redirect_stderr(stderr):
            result = self.start()
        self.assertEqual(result["state"], "running", result)
        self.assertEqual(self.calls[0][1], str(R.ROOT / "utilities/dispatch-owner.py"))
        # The release a launch ran from is where it ran: no diagnostic, and the evidence stays.
        self.assertNotIn("replacement-runtime-drift", stderr.getvalue())
        replay = R.launch_input(self.jobs, "att-owner", self.rows()["att-owner"][1])
        self.assertEqual(Path(replay["launch_home"]).name, "vOLD")

    def test_identity_change_is_refused_even_when_the_release_differs(self):
        self._drift_setup()
        # Adapter settings may change with its harness; the work's profile may not.
        self.candidate_args = {"model_profile": "balanced"}
        self.ready = True
        result = self.start()
        self.assertEqual(result["state"], "needs-attention", result)
        self.assertIn(result["reason"], {"replacement-input-tuple-mismatch", "replacement-argv-mismatch"})
        self.assertFalse([a for a, (_, m) in self.rows().items() if m.get("automatic_retry_of")])

    def test_a_release_drift_alone_still_replaces(self):
        self._drift_setup()
        result = self.start()
        self.assertEqual(result["state"], "running", result)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(len(self.claims()), 1)

    # -- 4: a claim that never launched continues, and says why it stalled -----------
    def test_pending_replacement_claim_resumes_with_one_start(self):
        self.set_limit("att-owner", FREE)
        self.launch_error = "boom"
        self.ready = True
        result = self.start()
        pending = result["replacement_attention"][0]
        self.assertEqual(pending["reason"], "replacement-launch-pending")
        self.assertIn("boom", pending["launcher_diagnostic"])
        claim = self.claims()
        self.assertEqual(len(claim), 1)
        self.launch_error = None
        self.ready = False
        result = self.start()
        self.assertEqual(result["state"], "running", result)
        self.assertEqual(self.claims(), claim)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.calls[0][2:], self.calls[1][2:])

    def claiming_launcher(self, stop_before_claim):
        """Like `launcher`, but through the real registry claim with a fresh lease nonce."""
        def run(command, **kwargs):
            self.calls.append(command)
            argv = command[2:]

            def value(flag):
                return argv[argv.index(flag) + 1]
            aid, prior = value("--attempt-id"), value("--automatic-retry-of")
            source = self.rows()[prior][1]
            args = SimpleNamespace(attempt_id=aid, jobs_path=self.jobs, worktree=value("--worktree"),
                                   route_id="rt-cap", route_node="owner", model_profile=source["model_profile"],
                                   replacement_input_argv=list(argv))
            meta = {k: v for k, v in source.items() if k not in {
                "note", "failure_class", "launch_outcome", "replacement_input_digest", "replacement_family_id",
                "replacement_attempt_id", "replacement_claim_digest", "replacement_original_attempt_id",
                "replacement_ordinal", "automatic_retry_of", "log_file", "cleanup_receipt_digest",
                "launch_started"}}
            meta.update(attempt_id=aid, automatic_retry_of=prior, log_file=str(self.root / (aid + ".log")),
                        supervisor_lease_nonce=os.urandom(16).hex())
            meta.update(D.parse_registry_metadata(R.seal_launch_input(
                args, source["harness"], Path(value("--prompt-file")).read_text())))
            stamp = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            row = (stamp + "\topen\t" + str(self.root) + "\t" + str(self.root) + "\ttask\t"
                   + ",".join(k + "=" + v for k, v in meta.items()))
            claimed = D.claim_attempt_row(self.jobs, aid, row, launch=not stop_before_claim)
            if stop_before_claim:
                raise subprocess.TimeoutExpired(command, kwargs.get("timeout"), output="waiting on disk")
            return subprocess.CompletedProcess(command, 0 if claimed else 73, "child_spawned=1\n", "")
        return run

    def test_a_launcher_stopped_before_its_claim_relaunches_from_a_newer_release(self):
        # Cairn rt-bc71ede6fe68be41: the first start after the limit registered the
        # replacement and its launcher was killed before the claim; the next start
        # ran from a newer release. It must launch that same attempt.
        self.set_limit("att-owner", FREE)
        result = W.start_work(self.route, self.path, self.jobs, run=self.claiming_launcher(True))
        pending = result["replacement_attention"][0]
        self.assertEqual(pending["reason"], "replacement-launch-timeout", result)
        replacement = self.replacement_id()
        self.assertEqual(self.rows()[replacement][1]["launch_claimed"], "0")
        with patch_split(R, "ROOT", self.root / "newer-release"):
            result = W.start_work(self.route, self.path, self.jobs, run=self.claiming_launcher(False))
        self.assertEqual(result["state"], "running", result)
        self.assertEqual(self.replacement_id(), replacement)
        self.assertEqual(self.rows()[replacement][1]["launch_claimed"], "1")
        self.assertEqual(len(self.claims()), 1)
        sealed = R.launch_input(self.jobs, replacement, self.rows()[replacement][1])
        self.assertEqual(sealed["launch_home"], str(self.root / "newer-release"))

    def test_transport_deaths_after_a_limit_continue_without_a_count_cutoff(self):
        # BC rt-6a54b9aabafc81bd: the limit stop is a pause, not the node's one
        # silent replacement. The resumed owner's own silent death is replaced once.
        self.set_limit("att-owner", FREE)
        self.assertEqual(self.start()["state"], "running")
        resumed = self.replacement_id()
        (self.root / (resumed + ".log")).write_text("")  # the crash left no result to settle
        self.set_status(resumed, "done", note="dead-runtime-exit", failure_class="runtime")
        self.statuses[resumed] = dict(verdict="FAIL", completion_proven=False, marker=None, marker_digest=None)
        result = self.start()
        second = self.replacement_id(resumed)
        self.assertNotEqual(second, resumed)
        self.assertEqual(len(self.calls), 2)
        # A second settled transport death keeps the same route and advances again.
        (self.root / (second + ".log")).write_text("")
        self.set_status(second, "done", note="dead-runtime-exit", failure_class="runtime")
        self.statuses[second] = dict(verdict="FAIL", completion_proven=False, marker=None, marker_digest=None)
        result = self.start()
        self.assertEqual(len(self.calls), 3, result)
        self.assertEqual(result["state"], "running", result)
        self.assertEqual(self.rows()[self.replacement_id(second)][1]["automatic_retry_of"], second)

    # -- the host itself died: its registry was restored on another one -------------
    SOURCE_BOOT = "10000094-0000-4000-8000-0000000000a3"
    SOURCE_HOST = "f" * 32 + ":source"

    def _owner_restored_elsewhere(self, *, fenced, owner_boot=SOURCE_BOOT, later_boot=None, **row):
        """An owner that was running on the source when its state was saved; `self.jobs` is the restored registry.

        `later_boot` is what the shared governor state says once the source has come back; `row` is more of
        the owner's registry row."""
        import importlib
        sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools" / "install"))
        recovery = importlib.import_module("herdr_recovery")
        import resource_run_registry as runs
        governor = self.root / "artifacts" / ".runtime" / "model-worker-governor" / "state.json"
        governor.parent.mkdir(parents=True)
        claim = lambda boot: governor.write_text(json.dumps({"claims": {"token": {"claimant_identity": {  # noqa: E731
            "pid": 99999999, "starttime": "456", "pid_namespace": 4026531836,
            "boot_id": boot, "boot_host": self.SOURCE_HOST}}}}))
        claim(owner_boot)
        self.jobs = self.root / "source" / "hearting" / "dispatch" / "jobs.log"
        self.jobs.parent.mkdir(parents=True)
        self.reseed(note="registered", failure_class="pass", pid="99999999", pid_start="456", pgid="99999999",
                    pid_ns="pid:[4026531836]", pid_scope="host-visible", owner_route_id="rt-cap",
                    owner_route_hash="sha256:cap", route_file=str(self.path))
        self.set_status("att-owner", "open", launch_outcome="spawned", launch_claimed="1", **row)
        env = {k: v for k, v in os.environ.items() if k not in {"HARNESS_STATE_ROOT", "AGENT_DISPATCH_JOBS"}}
        env["XDG_STATE_HOME"] = str(self.root / "source")
        saved, restored = self.root / "saved", self.root / "restored"
        saved.mkdir(), restored.mkdir()
        with mock.patch.object(runs, "boot_identity", return_value={"boot_id": self.SOURCE_BOOT, "boot_host": self.SOURCE_HOST}):
            state, _ = recovery._capture_state(saved, self.root, None, env)
        self.assertEqual(state["status"], "captured")
        recovery._stage_state(saved, restored, env, fenced=fenced)
        if later_boot:
            claim(later_boot)
        self.jobs = restored / "xdg-state" / "hearting" / "dispatch" / "jobs.log"
        patcher = mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(restored / "xdg-state")})
        patcher.start()
        self.addCleanup(patcher.stop)
        for name in ("HARNESS_STATE_ROOT", "AGENT_DISPATCH_JOBS"):
            os.environ.pop(name, None)
        real = {"att-owner": REAL_QUIESCENCE}            # the successor is only registered by the mocked launcher
        patcher = patch_split(D, "attempt_process_quiescence", side_effect=lambda meta, **kw: real.get(
            meta.get("attempt_id"), self.quiescence)(meta, **kw))
        patcher.start()
        self.addCleanup(patcher.stop)
        from dispatch_completion_join import exact_attempt_row, reconcile_exact_dead_attempt
        return reconcile_exact_dead_attempt(self.jobs, exact_attempt_row(self.jobs, "att-owner"))

    def test_an_owner_that_died_with_its_host_is_replaced_from_the_registry_restored_on_another(self):
        source_jobs = self.root / "source" / "hearting" / "dispatch" / "jobs.log"
        settled = self._owner_restored_elsewhere(fenced=True)
        self.assertEqual((settled["closed"], settled["reason"]), (True, "host-reboot"))
        before = source_jobs.read_bytes()
        result = self.start()
        self.assertEqual(result["state"], "running", result)
        self.assertEqual(self.rows()[self.replacement_id()][1]["automatic_retry_of"], "att-owner")
        self.assertEqual(self.start()["state"], "running")
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(source_jobs.read_bytes(), before)

    def test_a_supervised_owner_is_replaced_though_its_log_stayed_on_the_source(self):
        # What an ordinary launch writes. A saved state carries no worker log, so the recorded one is not here.
        logs = self.root / "source" / "hearting" / "dispatch" / "logs"
        settled = self._owner_restored_elsewhere(
            fenced=True, worker_type="owner", registered_worker="1", launch_started="1", supervisor_lease="flock-v1",
            supervisor_lease_file=str(logs / "att-owner.lease"), log_file=str(logs / "att-owner.claude.jsonl"))
        self.assertTrue(settled["closed"], settled)
        result = self.start()
        self.assertEqual(result["state"], "running", result)
        self.assertEqual(self.rows()[self.replacement_id()][1]["automatic_retry_of"], "att-owner")
        self.assertEqual(len(self.calls), 1)

    def test_a_boot_the_source_journal_lost_is_known_from_the_claims_saved_with_it(self):
        settled = self._owner_restored_elsewhere(fenced=True, owner_boot="10000077-0000-4000-8000-000000000086")
        self.assertEqual((settled["closed"], settled["reason"]), (True, "host-reboot"))

    def test_a_restored_owner_is_not_dead_without_the_persons_word_or_on_a_later_boot(self):
        later = "10000088-0000-4000-8000-000000000097"            # the source came back and runs new work
        for case in ({"fenced": False}, {"fenced": True, "later_boot": later}):
            with self.subTest(case=case):
                self.tearDown(), self.doCleanups(), self.setUp()
                settled = self._owner_restored_elsewhere(**case)
                self.assertEqual((settled["closed"], settled["reason"]), (False, "process-boot-unverifiable"))
                self.assertEqual(self.start()["state"], "needs-attention")
                self.assertEqual((self.calls, self.claims()), ([], []))

    def test_a_crashed_owner_is_replaced_by_the_bound_carrier_not_a_tick(self):
        # rt-6c92471ab05995bf: the owner's process exited 70 before any result.
        self.reseed(note="dead-runtime-exit", failure_class="runtime")
        self.statuses["att-owner"] = dict(verdict="FAIL", completion_proven=False, marker=None, marker_digest=None)
        # A supervisor tick (no bound controller) keeps the start-only path.
        tick = R.advance(self.jobs, "att-owner", run=self.launcher)
        self.assertEqual(tick["state"], "not-applicable")
        self.assertEqual(self.calls, [])
        # The parent's bound completion carrier launches it without a person's `start`.
        result = R.advance(self.jobs, "att-owner", run=self.launcher, authority_check=lambda *a: True)
        self.assertEqual(result["state"], "running", result)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.rows()[self.replacement_id()][1]["automatic_retry_of"], "att-owner")

    # The result row an OpenCode owner wrote when the provider answered 504 (not a capacity stop).
    PROVIDER_504 = json.dumps({"type": "result", "runtime": "opencode", "session_id": "s",
        "subtype": "error_during_execution", "is_error": True, "result": "",
        "error": {"name": "APIError", "data": {"message": "Upstream response was not valid JSON",
                                               "statusCode": 504, "isRetryable": True}}}) + "\n"

    def _provider_death(self, aid):
        (self.root / (aid + ".log")).write_text(self.PROVIDER_504)
        self.set_status(aid, "done", note="dead-runtime-error", failure_class="runtime",
                        terminal_event="opencode-result", process_exit="1")
        self.statuses[aid] = dict(verdict="FAIL", completion_proven=False, marker=None, marker_digest=None)

    def _provider_error_owner(self):
        self.reseed(note="dead-runtime-error", failure_class="runtime", harness="opencode")
        self._provider_death("att-owner")
        # Not vacuous: the real post-hoc reader sees a runtime error envelope, not an absent log.
        from codex_dispatch_terminal import inspect_terminal_attempt
        seen = inspect_terminal_attempt(str(self.root / "att-owner.log"), worktree=str(self.root),
                                        artifact_root_metadata=str(self.root / "artifacts"))
        self.assertEqual((seen["state"], seen["failure_class"]), ("invalid", "runtime"))

    def test_provider_errors_have_no_cumulative_replacement_cutoff(self):
        self._provider_error_owner()
        # a supervisor tick never launches it (the bound carrier path is covered elsewhere)
        self.assertEqual(R.advance(self.jobs, "att-owner", run=self.launcher)["state"], "not-applicable")
        R.advance_batch(self.jobs, {"att-owner"}, run=self.launcher)
        self.assertEqual((self.calls, self.claims()), ([], []))
        # one explicit start replaces it once
        result = self.start()
        self.assertEqual(result["state"], "running", result)
        self.assertEqual((len(self.calls), len(self.claims())), (1, 1))
        first = self.replacement_id()
        self.assertEqual(self.rows()[first][1]["automatic_retry_of"], "att-owner")
        record = json.loads(self.claims()[0].read_text())
        self.assertEqual((record["proof"]["death_kind"], record["proof"]["note"]), ("runtime", "dead-runtime-error"))
        self.assertNotIn("after_capacity", record["logical_node"])
        original_claim = self.claims()[0].read_bytes()
        previous = first
        for count in range(2, 5):
            self._provider_death(previous)
            result = self.start()
            self.assertEqual((len(self.calls), len(self.claims())), (count, count), result)
            self.assertEqual(result["state"], "running", result)
            successor = self.replacement_id(previous)
            self.assertNotEqual(successor, previous)
            # Duplicate start observes that exact successor; it launches nobody.
            self.start()
            self.assertEqual(len(self.calls), count)
            previous = successor
        self.assertIn(original_claim, [path.read_bytes() for path in self.claims()])

    def test_old_exhaustion_resumes_same_route_and_keeps_plan_for_all_harnesses(self):
        native_errors = {
            "codex": [{"type": "dispatch.supervisor.turn.failed", "codex_error_info": "serverOverloaded",
                       "message": "Selected model is at capacity. Please try a different model."},
                      {"type": "dispatch.supervisor.terminal", "terminal": {
                       "note": "dead-runtime-error", "failure_class": "runtime", "process_exit": "70"}}],
            "claude": [{"type": "result", "session_id": "s", "is_error": True,
                        "subtype": "error_during_execution", "api_error_status": 503,
                        "result": "Provider unavailable"}],
            "opencode": [json.loads(self.PROVIDER_504)],
        }
        plan = self.root / "completed-plan.md"
        plan.write_bytes(b"completed original plan\n")
        reused = {"node": "plan", "attempt_id": "att-plan", "marker_digest": "sha256:plan"}
        for harness, events in native_errors.items():
            with self.subTest(harness=harness):
                self.calls.clear(); self.statuses.clear()
                self.reseed(note="dead-runtime-error", failure_class="runtime", harness=harness)
                self.route["selection_pins"] = {"owner": {"harness": harness}, "worker": {"harness": harness}}
                self.path.write_text(json.dumps(self.route))
                route_bytes = self.path.read_bytes()
                self.route["work_request"]["owner_harness"] = harness
                previous = "att-owner"
                history = []
                with mock.patch.object(R, "_reuse_snapshot", return_value={
                        "completed": [reused], "cycle_id": "cyc", "producer_id": "prod", "gates": []}):
                    for count in range(1, 5):
                        log = self.root / (previous + ".log")
                        log.write_text("".join(json.dumps(row) + "\n" for row in events))
                        self.set_status(previous, "done", note="dead-runtime-error", failure_class="runtime",
                                        process_exit="70")
                        self.statuses[previous] = dict(verdict="FAIL", completion_proven=False,
                                                      marker=None, marker_digest=None)
                        if count == 2:
                            # Reproduce the durable old-version attention without
                            # editing or deleting it during the upgraded start.
                            R.exhausted_attention(self.jobs, previous, self.rows()[previous][1])
                            history = [(path, path.read_bytes()) for path in
                                R._directory(self.jobs).joinpath("attention").rglob("*.json")]
                        with patch_split(R, "ROOT", self.root / "installed-new-release"):
                            result = self.start()
                        self.assertEqual(result["state"], "running", result)
                        self.assertEqual((len(self.calls), len(self.claims())), (count, count))
                        successor = self.replacement_id(previous)
                        row = self.rows()[successor][1]
                        self.assertEqual((row["harness"], row["model_profile"]), (harness, "deep"))
                        self.assertEqual(row["route_id"], "rt-cap")
                        claim = json.loads(R._record_path(self.jobs, row["replacement_family_id"]).read_text())
                        self.assertEqual(claim["reuse"]["completed"], [reused])
                        self.assertTrue(all(path.read_bytes() == data for path, data in history))
                        self.assertEqual(plan.read_bytes(), b"completed original plan\n")
                        self.assertEqual(self.path.read_bytes(), route_bytes)
                        previous = successor
                # An owner's content FAIL still waits for a correction, regardless
                # of how many infrastructure replacements preceded it.
                self.set_status(previous, "done", note="dead-worker-fail", failure_class="fail")
                self.statuses[previous] = dict(verdict="FAIL", completion_proven=False,
                                              marker=None, marker_digest=None)
                result = self.start()
                self.assertEqual(result["reason"], "owner-failed", result)
                self.assertEqual(len(self.calls), 4)

    def test_a_provider_error_owner_with_a_live_or_unknown_child_is_not_replaced(self):
        for child_state, settles in ((("live", "attempt-descendant-live", 99), True),
                                     (("unverifiable", "post-exit-receipt-incomplete", None), False)):
            with self.subTest(child=child_state[0]):
                self._provider_error_owner()
                self.calls.clear()
                child = {**self.owner, "attempt_id": "att-child", "parent_attempt_id": "att-owner",
                         "worker_type": "stage", "dispatch_depth": "2", "route_node": "execute",
                         "note": "dead-exact-pid", "failure_class": "contract"}
                child.pop("replacement_input_digest")
                self.write(child)
                self.quiet["att-child"] = child_state
                self.cleanup_settles = settles
                self.ready = True
                result = self.start()
                self.assertEqual(result["reason"], "replacement-owner-child-unsettled", result)
                self.assertEqual((self.calls, self.claims()), ([], []))

    def test_claim_made_under_an_old_runtime_launches_under_the_installed_one(self):
        self._drift_setup()
        record = R.claim(self.jobs, "att-owner")
        self.assertEqual(len(self.claims()), 1)
        import contextlib
        import io
        with contextlib.redirect_stderr(io.StringIO()):
            result = self.start()
        self.assertEqual(result["state"], "running", result)
        self.assertEqual(self.replacement_id(), record["replacement_attempt_id"])
        self.assertEqual(len(self.claims()), 1)

    # -- 5: live work is never replaced --------------------------------------------------
    def test_live_owner_or_live_child_is_never_replaced(self):
        # (a) an owner that is still running
        self.set_status("att-owner", "open", note="registered", failure_class="pass")
        self.quiet["att-owner"] = ("live", "pid-live", 7)
        result = self.start()
        self.assertEqual(result["state"], "running", result)
        self.assertEqual((self.calls, self.claims()), ([], []))
        # (b) a finished owner whose tagged descendant is still alive
        self.reseed(note="dead-capacity", failure_class="capacity", result=FREE)
        self.quiet["att-owner"] = ("live", "attempt-descendant-live", 4242)
        self.ready = True
        result = self.start()
        stopped = result["replacement_attention"][0]
        self.assertEqual(stopped["reason"], "replacement-process-live", result)
        self.assertEqual((stopped["live_kind"], stopped["live_pids"], stopped["live_attempt_id"]),
                         ("tagged-descendant", ["4242"], "att-owner"))
        self.assertEqual((self.calls, self.claims(), self.cleaned), ([], [], []))
        # (c) a terminal child that is still alive is not touched either
        self._owner_with_child(("live", "attempt-descendant-live", 99))
        result = self.start()
        self.assertEqual(result["reason"], "replacement-owner-child-unsettled", result)
        self.assertEqual((self.calls, self.claims(), self.cleaned), ([], [], []))

    def test_a_failed_owner_with_a_kept_answer_and_a_live_process_resumes_itself_then_reports_what_lives(self):
        import dispatch_owner_input as I
        self.reseed(note="dead-worker-fail", failure_class="fail")
        self.statuses["att-owner"] = dict(verdict="FAIL", completion_proven=False, marker=None, marker_digest=None)
        self.set_status("att-owner", "open")
        I.initialize_owner_input(self.jobs, "att-owner", "claude-next-turn")
        self.set_status("att-owner", "done")
        self.assertEqual(self.start()["reason"], "owner-failed")
        self.quiet["att-owner"] = ("live", "host-pid-live", 4242)
        self.assertTrue(I.submit(self.jobs, "att-owner", "fix it", "a1").get("retained"))
        spawned = []

        def arm(chain):
            return mock.patch("capacity_auto_resume.arm", side_effect=lambda result, route, jobs: ARM(
                result, route, jobs, environ={CA.CHAIN_ENV: str(chain)} if chain else {},
                now=lambda: 1700000000 + chain * 120,
                spawn=lambda argv, **kw: spawned.append(kw["env"][CA.CHAIN_ENV])))
        with arm(0):
            first = self.start()
        # (1) the live process stops the start, a kept answer arms the one automatic resume; nothing launches
        self.assertEqual((first["reason"], first["required_action"], first["auto_resume"]["state"]),
                         ("replacement-process-live", "wait-for-auto-resume", "armed"))
        self.assertEqual((spawned, self.calls, self.claims()), (["1"], [], []))
        self.assertEqual((first["live_kind"], first["live_pids"], first["detail"]), ("pid", ["4242"], "host-pid-live"))
        self.assertIn("4242", first["next_step"])
        self.assertNotIn("registered payloads remain bound", first["replacement_attention"][0]["retry_when"])
        # Two timer firings re-arm; the third reaches the cap, with a fake clock and process.
        with arm(1):
            middle1 = self.start()
        with arm(2):
            middle2 = self.start()
        self.assertEqual((middle1["required_action"], middle2["required_action"], spawned),
                         ("wait-for-auto-resume", "wait-for-auto-resume", ["1", "2", "3"]))
        # (2) past the three automatic resumes it still names what lives and the command to run once it ends
        with arm(CA.MAX_CHAIN):
            last = self.start()
        self.assertEqual((last["reason"], last["required_action"], last["live_pids"], len(spawned)),
                         ("replacement-process-live", "resume-later", ["4242"], 3))
        sent = []
        record = {"route_id": "rt-cap", "retry_at": "2026-10-07T12:03:00Z", "cause": "launch-not-started",
                  "route_file": str(self.path), "jobs": str(self.jobs), "exit_code": 0, "chain": CA.MAX_CHAIN}
        with mock.patch("session_identity.identity", return_value=SimpleNamespace(known=True, session_id="s", harness="claude")), \
                mock.patch("session_notice.notify", side_effect=lambda *a, **kw: sent.append(kw)):
            CA._notify({**record, "retry_at": "2026-10-07T12:01:00Z", "chain": 1}, middle1)
            CA._notify({**record, "retry_at": "2026-10-07T12:02:00Z", "chain": 2}, middle2)
            CA._notify(record, last)
            CA._notify({**record, "chain": CA.MAX_CHAIN - 1}, last)
        self.assertEqual((sent[0]["subject"], sent[0]["required_action"]),
                         ("capacity resume: live process waiting", "read-notice"))
        self.assertIn("pid 4242 is still alive", sent[2]["text"])
        self.assertIn(f"start --route {self.path}", sent[2]["text"])
        self.assertEqual(sent[2]["required_action"], "report-to-user")
        self.assertEqual(sent[2]["subject"], "capacity resume: report live process")
        self.assertTrue(sent[2]["text"].startswith("Report this to the user now and end this turn."))
        self.assertIn("while the owner's process was still alive", sent[2]["text"])
        self.assertEqual((sent[3]["subject"], sent[3]["required_action"]), ("capacity resume", "resume-later"))
        import session_notice as notice
        import codex_turn_carrier as carrier
        records = [{"receipt": {"schema_version": 1, "kind": "notice", **{k: item[k] for k in
                   ("key", "subject", "text", "required_action")}}} for item in sent[:3]]
        self.assertEqual([notice.classify(r["receipt"]) for r in records],
                         [notice.PROGRESS, notice.PROGRESS, notice.ATTENTION])
        for harness in ("claude", "codex", "opencode"):
            self.assertEqual([notice.waits_for_next_delivery(r, harness, "s") for r in records], [True, True, False])
        self.assertEqual(carrier.owed_items(records), [])
        with arm(0):
            early = self.start()
        self.assertEqual(early["required_action"], "wait-for-auto-resume")
        self.assertEqual((self.calls, self.claims()), ([], []))
        # (2b) with no kept answer the same live owner keeps main's notice: no command, reported to the person
        unkept = {**last, "required_action": "inspect-preparation"}
        with mock.patch("session_identity.identity", return_value=SimpleNamespace(known=True, session_id="s", harness="claude")), \
                mock.patch("session_notice.notify", side_effect=lambda *a, **kw: sent.append(kw)):
            CA._notify(record, unkept)
            CA._notify(record, {**last, "reason": "another-reason"})
        self.assertEqual(sent[-2]["required_action"], "report-to-user")
        self.assertEqual(sent[-1]["subject"], "capacity resume")
        self.assertNotIn("when it ends", sent[-2]["text"])
        # (3) once the process has ended, one start launches the one corrected replacement
        self.quiet["att-owner"] = ("quiescent", "process-absent", None)
        self.assertEqual(self.start()["state"], "running")
        self.assertEqual((len(self.calls), len(self.claims())), (1, 1))
        self.assertEqual(self.rows()[self.replacement_id()][1]["automatic_retry_of"], "att-owner")

    # -- 5b: a kept answer behind an owner whose exit cleanup is still being confirmed ---------
    def _arm_for_real(self, spawned, chain):
        return mock.patch("capacity_auto_resume.arm", side_effect=lambda result, route, jobs: ARM(
            result, route, jobs, environ={CA.CHAIN_ENV: str(chain)} if chain else {},
            now=lambda: 1700000000 + chain * 120,
            spawn=lambda argv, **kw: spawned.append(kw["env"][CA.CHAIN_ENV])))

    def _answer_while_settling(self, process_reason, *, ended="FAIL", answer=True):
        """An owner that ended FAIL or BLOCKED; its post-exit scan is still `unverifiable` for
        `process_reason` and start's own one-shot cleanup proof cannot seal yet; then the answer."""
        import dispatch_owner_input as I
        import shutil
        for leftover in self.root.iterdir():   # one case's kept answer, resume record and receipts
            if leftover != self.path:
                shutil.rmtree(leftover) if leftover.is_dir() else leftover.unlink()
        self.calls, self.cleanup_settles = [], True
        note, failure = ("dead-worker-fail", "fail") if ended == "FAIL" else ("dead-worker-blocked", "blocked")
        self.reseed(note=note, failure_class=failure)
        self.statuses["att-owner"] = dict(verdict=ended, completion_proven=False, marker=None, marker_digest=None)
        self.set_status("att-owner", "open")
        I.initialize_owner_input(self.jobs, "att-owner", "claude-next-turn")
        self.set_status("att-owner", "done")
        if ended == "FAIL":
            # A BLOCKED owner's unanswered start would launch its observation continuation instead.
            self.assertEqual(self.start()["reason"], "owner-failed")
        self.quiet["att-owner"] = ("unverifiable", process_reason, None)
        self.cleanup_settles = False
        if answer:
            self.assertTrue(I.submit(self.jobs, "att-owner", "fix the path", "a1").get("retained"))

    def _fire(self, record, spawned, sent):
        """What one armed record does: the next `start` of its chain, then its one notice."""
        receipts = []

        def call(argv, **kw):
            with self._arm_for_real(spawned, json.loads(Path(record).read_text())["chain"]):
                receipts.append(self.start())
            return subprocess.CompletedProcess(argv, 0, json.dumps(receipts[-1], default=str) + "\n", "")
        with mock.patch("session_identity.identity", return_value=SimpleNamespace(known=True, session_id="s", harness="claude")), \
                mock.patch("session_notice.notify", side_effect=lambda *a, **kw: sent.append(kw)):
            CA.run(Path(record), sleep=lambda seconds: None, now=lambda: 1800000000, call=call, follow=lambda path: None)
        return receipts[-1]

    def _assert_waits_for_auto_resume(self, receipt, spawned):
        from start_receipt import next_line
        self.assertEqual((receipt["state"], receipt["reason"], receipt["required_action"], receipt["parent_next"],
                          receipt["auto_resume"]["state"]),
                         ("waiting-capacity", "replacement-process-unverifiable", "wait-for-auto-resume", "end-turn",
                          "armed"), receipt)
        self.assertEqual((spawned, self.calls, self.claims()), (["1"], [], []))
        self.assertTrue(receipt["next_step"].startswith(
            "The answer is kept; the owner's exit cleanup is still being confirmed, so no replacement started. "
            f"The runtime runs resume_command itself at {receipt['auto_resume']['resume_at']}"), receipt["next_step"])
        self.assertNotIn("Nothing failed", receipt["next_step"])
        self.assertEqual(next_line(receipt), "next: end this turn; nothing to run - the runtime starts this route "
                         f"again at {receipt['auto_resume']['resume_at']} and leaves one notice (the answer is kept; "
                         "the owner's exit cleanup is still being confirmed)")

    def test_a_kept_answer_while_the_owner_exit_settles_resumes_itself_and_launches_once_confirmed(self):
        import dispatch_owner_input as I
        for ended, reason in (("FAIL", "attempt-descendant-unverifiable"), ("FAIL", "post-exit-receipt-incomplete"),
                              ("BLOCKED", "attempt-descendant-unverifiable")):
            with self.subTest(ended=ended, reason=reason):
                self._answer_while_settling(reason, ended=ended)
                spawned, sent = [], []
                with self._arm_for_real(spawned, 0):
                    first = self.start()   # what `correct` runs once the answer is kept
                self._assert_waits_for_auto_resume(first, spawned)
                # The cleanup is confirmed before the armed start runs: it launches the one corrected owner.
                self.quiet["att-owner"] = ("quiescent", "cleanup-proven", None)
                self.cleanup_settles = True
                resumed = self._fire(first["auto_resume"]["record"], spawned, sent)
                self.assertEqual((resumed["state"], len(self.calls), len(self.claims()), spawned),
                                 ("running", 1, 1, ["1"]), resumed)
                self.assertEqual(self.rows()[self.replacement_id()][1]["automatic_retry_of"], "att-owner")
                kept = I.retained(self.jobs, "att-owner")
                self.assertEqual(R._read(self.claims()[0])["proof"]["corrections"],
                                 [{"id": "a1", "digest": kept[0]["digest"]}])
                self.assertEqual(len(sent), 1)

    def test_a_settling_exit_that_stays_unconfirmed_ends_in_one_notice_with_the_command(self):
        import session_notice as notice
        self._answer_while_settling("attempt-descendant-unverifiable")
        spawned, sent = [], []
        with self._arm_for_real(spawned, 0):
            first = self.start()
        self._assert_waits_for_auto_resume(first, spawned)
        middle1 = self._fire(first["auto_resume"]["record"], spawned, sent)
        middle2 = self._fire(middle1["auto_resume"]["record"], spawned, sent)
        last = self._fire(middle2["auto_resume"]["record"], spawned, sent)
        self.assertEqual((middle1["required_action"], middle2["required_action"], spawned),
                         ("wait-for-auto-resume", "wait-for-auto-resume", ["1", "2", "3"]))
        self.assertEqual((last["state"], last["reason"], last["required_action"], self.calls),
                         ("needs-attention", "replacement-process-unverifiable", "resume-later", []))
        self.assertEqual(len(sent), 3)
        self.assertEqual([(item["subject"], item["required_action"]) for item in sent[:2]],
                         [("capacity resume: exit cleanup waiting", "read-notice")] * 2)
        self.assertEqual((sent[2]["subject"], sent[2]["required_action"]),
                         ("capacity resume: report unconfirmed exit cleanup", "report-to-user"))
        self.assertTrue(sent[2]["text"].startswith("Report this to the user now and end this turn. route rt-cap "
                        "started again while the owner's exit cleanup was still being confirmed"), sent[2]["text"])
        self.assertIn("no replacement started: the owner's exit cleanup is still being confirmed; "
                      f"once it is confirmed, run: ", sent[2]["text"])
        self.assertIn(f"start --route {self.path}", sent[2]["text"])
        for item in sent:
            self.assertNotIn("is still alive", item["text"])
        records = [{"receipt": {"schema_version": 1, "kind": "notice", **{k: item[k] for k in
                   ("key", "subject", "text", "required_action")}}} for item in sent]
        self.assertEqual([notice.classify(r["receipt"]) for r in records],
                         [notice.PROGRESS, notice.PROGRESS, notice.ATTENTION])
        for harness in ("claude", "codex", "opencode"):
            self.assertEqual([notice.waits_for_next_delivery(r, harness, "s") for r in records], [True, True, False])

    def test_an_unverifiable_owner_or_an_unanswered_one_keeps_its_inspection(self):
        for reason, ended in (("observer-namespace-mismatch", "FAIL"), ("owner-process-unverifiable", "FAIL"),
                              ("process-boot-unverifiable", "BLOCKED"), ("attempt-descendant-unverifiable", None)):
            with self.subTest(reason=reason, answered=ended):
                if ended:
                    self._answer_while_settling(reason, ended=ended)
                else:
                    # A silent death has no answer to keep: its replacement waits on the same settling exit.
                    self._answer_while_settling(reason, answer=False)
                    self.reseed(note="dead-capacity", failure_class="capacity", result=FREE)
                    self.quiet["att-owner"], self.cleanup_settles = ("unverifiable", reason, None), False
                spawned = []
                with self._arm_for_real(spawned, 0):
                    result = self.start()
                self.assertEqual((result["state"], result["reason"], result["required_action"]),
                                 ("needs-attention", "replacement-process-unverifiable", "inspect-preparation"), result)
                self.assertNotIn("auto_resume", result)
                self.assertNotIn("exit cleanup", result["next_step"])
                self.assertEqual((spawned, self.calls, self.claims()), ([], [], []))

    def seed_unit(self, harness="claude", **extra):
        self.jobs.write_text("")
        if self.route["capability"] != "unit":
            self.route.update(capability="unit", effective_intensity="quick", nodes=[
                {"id": "unit", "worker_type": "review", "dispatch_depth": 1, "launch_authority": "depth-0",
                 "model_profile": "deep", "role": "reviewer", "unit": "qa/code-review"}])
        self.path.write_text(json.dumps(self.route))
        aid = self.seed_owner(f"att-unit-{harness}", note="dead-capacity", failure_class="capacity", harness=harness,
                              route_node="unit", worker_type="review", capability="unit",
                              workflow_completion="runtime-v1", **extra)["attempt_id"]
        (R._directory(self.jobs) / "inputs" / f"{aid}.json").unlink()
        argv = ["--start", "--attempt-id", aid, "--slug", "task", "--route-node", "unit"]
        args = SimpleNamespace(attempt_id=aid, jobs_path=self.jobs, worktree=str(self.root),
                               route_id=self.route["route_id"], route_node="unit", model_profile="deep",
                               replacement_input_argv=argv)
        if harness == "opencode":
            args.opencode_config_content = json.dumps({"permissions": [
                {"action": "read", "resource": "*", "effect": "allow"}], "agents": {}})
        digest = D.parse_registry_metadata(R.seal_launch_input(args, harness, "the raw task"))
        self.set_status(aid, "done", **digest)
        self.statuses[aid] = dict(verdict="FAIL", completion_proven=False, marker=None, marker_digest=None)
        return aid

    def test_unit_replacement_admission_busy_arms_resume_through_public_start(self):
        original = self.seed_unit("claude")
        self.route["selection_pins"] = {"worker": {"harness": "claude"}}
        self.path.write_text(json.dumps(self.route))
        starts = []
        def busy(command, **kwargs):
            self.launcher(command, **kwargs)
            aid = command[command.index("--attempt-id") + 1]
            self.set_status(aid, "done", launch_claimed="0", launch_started="0",
                            launch_outcome="never-launched", note="dead-launch-error")
            return subprocess.CompletedProcess(command, 73,
                "check=failed\nreason=admission-busy\ndetail=busy\nchild_spawned=0\n", "")
        def arm(result, path, jobs):
            starts.append(dict(result))
            return ARM(result, path, jobs, environ={}, spawn=lambda *a, **k: object())
        with mock.patch("dispatch_capacity_evidence.harness_hold", return_value=None), \
             mock.patch("capacity_auto_resume.arm", side_effect=arm), \
             mock.patch.object(CA, "end_with_test"):
            receipt = self.start(run=busy)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual((starts[-1]["reason"], starts[-1]["required_action"], starts[-1]["launch_reason"]),
                         ("replacement-launch-not-started", "resume-later", "admission-busy"))
        self.assertEqual((receipt["state"], receipt["required_action"], receipt["auto_resume"]["cause"]),
                         ("waiting-capacity", "wait-for-auto-resume", "launch-not-started"))
        self.assertTrue(Path(receipt["auto_resume"]["record"]).is_file())
        self.assertEqual(receipt["parent_next"], "end-turn")
        self.assertIn("does not automatically restart", receipt["next_step"])
        with mock.patch("dispatch_capacity_evidence.harness_hold", return_value=None):
            second = self.start(run=busy)
        self.assertEqual(len(self.calls), 1, second)
        self.assertEqual((second["reason"], second["required_action"], second["parent_next"]),
                         ("unit-outcome-needs-inspection", "compose-again", "compose"))

    def test_pinned_unit_waits_and_the_same_node_launches_once_after_reset(self):
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness), mock.patch("dispatch_capacity_evidence.harness_hold") as hold:
                self.calls.clear()
                original = self.seed_unit(harness, model="fixture-model")
                self.route["selection_pins"] = {"worker": {"harness": harness}}
                hold.return_value = {"label": "fixture-reset", "until_epoch": 4070908800}
                receipt = self.start()
                self.assertEqual((receipt["state"], receipt["reason"], receipt["harness"]),
                                 ("waiting-capacity", "unit-capacity-wait", harness), receipt)
                self.assertTrue(receipt["next_step"].startswith("The unit worker stopped at a usage limit. "), receipt)
                self.assertEqual(self.calls, [])
                hold.return_value = None
                receipt = self.start()
                self.assertEqual(receipt["state"], "running", receipt)
                successor = self.replacement_id(original)
                self.assertEqual(receipt["unit_attempt_id"], successor)
                self.assertEqual(self.rows()[successor][1]["continues_attempt_id"], original)
                self.assertEqual((self.start()["unit_attempt_id"], len(self.calls)), (successor, 1))
                self.set_status(successor, "done", failure_class="pass")
                with mock.patch.object(W, "_unit_summary", return_value={"summary": "review result"}), \
                        mock.patch.object(W, "_outcome", return_value={"classification": "success"}):
                    self.ready = True
                    result = self.start()
                    self.ready = False
                self.assertEqual((result["state"], result["summary"]), ("completed", "review result"))

    def test_capacity_timer_respects_the_approved_plan_scope_for_unit_and_owner(self):
        import artifact_producer as producer
        import capacity_auto_resume as timer
        import route_plan as plans

        module = W._route_module()
        headless = {"candidates": [
            {"harness": harness, "transport": "headless", "surface": "registered-headless", "status": "supported",
             "probe_source": "fixture", "probe_time": "2026-11-25T00:00:00Z"} for harness in ("claude", "codex")
        ]}
        brief = self.root / "approved-task.md"
        brief.write_text("the raw task")
        unit_leg = {"capability": "unit", "shape": "solo", "unit": "qa/code-review"}
        owner_leg = {"capability": "autopilot-code", "shape": "solo", "intensity": "quick"}
        next_leg = {"capability": "autopilot-draft", "mode": "doc", "shape": "direct"}
        for kind, scope in product(("unit", "owner"), ("complete", "report")):
            with self.subTest(kind=kind, scope=scope):
                first_leg = unit_leg if kind == "unit" else owner_leg
                self.ready = False
                self.calls.clear()
                root = self.root / f"{kind}-{scope}"
                root.mkdir()
                producer.activate(root, repository_id="repo_" + "a" * 32,
                                  artifact_root_id="root_" + "b" * 32, w7={"campaign_id": "camp_" + "c" * 32})
                self.jobs = root / "jobs.log"
                self.jobs.touch()
                context = {"cwd": str(self.root), "artifact_root": str(root), "slug": "approved",
                           "prompt_file": str(brief), "owner": "claude"}
                decision = plans.build_decision(
                    frame_route={"route_id": "rt-1234567890abcdef", "route_hash": "sha256:frame", "cycle_id": "frame-cycle"},
                    selected="approved", reason="", briefs=[], intent={},
                    proposal={"legs": [first_leg, next_leg]},
                    approvals={"execution_scope": scope}, first_leg_compose={"context": context})
                decision_file = root / "decision.json"
                record = plans.build_record(decision)
                decision_file.write_bytes(plans.render(record))
                binding = plans.read_route_plan(f"{decision_file}#0", root)
                arguments = plans.leg_arguments(first_leg)
                if kind == "unit":
                    # The fixture starts with the approved binding already on the unit route.
                    arguments.update(capability=None, unit=first_leg["unit"])
                else:
                    arguments["route_plan"] = binding
                self.route = module.compose_route(
                    **arguments, cwd=str(self.root), artifact_root=str(root),
                    slug="approved-leg0", unassigned=True, spec_read="fixture", profile="deep",
                    registered_headless_evidence=headless, jobs=self.jobs,
                    work_request={"text": "the raw task", "owner_harness": "claude"})
                if kind == "unit":
                    self.route["route_plan"] = plans.sealed_form(binding)
                    self.route = module._bind_entry_execution_scope(self.route, scope)
                self.path = Path(module.canonical_route_path(str(root), self.route["route_id"]))
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.path.write_text(json.dumps(self.route))
                with mock.patch.object(producer, "_observe_after_begin"):
                    producer.begin(root, route_file=self.path, capability=self.route["capability"],
                                   intensity="quick", jobs=self.jobs, require_cycle=True)
                cycle = producer.route_cycle_for(root, self.route)
                node = self.route["nodes"][0]
                scope_fields = {"artifact_root": str(root), "route_file": str(self.path), "unit": node["unit"],
                                "write_scope": node["write_scope"][0], "artifact_cycle_id": cycle["cycle_id"]}
                if kind == "unit":
                    original = self.seed_unit(**scope_fields)
                else:
                    original = self.seed_owner("att-plan-owner", note="dead-capacity", failure_class="capacity",
                                               result=FREE, route_node=node["id"], **scope_fields)["attempt_id"]
                timer_path = root / "timer.json"
                timer_path.write_text(json.dumps({
                    "state": "armed", "cause": "capacity", "retry_at": "2020-01-01T00:00:00Z",
                    "route_id": self.route["route_id"], "route_file": str(self.path),
                    "jobs": str(self.jobs), "source_attempt_id": original,
                    **({"unit_route_hash": self.route["route_hash"]} if kind == "unit" else {}),
                }))
                receipts = []

                def launch(command, **kwargs):
                    result = self.launcher(command, **kwargs)
                    successor = self.replacement_id(original)
                    self.set_status(successor, "done", failure_class="pass", verdict="PASS")
                    self.ready = True
                    return result

                def start(argv, **kwargs):
                    self.assertEqual(argv[2:], ["start", "--route", str(self.path), "--jobs", str(self.jobs)])
                    receipt = self.start(run=launch)
                    receipts.append(receipt)
                    return subprocess.CompletedProcess(argv, 0, json.dumps(receipt) + "\n", "")

                with mock.patch.object(R, "_route", return_value=(self.path, self.route)), \
                        mock.patch.object(R, "_reuse_snapshot", side_effect=self.reuse_snapshot), \
                        mock.patch.object(plans, "completed_cycle", side_effect=lambda route: cycle if self.ready else None), \
                        mock.patch("dispatch_capacity_evidence.harness_hold", return_value=None), \
                        mock.patch("dispatch_terminal_commit.owner_workflow_gaps", return_value={}), \
                        mock.patch.object(timer, "_notify"), mock.patch.object(W, "_unit_summary", return_value={}):
                    self.assertEqual(timer.run(timer_path, call=start), 0)
                receipt, = receipts
                command, = self.calls
                self.assertEqual(command[command.index("--route-evidence") + 1], str(self.path))
                successor = self.rows()[self.replacement_id(original)][1]
                if kind == "unit":
                    self.assertEqual((successor["continues_attempt_id"], successor["turn"]), (original, "1"))
                self.assertEqual({key: successor[key] for key in scope_fields}, scope_fields)
                self.assertEqual((successor["route_hash"], successor["route_node"]),
                                 (self.route["route_hash"], node["id"]))
                claim, = self.claims()
                self.assertEqual(json.loads(claim.read_text())["reuse"]["cycle_id"], cycle["cycle_id"])
                self.assertEqual(self.route["entry_execution_scope"], scope)
                if scope == "complete":
                    self.assertIn("plan_advanced", receipt, receipt)
                    self.assertEqual((receipt["state"], receipt["plan_advanced"]["leg"]), ("inline", 1), receipt)
                    next_route = json.loads(Path(receipt["route_file"]).read_text())
                    self.assertEqual(next_route["route_plan"], {**self.route["route_plan"], "index": 1})
                    self.assertEqual((next_route["parent_cycle_id"], next_route["entry_execution_scope"]),
                                     (cycle["cycle_id"], scope))
                else:
                    self.assertEqual((receipt["state"], receipt["next_leg"]["index"]), ("completed", 1), receipt)
                    self.assertNotIn("plan_advanced", receipt)
                    self.assertEqual(plans.plan_cursor(root, decision["frame_route"]["route_id"], record["digest"]), [])

    def test_unpinned_unit_uses_the_normal_selector_without_carrying_a_foreign_session(self):
        import unit_continue
        original = self.seed_unit("claude")
        self.target_harness = "codex"
        self.assertEqual(self.start()["state"], "running")
        successor = self.replacement_id(original)
        self.assertEqual(self.rows()[successor][1]["harness"], "codex")
        self.assertNotIn("--adapter", self.calls[0])
        plan = unit_continue.session_plan(self.jobs, original, "codex")
        self.assertEqual(plan.row_value, "fresh:harness-changed")
        self.assertFalse(plan.session_id)
        missing = unit_continue.session_plan(self.jobs, original, "claude")
        self.assertEqual(missing.row_value, "fresh:session-missing")

    BROAD = "The unit worker stopped for capacity (a usage limit or a provider at capacity)"

    def assert_main_instruction(self, receipt, reason, instruction="Inspect the unit recovery receipt before "
                                "continuing this route."):
        """A refused unit continuation adds only the broad stop and the step's reason to main's own instruction."""
        from start_receipt import next_line
        self.assertEqual((receipt["state"], receipt["reason"], receipt["required_action"], receipt["parent_next"]),
                         ("needs-attention", reason, "inspect-preparation", "inspect-receipt"), receipt)
        self.assertEqual(receipt["next_step"], f"{self.BROAD}; its recovery reported {reason}. {instruction}")
        self.assertNotIn("resume_command", next_line(receipt))

    def test_a_unit_continuation_refusal_promises_nothing_about_its_launch(self):
        # The closure review's orders: a passing launch failure twice (the second start rewrites the same claim),
        # a continuation that started and then timed out, and a claim that settled while the receipt was written.
        import shutil

        def fresh(**extra):
            shutil.rmtree(R._directory(self.jobs), ignore_errors=True)
            self.calls.clear()
            self.quiet, self.cleaned, self.launch_error = {}, [], None
            return self.seed_unit("claude", **extra)

        for extra in ({}, {"api_status": "503"}, {"api_status": "429"}):
            with self.subTest("passing launch failure, twice", extra=extra):
                original = fresh(**extra)
                self.launch_error = "fixture-launch-broke"
                for _ in range(2):
                    self.assert_main_instruction(self.start(), "replacement-launch-pending")
                self.assertEqual((len(self.calls), len(self.claims())), (2, 1))
                # main's own path is unchanged: a later start launches the kept claim, once.
                self.launch_error = None
                self.assertEqual(self.start()["unit_attempt_id"], self.replacement_id(original))
                self.assertEqual(len(self.calls), 3)
        with self.subTest("started, then timed out"):
            original = fresh()

            def started_then_timed_out(command, **kwargs):
                self.launcher(command, **kwargs)   # registers the continuation with launch_started=1
                raise subprocess.TimeoutExpired(command, 1)
            self.assert_main_instruction(self.start(run=started_then_timed_out), "replacement-launch-timeout")
            self.assertEqual(self.rows()[self.replacement_id(original)][1]["launch_started"], "1")
            self.assertEqual((self.start()["state"], len(self.calls)), ("running", 1))   # it already runs
        with self.subTest("settled while the receipt was written"):
            original = fresh()
            self.launch_error = "fixture-launch-broke"
            stop = W._unit_stop

            def settle_then_stop(row, capacity=False):
                # Another start's refusal settles the same claim after this start read its step.
                R._settle_recovery_attention(self.jobs, original, {"reason": "replacement-registration-refused"})
                return stop(row, capacity)
            with mock.patch.object(W, "_unit_stop", side_effect=settle_then_stop):
                self.assert_main_instruction(self.start(), "replacement-launch-pending")
            self.assertEqual(R.recovery_delivery_state(self.jobs, original), "settled")
            self.launch_error = None
            self.assertEqual(self.start()["required_action"], "compose-again")
            self.assertEqual(len(self.calls), 1)

    def test_a_refusal_without_a_claim_keeps_its_own_instruction(self):
        aid = self.seed_unit("claude")
        (R._directory(self.jobs) / "inputs" / f"{aid}.json").unlink()   # the sealed launch input is gone
        for _ in range(2):
            receipt = self.start()
            self.assertEqual(receipt["reason"], "replacement-input-unproven", receipt)
            step = receipt["replacement_attention"][0]
            self.assert_main_instruction(receipt, "replacement-input-unproven", step.get("retry_when")
                                         or step.get("next_step") or "Inspect the unit recovery receipt before "
                                         "continuing this route.")
        self.assertEqual((self.calls, self.claims()), ([], []))

    def test_any_capacity_evidence_reads_as_one_broad_stop_and_none_keeps_the_main_sentence(self):
        import route_authority
        import unit_ephemeral
        scratch = self.root / "ephemeral" / "123456789abc" / ".agent_reports"
        scratch.mkdir(parents=True)
        (scratch / unit_ephemeral.MARKER).touch()
        self.route["artifact_root"] = str(scratch)
        aid = self.seed_unit("claude", artifact_root=str(scratch))
        self.ready = True
        tail = " Read its result and report; to run the same unit again, run parent_next_command (a new route; " \
               "this one stays as it ended)."
        none = {"note": "dead-exit-1", "failure_class": "runtime"}
        for changes in (
                {},                                                   # a detached watcher's capacity end
                {"api_status": "503"},                                # a recorded provider at capacity
                {"note": "dead-session-limit", "failure_class": ""},
                {"api_status": "429"},
                {**none, "quota_window": "seven_day"},
                {**none, "provider_failure_kind": "usageLimitExceeded"},
                {**none, "provider_failure_kind": "provider.rate-limit"}):
            with self.subTest(changes=changes):
                self.set_status(aid, "done", **{"note": "dead-capacity", "failure_class": "capacity", "api_status": "",
                                                "quota_window": "", "provider_failure_kind": "", **changes})
                with mock.patch.object(W, "_outcome", return_value={"classification": "failure"}):
                    receipt = self.start()
                self.assertEqual((receipt["reason"], receipt["required_action"]),
                                 ("unit-outcome-needs-inspection", "compose-again"), receipt)
                self.assertEqual(receipt["next_step"], self.BROAD + "." + tail)
        # The early-death watcher writes the usage-limit alias for any retry exhaustion (a provider's 503, a
        # reset connection, a 401 after retries), so that alias alone keeps the main sentence.
        endings = []
        for line in ("APIError: exceeded retry limit, last status: 503 Service Unavailable",
                     "APIError: exceeded retry limit, last error: connection reset by peer",
                     "APIError: exceeded retry limit, last status: 401 Unauthorized"):
            label, _ = route_authority.scan_death(line)
            self.assertEqual(label, "usage-limit", line)
            endings.append({"note": f"dead-{label}", "failure_class": ""})
        for changes in (none, *endings):
            with self.subTest(changes=changes):
                self.set_status(aid, "done", **{"api_status": "", "quota_window": "", "provider_failure_kind": "",
                                                **changes})
                with mock.patch.object(W, "_outcome", return_value={"classification": "failure"}):
                    self.assertEqual(self.start()["next_step"], "The unit worker ended without a pass." + tail)
        self.assertEqual(self.calls, [])

    def test_only_a_launched_recording_unit_capacity_end_can_continue(self):
        import unit_ephemeral
        original = self.seed_unit("claude")
        capacity = self.rows()[original][1]
        scratch = self.root / "ephemeral" / "123456789abc" / ".agent_reports"
        scratch.mkdir(parents=True)
        (scratch / unit_ephemeral.MARKER).touch()
        fields = ["", "done"]
        for label, changes in (
                ("not started", {"launch_started": "0"}),
                ("ordinary runtime failure", {"note": "dead-exit-1", "failure_class": "runtime"}),
                ("user stop", {"note": "dead-capacity", "parent_close_requested": "1"}),
                ("missing result", {"note": "dead-missing-result", "failure_class": "protocol"}),
                ("record-free", {"artifact_root": str(scratch)}),
                ("completed review", {"note": "completed-marker", "failure_class": "pass"})):
            with self.subTest(label=label):
                self.assertIsNone(R.death_kind(fields, {**capacity, **changes}, jobs=self.jobs))
        self.assertEqual(R.death_kind(fields, capacity, jobs=self.jobs), "capacity")

    # -- a review leg whose provider refused its content (no report, the kind on the row) ----------
    REFUSED = {"note": "dead-missing-result", "failure_class": "protocol",
               "terminal_event": "dispatch-reap-missing-result", "provider_failure_kind": "cyberPolicy"}

    def seed_refused_unit(self, harness="codex"):
        aid = self.seed_unit(harness, model="fixture-model")
        self.set_status(aid, "done", **self.REFUSED)
        return aid

    def test_a_refused_unit_review_moves_to_another_harness_through_the_ordinary_selector(self):
        original = self.seed_refused_unit("codex")
        self.target_harness = "claude"   # what the ordinary selector picks once the refused pair is left out
        receipt = self.start()
        self.assertEqual(receipt["state"], "running", receipt)
        successor = self.replacement_id(original)
        self.assertEqual(receipt["unit_attempt_id"], successor)
        command = self.calls[0]
        # The route's selector, not a replay of the refused adapter's own command.
        self.assertEqual(Path(command[1]).name, "dispatch-owner.py", command)
        self.assertEqual(command[command.index("--automatic-retry-of") + 1], original)
        self.assertNotIn("--adapter", command)
        self.assertEqual(self.rows()[successor][1]["harness"], "claude")
        # The selector reads its predecessor from the exact claim and leaves the refused pair out.
        source = R.replacement_source(self.jobs, original, successor)
        self.assertEqual(source.get("provider_failure_kind"), "cyberPolicy")
        with mock.patch("model_profile.resolve_runtime_profile", return_value=({"model": "fixture-model"}, {})):
            self.assertEqual(R.refused_profile_harness(source, "deep"), "codex")
        self.assertEqual((self.start()["unit_attempt_id"], len(self.calls)), (successor, 1))

    def test_a_pinned_refused_unit_review_is_not_sent_to_the_same_harness_again(self):
        original = self.seed_refused_unit("codex")
        self.route["selection_pins"] = {"contract_version": 1, "worker": {"harness": "codex"}}

        def selector_keeps_the_pin(command, **kwargs):
            # dispatch-owner does not move a pinned pair the provider refused; nothing registers.
            self.calls.append(command)
            return subprocess.CompletedProcess(command, 65, "check=failed\nreason=provider-refusal-no-alternative\n"
                                               "child_spawned=0\nhint=" + R.SAME_PROVIDER_REFUSAL + "\n", "")
        receipt = self.start(run=selector_keeps_the_pin)
        self.assertEqual((receipt["state"], receipt["reason"]),
                         ("needs-attention", "provider-refusal-no-alternative"), receipt)
        self.assertIn("refused by its provider (cyberPolicy)", receipt["next_step"])
        self.assertIn(R.SAME_PROVIDER_REFUSAL, receipt["next_step"])
        self.assertIn("--pin worker=", receipt["next_step"])
        self.assertNotIn("compose-again", json.dumps(receipt))
        self.assertFalse([a for a, (_, m) in self.rows().items() if m.get("automatic_retry_of") == original])
        # The parent moves the route's worker pin as `start --route <id> --pin worker=claude` does (a recorded
        # change beside the sealed route); the same start then runs the review there.
        import capability_route_compose as COMPOSE
        import route_authority as RA
        with mock.patch.object(RA, "caller_identity", return_value=("claude", "parent")):
            self.assertTrue(COMPOSE._change_pins(self.route, self.jobs, ["worker=claude"])["changed"])
        self.assertEqual(self.route["selection_pins"]["worker"]["harness"], "codex")   # sealed bytes kept
        self.assertEqual(RA.sealed_pin_harness(self.route, worker_type="review"), "claude")
        self.target_harness = "claude"
        receipt = self.start()
        self.assertEqual(receipt["state"], "running", receipt)
        self.assertEqual(self.rows()[self.replacement_id(original)][1]["harness"], "claude")

    def test_a_pinned_refused_owner_runs_again_after_its_pin_moves(self):
        # The same settled no-alternative refusal: the adapter's registration admits the exact claim again.
        self.reseed(note="dead-runtime-error", failure_class="runtime", provider_failure_kind="cyberPolicy",
                    model="fixture-model", harness="codex")
        self.route["selection_pins"] = {"contract_version": 1, "owner": {"harness": "codex"}}
        refused = subprocess.CompletedProcess([], 65, "check=failed\nreason=provider-refusal-no-alternative\n", "")
        self.assertEqual(self.start(run=lambda command, **_: self.calls.append(command) or refused)["reason"],
                         "provider-refusal-no-alternative")
        self.route["selection_pins"] = {"contract_version": 1, "owner": {"harness": "claude"}}
        self.target_harness = "claude"
        result = self.start()
        self.assertEqual(result["state"], "running", result)
        self.assertEqual(self.rows()[self.replacement_id()][1]["harness"], "claude")

    def test_a_second_refusal_in_a_row_returns_to_the_parent(self):
        original = self.seed_refused_unit("codex")
        self.target_harness = "claude"
        self.assertEqual(self.start()["state"], "running")
        successor = self.replacement_id(original)
        self.set_status(successor, "done", **{**self.REFUSED, "provider_failure_kind": "refusal",
                                              "model": "fixture-claude", "launch_started": "1"})
        self.statuses[successor] = dict(verdict="FAIL", completion_proven=False, marker=None, marker_digest=None)
        receipt = self.start()
        self.assertEqual(receipt["state"], "needs-attention", receipt)
        self.assertIn("automatic-replacement-exhausted", json.dumps(receipt))
        self.assertIn("refused by its provider (refusal)", receipt["next_step"])
        self.assertEqual(len(self.calls), 1)   # never back to the first refused harness

    RESET = {"label": "fixture-reset", "until_epoch": 4070908800}

    def test_a_refused_unit_review_does_not_wait_for_the_refused_harness_to_reset(self):
        # Codex refused the review and is at a usage limit too: its reset would only bring the same refusal back.
        import shutil
        refused = subprocess.CompletedProcess([], 65, "check=failed\nreason=provider-refusal-no-alternative\n", "")
        for pin in ("", "codex"):
            with self.subTest(pin=pin), mock.patch("dispatch_capacity_evidence.harness_hold",
                                                   side_effect=lambda jobs, harness, **_: self.RESET if harness == "codex" else None):
                shutil.rmtree(R._directory(self.jobs), ignore_errors=True)
                original = self.seed_refused_unit("codex")
                self.route["selection_pins"] = {"contract_version": 1, "worker": {"harness": pin}} if pin else {}
                self.target_harness = "claude"
                receipt = self.start(run=(lambda command, **_: refused) if pin else None)
                if pin:   # a pinned refused pair is not moved: the parent is told how to move the pin, not to wait
                    self.assertEqual((receipt["state"], receipt["reason"]),
                                     ("needs-attention", "provider-refusal-no-alternative"), receipt)
                    self.assertIn("--pin worker=", receipt["next_step"])
                else:
                    self.assertEqual(receipt["state"], "running", receipt)
                    self.assertEqual(self.rows()[self.replacement_id(original)][1]["harness"], "claude")

    def test_a_refused_unit_review_waiting_for_its_replacements_harness_says_it_was_refused(self):
        self.seed_refused_unit("codex")
        none_free = subprocess.CompletedProcess([], 64, "check=failed\nreason=no-eligible-candidate\n"
                                                "configured_candidates=claude\n", "")
        with mock.patch("dispatch_capacity_evidence.harness_hold",
                        side_effect=lambda jobs, harness, **_: self.RESET if harness == "claude" else None):
            receipt = self.start(run=lambda command, **_: self.calls.append(command) or none_free)
        self.assertEqual((receipt["state"], receipt["reason"], receipt["harness"]),
                         ("waiting-capacity", "unit-capacity-wait", "claude"), receipt)
        self.assertTrue(receipt["next_step"].startswith(
            "The unit worker was refused by its provider (cyberPolicy); the harness for its replacement is at a "
            "usage limit. The same route can continue"), receipt)

    def test_nested_unit_wait_returns_only_to_live_caller(self):
        aid = self.seed_unit(caller_attempt_id="att-caller")
        self.seed_owner("att-caller", note="", failure_class="")
        self.set_status("att-caller", "running")
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_ATTEMPT_ID": "att-caller", "AGENT_DISPATCH_CHILD": "1"}), \
                mock.patch.object(D, "_parent_liveness_evidence", return_value=(False, "exited", None)):
            result = self.start()
            self.assertEqual(result["reason"], "replacement-parent-not-live", result)
            # A refusal before any claim keeps its own instruction and promises nothing about a launch.
            step = result["replacement_attention"][0]
            self.assert_main_instruction(result, "replacement-parent-not-live", step.get("retry_when")
                                         or step.get("next_step") or "Inspect the unit recovery receipt before "
                                         "continuing this route.")
        self.assertEqual((self.calls, self.claims()), ([], []))
        with mock.patch.dict(os.environ, {"AGENT_DISPATCH_ATTEMPT_ID": "att-caller", "AGENT_DISPATCH_CHILD": "1"}), \
                mock.patch.object(D, "_parent_liveness_evidence", return_value=(True, "live", None)):
            result = self.start()
            self.assertEqual(result["state"], "running", result)
            successor = self.replacement_id(aid)
            self.assertEqual(self.rows()[successor][1]["caller_attempt_id"], "att-caller")
            self.set_status(successor, "done", failure_class="pass")
            self.ready = True
            with mock.patch.object(W, "_unit_summary", return_value={"summary": "nested result"}), \
                    mock.patch.object(W, "_outcome", return_value={"classification": "success"}):
                self.assertEqual(self.start(wait=True)["summary"], "nested result")
        self.assertEqual(len(self.calls), 1)

    # -- 6: only an explicit start launches a capacity replacement -------------------
    def _state_files(self):
        base = R._directory(self.jobs)
        return sorted(str(p.relative_to(base)) for p in base.rglob("*") if p.is_file())

    def test_capacity_replacement_launches_only_from_explicit_start(self):
        self.route["selection_pins"] = {"owner": {"harness": "claude"}}
        self.set_limit("att-owner", FREE)
        # (a) the limit has lifted, but a supervisor/rewake tick does not launch
        before = self._state_files()
        for check in (None, lambda *_: True):
            effective, lineage, attention = R.advance_batch(
                self.jobs, {"att-owner"}, authority_check=check, run=self.launcher)
            self.assertEqual((effective, lineage), ({"att-owner"}, []))
            self.assertEqual([a["reason"] for a in attention], ["replacement-capacity-wait"])
        self.assertEqual((self.calls, self.claims(), self._state_files()), ([], [], before))
        # (b) one start does
        self.assertEqual(self.start()["state"], "running")
        first = self.replacement_id()
        # the launched replacement is left alone by automatic ticks: no attention, no new launch
        launched = len(self.calls)
        effective, lineage, attention = R.advance_batch(
            self.jobs, {"att-owner"}, authority_check=lambda *_: True, run=self.launcher)
        self.assertEqual(attention, [])
        self.assertEqual(len(lineage), 1)
        self.assertEqual(len(self.calls), launched)
        # (c) the replacement stops at a limit as well: waits while limited, then resumes as a new family
        self.set_status(first, "done", note="dead-capacity", failure_class="capacity", launch_claimed="1")
        self.set_limit(first, LIMITED)
        waiting = self.start()
        self.assertEqual(waiting["state"], "waiting-capacity", waiting)
        self.assertEqual(len(self.claims()), 1)
        self.set_limit(first, FREE)
        self.assertEqual(self.start()["state"], "running")
        second = self.replacement_id(first)
        self.assertEqual(len(self.claims()), 2)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.rows()[second][1]["automatic_retry_of"], first)
        # (d) with no hold evidence left, repeated automatic ticks still launch nothing
        self.set_status(second, "done", note="dead-capacity", failure_class="capacity", launch_claimed="1")
        self.set_limit(second, "resets nothing we can read")
        with mock.patch("dispatch_capacity_evidence.harness_hold", return_value=None):
            for _ in range(3):
                for attempts in ({"att-owner"}, {first}, {second}):
                    _, _, attention = R.advance_batch(self.jobs, attempts, authority_check=lambda *_: True,
                                                      run=self.launcher)
                    self.assertEqual([a["reason"] for a in attention if a["source_attempt_id"] == second],
                                     ["replacement-capacity-wait"] * (second in attempts))
        self.assertEqual((len(self.calls), len(self.claims())), (2, 2))


if __name__ == "__main__":
    unittest.main()
