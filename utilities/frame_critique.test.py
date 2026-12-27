#!/usr/bin/env python3
"""Exercise the real frame start and scope with a private launcher and synthetic workers."""
from __future__ import annotations

import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(__file__), "../tools/run-tests.py"),
                            "--direct-run", sys.executable, *sys.orig_argv[1:]])

from concurrent.futures import ThreadPoolExecutor
import importlib.util
import json
from pathlib import Path
import subprocess
import threading
from types import SimpleNamespace
import unittest
from unittest import mock

import frame_critique as C
from dispatch_headless_main import resolve_launch_models
import work_start as W
import unit_continue
from capability_route_completion import _publish_completion_locked
from dispatch_contract import process_namespace_identity
from dispatch_parent_completion import resolve_parent_completion_delivery, validate_interactive_parent_launch

spec = importlib.util.spec_from_file_location("critique_framed_fixture", Path(__file__).with_name("framed_start.test.py"))
F = importlib.util.module_from_spec(spec)
spec.loader.exec_module(F)

CHOICE = "Cross-critique: state-schema | keep dual reads or migrate; rollback needs a state restore"
PARTIES = (("claude", "opus", "max"), ("codex", "gpt-6-astra", "high"),
           ("opencode", "openai/gpt-6-sol", "high"))


class FrameCritiqueTest(F.F.FramedBase):
    def setUp(self):
        super().setUp()
        self.cwd = Path(self._tmp.name) / "source"
        self.cwd.mkdir()
        evidence = {"tuples": [{**F.T.nested("claude", child), "checked_worktree": str(self.cwd)}
                               for child in ("codex", "opencode")]}
        candidates = F.T.registered_headless()
        candidates["candidates"].append({**candidates["candidates"][0], "harness": "opencode"})
        self.route, self.path = self.admitted(cwd=self.cwd, dispatch_evidence=evidence,
                                             registered_headless_evidence=candidates)
        self.output = self.begin_cycle(self.path)
        self.directory = self.output / C.DIRECTORY / self.route["route_id"]
        self.launches, self.calls = [], []
        self.lock = threading.Lock()
        self.namespace = process_namespace_identity()
        os.environ.update(CODEX_THREAD_ID="parent", AGENT_DISPATCH_CALLER_HARNESS="codex")
        self.addCleanup(setattr, W, "_ROUTE_MODULE", W._ROUTE_MODULE)
        W._ROUTE_MODULE = F.R
        for module, name, value in (
            (C, "select_launch_lifecycle", lambda: C.DETACHED),
            (W, "end_with_test", lambda _child: None),
            (C, "subprocess", SimpleNamespace(Popen=self.schedule, DEVNULL=subprocess.DEVNULL)),
            (W, "_outcome", lambda _jobs, aid: {"attempt_id": aid, "classification": "success"}),
            (W, "join_selected_attempts", lambda **_kw: {"state": "ready"}),
            (C, "join_selected_attempts", lambda **_kw: {"state": "ready"}),
        ):
            patch = mock.patch.object(module, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        for target, options in (
            ("work_start.default_parent_session_id", {"return_value": "parent"}),
            ("dispatch_replacement.advance_batch", {"side_effect": lambda _jobs, aids, **_kw: (aids, [], [])}),
        ):
            patch = mock.patch(target, **options)
            patch.start()
            self.addCleanup(patch.stop)
        for name in ("proposal_readiness", "_compose_readiness"):
            patch = mock.patch.object(F.R, name, return_value={"tuples": evidence["tuples"], **candidates})
            patch.start()
            self.addCleanup(patch.stop)

    def schedule(self, command, **_kwargs):
        with self.lock:
            self.launches.append(command)
        return object()

    def _row(self, route, node, aid, harness, model, effort, **extra):
        return {"attempt_schema_version": "2", "registered_worker": "1", "dispatch_depth": "1",
                "transport": "headless", "execution_surface": "registered-headless",
                "fallback_hop": "same-harness-headless", "launch_started": "1", "parent_sid": "parent",
                "capability": route["capability"], "unit": node["unit"], "worker_type": node["worker_type"],
                "route_file": str(self.path), "route_id": route["route_id"], "route_hash": route["route_hash"],
                "route_node": node["id"], "attempt_id": aid, "artifact_root": route["artifact_root"],
                "harness": harness, "model": model, "effort": effort, "note": "completed-marker",
                "failure_class": "pass", "launch_outcome": "reaped-before-publish",
                "pid_ns": self.namespace, "pid_observer_ns": self.namespace, **extra}

    def append_row(self, meta, status="done"):
        with self.lock, self.jobs.open("a") as stream:
            values = ",".join(f"{key}={value}" for key, value in meta.items())
            stream.write(f"2026-11-30T00:00:00Z\t{status}\tfixture\t{self.cwd}\tfixture\t{values}\n")

    def make_drafts(self, parties=PARTIES[:2], *, choices=(CHOICE, CHOICE), status="done", resumable=False):
        for index, (node, (harness, model, effort)) in enumerate(zip(self.route["nodes"], parties)):
            name = node["id"]
            path = self.output / "shards" / name / "direction-brief.md"
            path.parent.mkdir(parents=True)
            leg = {**F.DIRECT, "done_when": [f"validate migration option {index}"]}
            text = F.brief([leg], summary=f"Option {index}",
                           tail=f"\n{choices[index]}\n\nPrivate first draft {name}.\n")
            path.write_text(text, encoding="utf-8")
            aid = W.attempt_id(self.route, name)
            meta = self._row(self.route, node, aid, harness, model, effort)
            if resumable and harness == "claude":
                home = self.cwd / "worker-home"
                session = home / "projects/fixture/old-session.jsonl"
                session.parent.mkdir(parents=True)
                session.write_text("{}\n")
                meta.update(runtime_home=str(home), session_id="old-session")
            self.append_row(meta, status if index else "done")
            _publish_completion_locked(self.route, node, name, path, attempt_id=aid,
                                       attempt_metadata=meta, jobs=self.jobs)
        return [self.output / "shards" / name / "direction-brief.md" for name in C.FRAME_PAIR]

    def start(self, **kwargs):
        receipt = W.start_work(self.route, self.path, self.jobs, **kwargs)
        self.assertNotEqual(receipt["state"], "needs-attention", (receipt.get("reason"), receipt.get("detail")))
        return receipt

    def fake_provider(self, barrier=None, partial=None, refused=None, after_launch=None):
        def run(command, *, timeout, stop_when, **kwargs):
            value = lambda flag: command[command.index(flag) + 1]
            child_path = Path(value("--route-evidence"))
            child = json.loads(child_path.read_text())
            aid, origin = value("--attempt-id"), value("--continues-attempt-id")
            assignment = value("--prompt-text")
            pin = child["selection_pins"]["worker"]
            harness, model = pin["harness"], pin["model"]
            self.assertEqual(child["capability"], "unit")
            self.assertEqual(child["nodes"][0]["write_scope"], ["units/unit/**"])
            self.assertIn("--launch-lifecycle=foreground-scoped", command)
            self.assertGreater(float(value("--foreground-timeout")), 0)
            self.assertLessEqual(float(value("--foreground-timeout")), C.SECONDS)
            self.assertGreater(timeout, 0)
            args = SimpleNamespace(capability="unit", unit="general/explore", route_file=str(child_path),
                                   continues_attempt_id=origin, jobs=self.jobs, parent_harness="codex",
                                   parent_session_id="parent", action="start", dispatch_depth=1,
                                   execution_surface="registered-headless", registered_worker=True)
            self.assertTrue(unit_continue.frame_reply_origin(args))
            args.parent_completion_delivery = resolve_parent_completion_delivery(args)
            self.assertEqual(args.parent_completion_delivery, "poll-fallback")
            validate_interactive_parent_launch(args)
            # A provider substitution is refused by the shared launch code before the model runs.
            fake_adapter = SimpleNamespace(
                __file__=str(F.R.ROOT / "adapters" / harness / "bin/dispatch-headless.py"),
                resolve_model_settings=lambda _: {"model": "unrelated-model"},
                fail=lambda reason, code, **_kw: (reason, code))
            self.assertEqual(resolve_launch_models(fake_adapter, args, model_error_fields={}),
                             ("frame-reply-model-unavailable", 65))
            plan = unit_continue.session_plan(self.jobs, origin, harness)
            with self.lock:
                self.calls.append((harness, model, json.loads(assignment.split("\n\n", 1)[1]), aid))
            if barrier is not None:
                barrier.wait(timeout=12)
            if after_launch is not None:
                after_launch(harness, stop_when)
            if stop_when():
                return subprocess.CompletedProcess(command, 143, "", "")
            if refused == harness:
                return subprocess.CompletedProcess(command, 65, "check=failed\nreason=fixture-refused\n", "")
            note = "Status: partial\n" if partial == harness else ""
            output = F.P.prepare_route_artifact_env(child_path, start=True, jobs=self.jobs)["AGENT_ARTIFACT_OUTPUT_DIR"]
            report = Path(output) / "units/unit/report.md"
            report.parent.mkdir(parents=True)
            report.write_text(note + "Keep the dual read. It fails after the old writer returns. Evidence: state.py:7.\n")
            log = child_path.with_suffix(".jsonl")
            handoff = f"artifact: {report}\nverdict: PASS\nblocker: none"
            if harness == "codex":
                events = [{"type": "item.completed", "item": {"type": "agent_message", "text": handoff}},
                          {"type": "turn.completed"}]
            elif harness == "opencode":
                events = [{"type": "text", "part": {"type": "text", "text": handoff}},
                          {"type": "step_finish", "part": {"type": "step-finish", "reason": "stop"}}]
            else:
                events = [{"type": "result", "subtype": "success", "result": handoff}]
            log.write_text("".join(json.dumps(event) + "\n" for event in events))
            meta = self._row(child, child["nodes"][0], aid, harness, model, pin["effort"],
                             continues_attempt_id=origin, session=plan.row_value, log_file=str(log))
            self.append_row({**meta, "route_file": str(child_path)})
            return subprocess.CompletedProcess(command, 0, "registered=1\n", "")
        return run

    def run_pair(self, hold=None, **kwargs):
        with mock.patch.object(C, "run_forwarding_termination", side_effect=self.fake_provider(**kwargs)), \
                mock.patch("dispatch_capacity_evidence.harness_hold", side_effect=lambda _jobs, harness, **_kw:
                           {"label": "fixture limit"} if hold == harness else None):
            C._run(self.path, self.jobs)
        return json.loads((self.directory / "results.json").read_text())

    def test_automatic_top_replies_are_refused_by_the_dispatch_adapters(self):
        from model_config import resolve_config
        from model_profile import resolve_declared_top

        adapters, parties = {}, []
        for harness in ("claude", "codex"):
            spec = importlib.util.spec_from_file_location(
                f"frame_reply_{harness}", F.R.ROOT / "adapters" / harness / "bin/dispatch-headless.py")
            adapter = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(adapter)
            adapters[harness] = adapter
            top = resolve_declared_top(harness, resolve_config(harness, source_root=F.R.ROOT)[0])
            parties.append((harness, top["model"], top["budget"]))
        self.make_drafts(parties)
        self.assertEqual(self.start()["state"], "needs-interview")
        self.assertEqual(len(self.launches), 1)
        checked = {}

        def resolve(command, **_kwargs):
            route_file = command[command.index("--route-evidence") + 1]
            child = json.loads(Path(route_file).read_text())
            node = child["nodes"][0]
            harness = child["selection_pins"]["worker"]["harness"]
            adapter = adapters[harness]
            args = SimpleNamespace(model_profile=node["model_profile"], registered_worker=True,
                dispatch_depth=node["dispatch_depth"], worker_type=node["worker_type"],
                route_file=route_file, route_node=node["id"], inherit_model_settings=False,
                model_role=node["role"], model=None, effort=None, reasoning=None, capacity_retry=0)
            try:
                adapter.resolve_model_settings(args)
            except adapter.ModelSelectionError as exc:
                checked[harness] = exc.reason
                return subprocess.CompletedProcess(command, 64, f"check=failed\nreason={exc.reason}\n", "")
            checked[harness] = "accepted"
            return subprocess.CompletedProcess(command, 0, "", "")

        with mock.patch.object(C, "run_forwarding_termination", side_effect=resolve), \
                mock.patch("dispatch_capacity_evidence.harness_hold", return_value=None):
            C._run(self.path, self.jobs)
        self.assertEqual(checked, dict.fromkeys(adapters, "headless-main-session-only-model"))
        results = json.loads((self.directory / "results.json").read_text())
        self.assertEqual({reply["state"] for reply in results.values()}, {"headless-main-session-only-model"})

    def test_start_schedules_once_and_both_original_models_read_only_the_bound_pair(self):
        drafts = self.make_drafts(resumable=True)
        original = [path.read_bytes() for path in drafts]
        initial_marker = [p.read_bytes() for p in sorted(C.completion_dir(self.route["route_id"], jobs=self.jobs).glob("*.json"))]
        prompt = W.frame_task_text(self.route)
        self.assertNotIn("Private first draft", prompt)
        self.assertNotIn("gpt-6-astra", prompt)
        self.assertNotIn("Post-draft frame cross-critique", prompt)
        with ThreadPoolExecutor(2) as pool:
            receipts = list(pool.map(lambda _: self.start(), range(2)))
        self.assertEqual([receipt["state"] for receipt in receipts], ["needs-interview", "needs-interview"])
        self.assertEqual(len(self.launches), 1)
        receipt, = [item for item in receipts if "frame_critique" in item]
        self.assertEqual(receipt["frame_critique"]["reports"], [])
        self.assertEqual(receipt["frame_interview"]["interview_template"], receipts[0]["interview_template"])
        results = self.run_pair(barrier=threading.Barrier(2))
        self.assertEqual([results[name]["state"] for name in C.FRAME_PAIR], ["answered", "answered"], results)
        for _harness, _model, prompt_drafts, aid in self.calls:
            own, peer = prompt_drafts["own"], prompt_drafts["peer"]
            self.assertNotEqual(own["node"], peer["node"])
            self.assertEqual(own["text"], Path(own["path"]).read_text())
            self.assertEqual(peer["text"], Path(peer["path"]).read_text())
            self.assertEqual(own["model"], _model)
            result = (self.directory / f"{own['node']}.md").read_text()
            self.assertIn(aid, result)
            session = "resumed" if _harness == "claude" else "fresh:session-missing"
            self.assertIn(f'"session": "{session}"', result)
        self.assertEqual([path.read_bytes() for path in drafts], original)
        self.assertEqual([p.read_bytes() for p in sorted(C.completion_dir(self.route["route_id"], jobs=self.jobs).glob("*.json"))],
                         initial_marker)
        self.assertEqual(self.start()["interview_template"], receipt["interview_template"])
        self.assertEqual(len(self.launches), 1)
        from tools.fleet import route_visibility
        description = route_visibility.describe(self.route)
        reports = C.display(self.route)["reports"]
        self.assertEqual([link["path"] for link in description["links"] if link["label"] == "critique"], reports)
        self.assertIn(("critique", "frame-alternative.md", "dim"), route_visibility.detail_lines(description))

    def test_open_code_can_return_partial_and_another_author_can_be_refused(self):
        self.make_drafts(parties=PARTIES[1:])
        first = self.start()
        self.assertEqual(first["state"], "needs-interview")
        self.assertEqual(first["frame_critique"]["reports"], [])
        results = self.run_pair(barrier=threading.Barrier(2), partial="opencode", refused="codex")
        self.assertEqual(results["frame"]["state"], "fixture-refused", results)
        self.assertEqual(results["frame-alternative"]["state"], "partial", results)
        references = C.display(self.route)["reports"]
        self.assertEqual([Path(path).name for path in references], ["frame-alternative.md"])
        before = self.jobs.read_bytes()
        for _ in range(2):
            reopened = self.start()
            self.assertEqual(reopened["state"], "needs-interview")
            self.assertEqual(reopened["frame_critique"], {"reports": references})
            self.assertIn("read the reports in frame_critique.reports", reopened["next_step"])
            self.assertEqual(reopened["interview_template"], first["interview_template"])
        self.assertEqual(len(self.launches), 1)
        self.assertEqual(len(self.calls), 2)
        self.assertEqual(self.jobs.read_bytes(), before)
        self.assertEqual(C._gate_status(self.route, self.jobs), "not-raised")

    def test_fleet_references_are_not_synthesis_inputs_when_late_or_bound_to_another_draft(self):
        self.make_drafts()
        first = self.start()
        self.run_pair()
        ready = self.start()
        self.assertEqual(len(ready["frame_critique"]["reports"]), 2)
        wrong_draft = self.directory / "frame-alternative.md"
        late = self.directory / "frame.md"
        wrong_draft.write_bytes(wrong_draft.read_bytes().replace(b'"sha256": "', b'"sha256": "old-'))
        self.assertEqual(self.start()["frame_critique"]["reports"], [str(late)])
        late.write_bytes(late.read_bytes().replace(b'"reference_only": false', b'"reference_only": true'))
        reopened = self.start()
        self.assertNotIn("frame_critique", reopened)
        self.assertEqual(reopened["interview_template"], first["interview_template"])
        self.assertEqual(C.display(self.route)["reports"], [str(late), str(wrong_draft)])
        self.assertEqual(len(self.launches), 1)

    def test_saved_interview_blocks_new_synthesis_evidence_before_gate_registration(self):
        self.make_drafts()
        self.start()
        self.run_pair(hold="codex")
        self.assertTrue(self.start()["frame_critique"]["reports"])
        saved = self.output / "shards/frame/round-1/interview.json"
        saved.parent.mkdir()
        saved.write_text('{"round": 1}\n')
        reopened = self.start()
        self.assertEqual(reopened["state"], "needs-interview")
        self.assertNotIn("frame_critique", reopened)
        self.assertEqual(saved.read_text(), '{"round": 1}\n')
        self.assertEqual(C._gate_status(self.route, self.jobs), "not-raised")
        self.assertEqual(len(self.launches), 1)

    def test_old_briefs_without_a_candidate_use_the_same_choices(self):
        self.make_drafts(choices=(CHOICE, ""))
        self.assertEqual(self.start()["state"], "needs-interview")
        self.assertEqual(self.launches, [])

    def test_a_provider_alias_of_the_same_model_does_not_open_a_round(self):
        self.make_drafts(parties=(PARTIES[1], ("opencode", "openai/gpt-6-astra", "high")))
        self.assertEqual(self.start()["state"], "needs-interview")
        self.assertEqual(self.launches, [])

    def test_replaced_bytes_do_not_participate(self):
        drafts = self.make_drafts()
        drafts[1].write_text(drafts[1].read_text() + "New bytes\n")
        self.assertIsNone(C.offer(self.route, self.path, self.jobs, {W.attempt_id(self.route, n) for n in C.FRAME_PAIR}))
        self.assertEqual(self.launches, [])

    def test_terminal_looking_brief_cannot_substitute_for_a_completed_attempt(self):
        self.make_drafts(status="open")
        self.assertIsNone(C.offer(self.route, self.path, self.jobs, {W.attempt_id(self.route, n) for n in C.FRAME_PAIR}))
        self.assertEqual(self.launches, [])

    def test_expired_round_never_relaunches_on_restart(self):
        self.make_drafts()
        self.start()
        case_path = self.directory / "round.json"
        case = json.loads(case_path.read_text())
        case["deadline"] = 1.0
        case_path.write_text(json.dumps(case))
        self.assertEqual(set(item["state"] for item in self.run_pair().values()), {"expired"})
        self.assertEqual(self.start()["state"], "needs-interview")
        self.assertEqual(len(self.launches), 1)
        self.assertEqual(self.calls, [])

    def test_frame_correction_still_reaches_interview_and_stops_stale_advice(self):
        from dispatch_owner_input import frame_input

        self.make_drafts()
        first = self.start()
        self.assertEqual(first["state"], "needs-interview")
        self.assertEqual(frame_input(self.route, "Keep a rollback copy.", jobs=self.jobs)["state"], "frame-stored")
        corrected = self.start()
        self.assertIn("Keep a rollback copy.", corrected["interview_template"]["brief"]["constraints"])
        self.assertNotIn("frame_critique", corrected)
        self.assertEqual({row["state"] for row in self.run_pair().values()}, {"frame-revised"})
        self.assertEqual(len(self.launches), 1)
        self.assertEqual(self.calls, [])

    def test_a_closed_frame_cancels_its_pending_critique(self):
        self.make_drafts()
        self.start()
        F.R.close_route(self.route, self.path, summary="fixture cancel", jobs=self.jobs)
        self.assertEqual({row["state"] for row in self.run_pair().values()}, {"cancelled"})
        self.assertEqual(self.calls, [])

    def test_a_capacity_hold_uses_only_the_available_author(self):
        self.make_drafts()
        self.start()
        results = self.run_pair(hold="claude")
        self.assertEqual(results["frame"]["state"], "capacity")
        self.assertEqual(results["frame-alternative"]["state"], "answered", results)
        self.assertEqual([call[0] for call in self.calls], ["codex"])
        self.assertEqual(self.start()["state"], "needs-interview")
        self.assertEqual(len(self.launches), 1)

    def test_cancelling_running_replies_does_not_reopen_the_frame(self):
        self.make_drafts()
        self.start()
        ready = threading.Barrier(3)
        cancelled = threading.Event()

        def after_launch(_harness, stop):
            ready.wait(timeout=12)
            self.assertTrue(cancelled.wait(timeout=15))
            self.assertEqual(stop(), "cancelled")

        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(self.run_pair, after_launch=after_launch)
            try:
                ready.wait(timeout=12)
                outcome, _ = F.R.close_route(self.route, self.path, summary="fixture stop", jobs=self.jobs)
                self.assertIs(outcome["terminal_gate_proven"], False)
                self.assertFalse(pending.done())
            finally:
                cancelled.set()
            results = pending.result(timeout=20)
        self.assertEqual({row["state"] for row in results.values()}, {"cancelled"}, results)
        self.assertEqual(C.display(self.route)["reports"], [])

    def test_cancellation_preserves_a_reply_that_already_completed(self):
        self.make_drafts()
        self.start()

        def cancel_at_join(**_kwargs):
            F.R.close_route(self.route, self.path, summary="fixture stop", jobs=self.jobs)
            return {"state": "interrupted", "stop_reason": "cancelled"}

        with mock.patch.object(C, "join_selected_attempts", side_effect=cancel_at_join):
            results = self.run_pair(hold="codex")
        self.assertEqual(results["frame"]["state"], "answered", results)
        self.assertIn('"reference_only": true', (self.directory / "frame.md").read_text())

    def test_choice_can_finish_while_the_critique_is_running(self):
        self.make_drafts()
        first = self.start()
        rid = self.route["route_id"]
        interview = {**first["interview_template"], "schema": F.FI.SCHEMA, "route_id": rid, "round": 1,
                     "understanding": "Compare two migration approaches for existing state.",
                     "brief": {"problem": "The old writer persists state.", "outcome": "The new writer can be rolled back.",
                               "affected": "Existing installations.", "constraints": "Keep user approvals.", "open": ""},
                     "questions": [{"id": F.FI.ROUTE_QUESTION_ID, "topic": "Direction",
                                    "question": "Which direction should we use?", "kind": "choice",
                                    "options": [{"label": "Keep dual reads", "means": "Keep dual reads through rollback.",
                                                 F.FI.PROPOSAL_MARK: "frame"},
                                                {"label": "Migrate records", "means": "Save records before converting.",
                                                 F.FI.PROPOSAL_MARK: "frame-alternative"}],
                                    "recommended": 0, "why": "Rollback affects all existing installations."}]}
        answer = {**F.FI.answers_template(interview), "actor_kind": "user", "understanding_confirmed": True,
                  "answers": {F.FI.ROUTE_QUESTION_ID: {"choice": 1, "note": ""}}}
        ipath, apath = self.cwd / "interview.json", self.cwd / "answers.json"
        ipath.write_text(json.dumps(interview))
        apath.write_text(json.dumps(answer))
        ready = threading.Barrier(3)
        finished_selection = threading.Event()

        def after_launch(_harness, _stop):
            ready.wait(timeout=12)
            self.assertTrue(finished_selection.wait(timeout=30))

        with ThreadPoolExecutor(1) as pool:
            pending = pool.submit(self.run_pair, after_launch=after_launch)
            try:
                ready.wait(timeout=12)
                selected = self.start(interview=ipath, answers=apath)
                self.assertEqual(selected["state"], "inline", (selected.get("reason"), selected.get("detail")))
                self.assertFalse(pending.done())
                self.assertNotIn("frame_critique", selected)
                decision = self.output / F.RP.RECORD_RELATIVE
                before = decision.read_bytes()
            finally:
                finished_selection.set()
            results = pending.result(timeout=20)
        self.assertEqual({row["state"] for row in results.values()}, {"answered"}, results)
        self.assertEqual(decision.read_bytes(), before)
        self.assertEqual(F.RP.read_record(decision)["decision"]["selected"], "Migrate records")
        for reference in C.display(self.route)["reports"]:
            self.assertIn('"reference_only": true', Path(reference).read_text())


if __name__ == "__main__":
    unittest.main()
