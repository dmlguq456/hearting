#!/usr/bin/env python3
"""Direct inline finish by route shape: unstarted, non-git, publication, route-plan and legacy."""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import json
import os
from pathlib import Path
import subprocess
import sys
import unittest
import unittest.mock
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))
import artifact_lifecycle  # noqa: E402
import artifact_producer  # noqa: E402
import inline_finish  # noqa: E402
from inline_finish_fixture import CAP, InlineFinishFixture  # noqa: E402
from split_module_fixture import patch_split  # noqa: E402


class UnstartedInlineFinishTest(unittest.TestCase):
    """A direct route whose start was interrupted: finish prepares its own cycle."""

    def setUp(self):
        self.fixture = InlineFinishFixture()
        self.fixture.started = False
        self.fixture.setUp()
        self.addCleanup(self.fixture.tearDown)

    def _fixture(self, *, started):
        fixture = InlineFinishFixture()
        fixture.started = started
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        return fixture

    @staticmethod
    def _state(fixture):
        return json.loads((fixture.root / ".runtime/inline-finish/v1" /
                           fixture.route["route_id"] / "finish.json").read_text(encoding="utf-8"))

    @staticmethod
    def _state_path(fixture):
        return (fixture.root / ".runtime/inline-finish/v1" /
                fixture.route["route_id"] / "finish.json")

    @staticmethod
    def _cycle_dir(fixture, cycle_id):
        record = artifact_producer.read_cycle_record(fixture.root, cycle_id)
        return artifact_producer.cycle_dir(
            fixture.root, record["campaign_id"], record["cycle_id"], record)

    def _copy(self, fixture, state):
        return self._cycle_dir(fixture, state["intent"]["cycle_id"]) / "artifacts" / state["intent"]["evidence_path"]

    @staticmethod
    def _copies(fixture):
        record = artifact_producer.route_cycle_for(fixture.root, fixture.route)
        if record is None:
            return []
        directory = UnstartedInlineFinishTest._cycle_dir(fixture, record["cycle_id"]) / "artifacts/finish-evidence"
        return sorted(directory.glob("*")) if directory.is_dir() else []

    @staticmethod
    def _url_locator(url):
        return ("finish-evidence/" + inline_finish._digest(("url\0" + url).encode())[:16] + ".url")

    def test_unstarted_route_finishes_once_with_a_pr_url(self):
        fixture = self.fixture
        url = "https://github.com/example/repo/pull/897"
        fixture.command[fixture.command.index("--evidence") + 1] = url
        fixture.env.pop("AGENT_DISPATCH_JOBS", None)
        fixture.env["XDG_STATE_HOME"] = str(fixture.base / "empty-state")
        first = fixture.finish()
        self.assertEqual(first.returncode, 0, first.stderr + first.stdout)
        self.assertEqual(len(first.stdout.strip().splitlines()), 1, first.stdout)
        receipt = json.loads(first.stdout)
        self.assertEqual(receipt["schema"], "finish_receipt_v1")
        self.assertFalse(receipt["replay"])
        opened = artifact_producer.route_cycle_for(fixture.root, fixture.route)
        self.assertIsNotNone(opened)
        self.assertEqual(artifact_producer.read_cycle_record(fixture.root, opened["cycle_id"])["state"], "sealed")
        state = self._state(fixture)
        rel = self._url_locator(url)
        self.assertEqual(state["intent"]["evidence_path"], rel)
        self.assertEqual(state["intent"]["evidence_sha256"],
                         inline_finish._digest((url + "\n").encode()))
        copy = self._copy(fixture, state)
        self.assertEqual(copy.read_bytes(), (url + "\n").encode())
        manifest = json.loads((self._cycle_dir(fixture, opened["cycle_id"]) / "manifest.json").read_text())
        revisions = [row for row in manifest["artifact_revisions"]
                     if row["locator"]["path"] == "artifacts/" + rel]
        self.assertEqual(len(revisions), 1, manifest["artifact_revisions"])
        self.assertEqual(revisions[0]["content_digest"], "sha256:" + state["intent"]["evidence_sha256"])
        self.assertFalse((fixture.base / "empty-state/hearting/dispatch/jobs.log").exists())
        replay = fixture.finish()
        self.assertEqual(replay.returncode, 0, replay.stderr)
        replay_receipt = json.loads(replay.stdout)
        self.assertTrue(replay_receipt["replay"])
        self.assertEqual({key: value for key, value in replay_receipt.items() if key != "replay"},
                         {key: value for key, value in receipt.items() if key != "replay"})

    def test_unstarted_route_finishes_with_an_outside_file(self):
        fixture = self.fixture
        source = fixture.evidence.read_bytes()
        first = fixture.finish()
        self.assertEqual(first.returncode, 0, first.stderr + first.stdout)
        receipt = json.loads(first.stdout)
        state = self._state(fixture)
        self.assertEqual(state["intent"]["evidence_path"].split("/")[0], "finish-evidence")
        copy = self._copy(fixture, state)
        self.assertEqual(copy.read_bytes(), source)
        self.assertEqual(state["intent"]["evidence_sha256"], inline_finish._digest(source))
        replay = fixture.finish()
        self.assertEqual(replay.returncode, 0, replay.stderr)
        self.assertTrue(json.loads(replay.stdout)["replay"])
        self.assertEqual(json.loads(replay.stdout)["inline_finish_id"], receipt["inline_finish_id"])
        # The recorded copy is the evidence; a vanished original does not change the replay.
        fixture.evidence.unlink()
        again = fixture.finish()
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertTrue(json.loads(again.stdout)["replay"])
        self.assertEqual(json.loads(again.stdout)["inline_finish_id"], receipt["inline_finish_id"])
        self.assertEqual(copy.read_bytes(), source)

    def test_started_route_finishes_with_a_pr_url_or_outside_file(self):
        for kind, value in (("url", "https://github.com/example/repo/pull/897"), ("file", None)):
            with self.subTest(evidence=kind):
                fixture = self._fixture(started=True)
                cycle_id = fixture.cycle["cycle_id"]
                if value is None:
                    outside = fixture.base / "outside-started.md"
                    fixture.evidence.rename(outside)
                    value = str(outside)
                fixture.command[fixture.command.index("--evidence") + 1] = value
                first = fixture.finish()
                self.assertEqual(first.returncode, 0, first.stderr + first.stdout)
                self.assertEqual(artifact_producer.route_cycle_for(
                    fixture.root, fixture.route)["cycle_id"], cycle_id)
                state = self._state(fixture)
                self.assertEqual(state["intent"]["cycle_id"], cycle_id)
                self.assertEqual(state["intent"]["evidence_path"].split("/")[0], "finish-evidence")
                expected = (value + "\n").encode() if kind == "url" else Path(value).read_bytes()
                self.assertEqual(self._copy(fixture, state).read_bytes(), expected)
                self.assertEqual(artifact_producer.read_cycle_record(fixture.root, cycle_id)["state"], "sealed")
                replay = fixture.finish()
                self.assertEqual(replay.returncode, 0, replay.stderr)
                self.assertTrue(json.loads(replay.stdout)["replay"])
                self.assertEqual(json.loads(replay.stdout)["inline_finish_id"],
                                 json.loads(first.stdout)["inline_finish_id"])

    def test_outside_file_drift_after_claim_refuses_then_exact_bytes_resume(self):
        fixture = self.fixture
        source = fixture.base / "drift.md"
        source.write_bytes(b"first evidence\n")
        fixture.command[fixture.command.index("--evidence") + 1] = str(source)
        crashed = fixture.finish("after-claim")
        self.assertNotEqual(crashed.returncode, 0)
        self.assertIn("fault-injected-after-claim", crashed.stderr)
        state = self._state(fixture)
        copy = self._copy(fixture, state)
        held = copy.read_bytes()
        self.assertEqual(held, b"first evidence\n")
        source.write_bytes(b"changed evidence\n")
        drift = fixture.finish()
        self.assertNotEqual(drift.returncode, 0)
        self.assertIn("finish-evidence-drift", drift.stderr)
        self.assertEqual(copy.read_bytes(), held)
        source.write_bytes(b"first evidence\n")
        resumed = fixture.finish()
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertEqual(artifact_producer.read_cycle_record(
            fixture.root, state["intent"]["cycle_id"])["state"], "sealed")

    def test_outside_file_changed_before_claim_replaces_the_copy(self):
        fixture = self.fixture
        source = fixture.base / "before-claim.md"
        source.write_bytes(b"first\n")
        fixture.command[fixture.command.index("--evidence") + 1] = str(source)
        crashed = fixture.finish("before-claim")
        self.assertNotEqual(crashed.returncode, 0)
        self.assertIn("fault-injected-before-claim", crashed.stderr)
        self.assertFalse(self._state_path(fixture).exists())
        self.assertEqual(len(self._copies(fixture)), 1)
        source.write_bytes(b"second\n")
        finished = fixture.finish()
        self.assertEqual(finished.returncode, 0, finished.stderr + finished.stdout)
        state = self._state(fixture)
        self.assertEqual(self._copy(fixture, state).read_bytes(), b"second\n")
        self.assertEqual(state["intent"]["evidence_sha256"], inline_finish._digest(b"second\n"))
        self.assertEqual(artifact_producer.read_cycle_record(
            fixture.root, state["intent"]["cycle_id"])["state"], "sealed")

    def test_outside_symlink_directory_empty_and_unreadable_evidence_refuse_before_intent(self):
        unstarted = self.fixture
        started = self._fixture(started=True)
        real = unstarted.base / "real.md"
        real.write_bytes(b"bytes\n")
        link = unstarted.base / "link.md"
        link.symlink_to(real)
        directory = unstarted.base / "directory"
        directory.mkdir()
        empty = unstarted.base / "empty.md"
        empty.write_bytes(b"")
        cases = (
            ("symlink", str(link), "finish-evidence-not-regular"),
            ("directory", str(directory), "finish-evidence-not-regular"),
            ("empty", str(empty), "finish-evidence-empty"),
            ("missing", str(unstarted.base / "missing.md"),
             "finish-evidence-outside-cycle-or-unreadable"),
            ("other-scheme", "ftp://example.test/x", "finish-evidence-outside-cycle-or-unreadable"),
        )
        for label, target in (("unstarted", unstarted), ("started", started)):
            for case, value, expected in cases:
                with self.subTest(fixture=label, case=case):
                    target.command[target.command.index("--evidence") + 1] = value
                    refused = target.finish()
                    self.assertNotEqual(refused.returncode, 0)
                    self.assertIn(expected, refused.stderr)
                    self.assertFalse(self._state_path(target).exists())
                    self.assertEqual(self._copies(target), [])

    def test_another_url_after_claim_conflicts(self):
        fixture = self.fixture
        first_url = "https://github.com/example/repo/pull/897"
        second_url = "https://github.com/example/repo/pull/898"
        fixture.command[fixture.command.index("--evidence") + 1] = first_url
        self.assertNotEqual(fixture.finish("after-claim").returncode, 0)
        state = self._state(fixture)
        copy = self._copy(fixture, state)
        held = copy.read_bytes()
        fixture.command[fixture.command.index("--evidence") + 1] = second_url
        refused = fixture.finish()
        self.assertNotEqual(refused.returncode, 0)
        self.assertIn("finish-intent-conflict", refused.stderr)
        self.assertEqual(copy.read_bytes(), held)
        second = self._cycle_dir(fixture, state["intent"]["cycle_id"]) / "artifacts" / self._url_locator(second_url)
        self.assertFalse(second.exists())

    def test_cycle_preparation_failure_is_a_typed_refusal_and_the_same_finish_resumes(self):
        fixture = self.fixture
        args = SimpleNamespace(evidence=str(fixture.evidence), summary_file=str(fixture.summary), commit=None)
        with unittest.mock.patch.object(
                artifact_producer, "_begin_waiting_for_admission",
                side_effect=artifact_producer.ProducerError("admission-busy", "held")):
            with self.assertRaisesRegex(inline_finish.InlineFinishError,
                                        "finish-route-cycle-admission-busy"):
                inline_finish.finish(args, fixture.route, fixture.route_file, CAP)
        self.assertFalse(self._state_path(fixture).exists())
        self.assertIsNone(artifact_producer.route_cycle_for(fixture.root, fixture.route))
        resumed = inline_finish.finish(args, fixture.route, fixture.route_file, CAP)
        self.assertEqual(resumed["schema"], "finish_receipt_v1")
        self.assertEqual(artifact_producer.read_cycle_record(
            fixture.root, resumed["cycle_id"])["state"], "sealed")

    def test_entry_scope_preview_is_checked_in_the_cycle_finish_seals(self):
        for started in (False, True):
            with self.subTest(started=started):
                fixture = self._fixture(started=started)
                args = SimpleNamespace(evidence=str(fixture.evidence),
                                       summary_file=str(fixture.summary), commit=None)
                seen = []
                original = CAP._require_entry_scope_review_preview

                def recording(route, node, output):
                    seen.append((dict(node), Path(output)))
                    return original(route, node, output)

                with patch_split(CAP, "_require_entry_scope_review_preview",
                                                side_effect=recording):
                    result = inline_finish.finish(args, fixture.route, fixture.route_file, CAP)
                output = self._cycle_dir(fixture, result["cycle_id"]) / "artifacts"
                self.assertIn(({"id": "one-shot"}, output), seen)
                self.assertEqual(result["schema"], "finish_receipt_v1")

                refused = self._fixture(started=started)
                refused_args = SimpleNamespace(evidence=str(refused.evidence),
                                               summary_file=str(refused.summary), commit=None)
                with patch_split(CAP, "_require_entry_scope_review_preview",
                                                side_effect=ValueError("completion-evidence-unreadable")):
                    with self.assertRaisesRegex(ValueError, "completion-evidence-unreadable"):
                        inline_finish.finish(refused_args, refused.route, refused.route_file, CAP)
                self.assertFalse(self._state_path(refused).exists())
                self.assertEqual(self._copies(refused), [])


class NonGitInlineFinishTest(unittest.TestCase):
    def test_non_git_finish_resumes_after_manifest_crash_without_git_probes(self):
        fixture = InlineFinishFixture()
        fixture.non_git = True
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        fake_bin = fixture.base / "fake-bin"
        fake_bin.mkdir()
        git_path = subprocess.check_output(["which", "git"], text=True).strip()
        calls = fixture.base / "git-calls.log"
        wrapper = fake_bin / "git"
        wrapper.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$GIT_CALL_LOG\"\nexec "
                          + git_path + " \"$@\"\n", encoding="utf-8")
        wrapper.chmod(0o755)
        env = fixture.env.copy()
        env["PATH"] = str(fake_bin) + os.pathsep + env.get("PATH", "")
        env["GIT_CALL_LOG"] = str(calls)
        env["HEARTING_INLINE_FINISH_CRASH_AT"] = "after-manifest"
        crashed = subprocess.run(fixture.command, cwd=fixture.repo, env=env,
                                 capture_output=True, text=True)
        self.assertNotEqual(crashed.returncode, 0)
        self.assertIn("simulated crash after manifest publish", crashed.stderr)
        env.pop("HEARTING_INLINE_FINISH_CRASH_AT")
        resumed = subprocess.run(fixture.command, cwd=fixture.repo, env=env,
                                 capture_output=True, text=True)
        self.assertEqual(resumed.returncode, 0, resumed.stderr + resumed.stdout)
        receipt = json.loads(resumed.stdout)
        self.assertTrue(receipt["replay"])
        outcome = json.loads(CAP.outcome_path(fixture.route_file).read_text(encoding="utf-8"))
        self.assertTrue(outcome["terminal_gate_proven"])
        self.assertIsNone(outcome["head_commit"])
        self.assertIsNone(receipt["commit"])
        self.assertFalse(calls.exists(), calls.read_text(encoding="utf-8") if calls.exists() else "")
        self.assertEqual(artifact_producer.read_cycle_record(fixture.root, fixture.cycle["cycle_id"])["state"],
                         "sealed")

    def test_public_non_git_compose_start_finishes_with_null_head_and_no_git_probe(self):
        fixture = InlineFinishFixture()
        fixture.non_git = True
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        self.assertEqual(fixture.route.get("source_commit"), "unversioned")
        self.assertFalse((fixture.repo / ".git").exists())
        fixture.command.extend(["--commit", "not-a-commit"])
        fake_bin = fixture.base / "fake-bin"
        fake_bin.mkdir()
        git_path = subprocess.check_output(["which", "git"], text=True).strip()
        calls = fixture.base / "git-calls.log"
        git_wrapper = fake_bin / "git"
        git_wrapper.write_text("#!/bin/sh\nprintf '%s\\n' \"$*\" >> \"$GIT_CALL_LOG\"\nexec "
                              + git_path + " \"$@\"\n", encoding="utf-8")
        git_wrapper.chmod(0o755)
        env = fixture.env.copy()
        env["PATH"] = str(fake_bin) + os.pathsep + env.get("PATH", "")
        env["GIT_CALL_LOG"] = str(calls)
        finished = subprocess.run(fixture.command, cwd=fixture.repo, env=env, capture_output=True, text=True)
        self.assertEqual(finished.returncode, 0, finished.stderr + finished.stdout)
        receipt = json.loads(finished.stdout)
        outcome = json.loads(CAP.outcome_path(fixture.route_file).read_text(encoding="utf-8"))
        self.assertTrue(outcome["terminal_gate_proven"])
        self.assertIsNone(outcome["head_commit"])
        self.assertIsNone(receipt["commit"])
        self.assertFalse(calls.exists(), calls.read_text(encoding="utf-8") if calls.exists() else "")
        sealed = artifact_producer.read_cycle_record(fixture.root, fixture.cycle["cycle_id"])
        self.assertEqual(sealed["state"], "sealed")


class SpecInlinePublicationTest(unittest.TestCase):
    def _fixture(self):
        fixture = InlineFinishFixture()
        fixture.CAPABILITY, fixture.CAPABILITY_MODE = "autopilot-spec", "update"
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        prd = fixture.cycle_dir / "artifacts/spec/prd.md"
        prd.parent.mkdir(parents=True, exist_ok=True)
        prd.write_bytes(b"# Official user PRD\n")
        return fixture, prd

    def test_inline_finish_publishes_after_seal_and_replays_without_changing_finish_receipt(self):
        fixture, prd = self._fixture()
        source = prd.read_bytes()
        for fault in ("after-finalize", "after-admission"):
            failed = fixture.finish(fault)
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn("fault-injected-" + fault, failed.stderr)
        first = fixture.finish()
        self.assertEqual(first.returncode, 0, first.stderr)
        receipt = json.loads(first.stdout)
        self.assertEqual(receipt["shared_publication"]["status"], "admitted", receipt)
        state_path = fixture.root / ".runtime/inline-finish/v1" / fixture.route["route_id"] / "finish.json"
        state = state_path.read_bytes()
        outcome = CAP.outcome_path(fixture.route_file).read_bytes()
        manifest = (fixture.cycle_dir / "manifest.json").read_bytes()
        again = fixture.finish()
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(json.loads(again.stdout)["shared_publication"]["shared_reference_revision_id"],
                         receipt["shared_publication"]["shared_reference_revision_id"])
        self.assertEqual(artifact_producer.list_references(fixture.root, "spec")[0]["revisions"],
                         [receipt["shared_publication"]["shared_reference_revision_id"]])
        self.assertEqual(state_path.read_bytes(), state)
        self.assertEqual(CAP.outcome_path(fixture.route_file).read_bytes(), outcome)
        self.assertEqual((fixture.cycle_dir / "manifest.json").read_bytes(), manifest)
        self.assertEqual(prd.read_bytes(), source)
        document = json.loads(manifest)
        primary = next(a["artifact_id"] for a in document["artifacts"] if a["role"] == "primary")
        self.assertEqual(next(r["locator"]["path"] for r in document["artifact_revisions"]
                              if r["artifact_id"] == primary), "artifacts/spec/prd.md")

    def test_inline_missing_prd_reports_publication_pending_without_reopening_finished_work(self):
        fixture, prd = self._fixture()
        prd.unlink()
        done = fixture.finish()
        self.assertEqual(done.returncode, 0, done.stderr)
        receipt = json.loads(done.stdout)
        self.assertEqual(receipt["shared_publication"]["reason"], "official-spec-prd-missing")
        self.assertIn("official-spec-prd-missing", receipt["spec"])            # the summary's own line
        self.assertFalse(prd.exists())
        self.assertEqual(artifact_producer.list_references(fixture.root, "spec"), [])
        outcome = json.loads(CAP.outcome_path(fixture.route_file).read_text())
        self.assertTrue(outcome["terminal_gate_proven"])

    def test_code_inline_finish_without_spec_transaction_has_no_publication_attempt(self):
        fixture = InlineFinishFixture()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)
        with patch_split(artifact_producer, "list_references",
                                       side_effect=AssertionError("unseeded code must not enumerate references")), \
                patch_split(artifact_producer, "admit_shared",
                                          side_effect=AssertionError("unseeded code must not attempt publication")):
            done = fixture.finish()
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        self.assertNotIn("shared_publication", json.loads(done.stdout))
        self.assertNotIn("spec", json.loads(done.stdout))                       # no shared spec in this project
        self.assertEqual(artifact_producer.status(fixture.root)["shared_spec_publications"], [])


class CodeInlinePublicationTest(unittest.TestCase):
    def test_same_route_inline_spec_transaction_publishes_code_authoring_delta(self):
        fixture = InlineFinishFixture()
        fixture.setUp()
        self.addCleanup(fixture.tearDown)

        base_route = CAP.compose_route(
            capability="autopilot-spec", capability_mode="update", shape="direct", graph=None,
            slug="inline-code-spec-base", cwd=fixture.repo, artifact_root=fixture.root,
            campaign_key="inline-code-spec-base", parent_harness="codex", spec_read="fixture",
            drift_verdict="within-spec",
            work_request={"text": "Create the isolated component base.", "owner_harness": "codex"})
        base_binding = artifact_lifecycle.admit_runtime_route(fixture.root, base_route)
        base_route_file = Path(base_binding.route_file)
        base_cycle = artifact_producer.begin(fixture.root, route_file=base_route_file,
                                             capability="autopilot-spec", intensity="direct")
        base_prd = Path(base_cycle["cycle_dir"]) / "artifacts/spec/c/prd.md"
        base_prd.parent.mkdir(parents=True, exist_ok=True)
        base_prd.write_bytes(b"# Component\nBefore\n")
        evidence = fixture.base / "base-evidence.md"
        evidence.write_text("base cycle completion\n", encoding="utf-8")
        for node in base_route["nodes"]:
            if node.get("terminal") is True:
                CAP.write_completion_marker(base_route, node, node["id"], evidence)
        outcome, _ = CAP.close_route(base_route, base_route_file,
                                     commit="a" * 40, summary="inline base")
        self.assertTrue(outcome["terminal_gate_proven"], outcome)
        artifact_producer.finalize(fixture.root, cycle_id=base_cycle["cycle_id"])
        base_publication = artifact_producer.completed_spec_publication(
            fixture.root, cycle_id=base_cycle["cycle_id"], settle=True)
        self.assertEqual(base_publication["status"], "admitted", base_publication)

        self.assertTrue(fixture.route.get("spec_touch"))
        inline_node = next(node for node in fixture.route["nodes"] if node.get("terminal") is True)
        self.assertTrue(any(scope == "spec/**" or scope.startswith("spec/")
                            for scope in inline_node["write_scope"]))
        transaction = ROOT / "utilities/spec-transaction.py"
        edit = (
            "from pathlib import Path; import os; "
            "p=Path(os.environ['AGENT_SPEC_ROOT'])/'prd.md'; "
            "p.write_bytes(p.read_bytes()+b'After\\n')"
        )
        command = [sys.executable, str(transaction), "run",
                   "--artifact-root", str(fixture.root), "--worktree", str(fixture.repo),
                   "--route", str(fixture.route_file), "--node", inline_node["id"],
                   "--spec-root", "c", "--", sys.executable, "-c", edit]
        transaction_env = fixture.env.copy()
        transaction_env.update({"AGENT_ROUTE_FILE": str(fixture.route_file),
                                "AGENT_ROUTE_ID": fixture.route["route_id"],
                                "AGENT_ROUTE_NODE": inline_node["id"]})
        prepared = subprocess.run(command, cwd=fixture.repo, env=transaction_env,
                                  capture_output=True, text=True)
        self.assertEqual(prepared.returncode, 0, prepared.stdout + prepared.stderr)

        cycle_prd = fixture.cycle_dir / "artifacts/spec/c/prd.md"
        source_bytes = cycle_prd.read_bytes()
        self.assertEqual(source_bytes, b"# Component\nBefore\nAfter\n")
        finished = fixture.finish()
        self.assertEqual(finished.returncode, 0, finished.stderr + finished.stdout)
        receipt = json.loads(finished.stdout)
        self.assertEqual(receipt["shared_publication"]["status"], "admitted", receipt)
        shared_tree, _revision = artifact_producer._verified_shared_spec(
            fixture.root, receipt["shared_publication"]["shared_reference_id"],
            receipt["shared_publication"]["shared_reference_revision_id"])
        self.assertEqual(shared_tree["c/prd.md"], source_bytes)
        references = artifact_producer.list_references(fixture.root, "spec")
        self.assertEqual(references[0]["revisions"], [
            base_publication["shared_reference_revision_id"],
            receipt["shared_publication"]["shared_reference_revision_id"]])


class NextLegFinishTest(InlineFinishFixture):
    """A direct route that is leg 0 of an approved route plan reports `next_leg` on finish and replay."""

    PLAN_INDEX = 0
    NEXT_LEG = {"shape": "staged", "graph": ["execute", "test"]}

    def extra_compose_arguments(self):
        import route_plan
        self.task_file = self.base / "leg-task.md"
        self.task_file.write_text("the reusable work request\n", encoding="utf-8")
        leg = {"capability": "autopilot-code", "mode": "dev", "shape": "direct", "graph": None, "intensity": None,
               "why": "x"}
        second = {**leg, **self.NEXT_LEG}
        frame = {"route_id": "rt-" + "1" * 16, "route_hash": "sha256:" + "2" * 64, "cycle_id": "cyc_" + "3" * 32}
        decision = route_plan.build_decision(
            frame_route=frame, selected="Go", reason="", briefs=[], intent={"path": "x", "sha256": "0" * 64},
            proposal={"summary": "two", "legs": [leg, second], "entry_approvals": []},
            first_leg_compose={"leg": 0, "context": {
                "cwd": str(self.repo), "artifact_root": str(self.root), "slug": "inline-finish-test",
                "campaign_key": "inline-finish-test", "parent_cycle": frame["cycle_id"],
                "prompt_file": str(self.task_file), "prompt_sha256": "0" * 64, "spec_read": "fixture", "owner": None}})
        self.record_path = self.root / "decisions" / "route-decision.json"
        self.record_path.parent.mkdir(parents=True)
        self.record_path.write_bytes(route_plan.render(route_plan.build_record(decision)))
        return ["--route-plan", f"{self.record_path}#{self.PLAN_INDEX}"]

    def add_origin(self, *, ahead=False):
        """The next leg changes source, so its start prepares a worktree from origin's default branch.
        `ahead` moves that branch one commit past this checkout; returns origin's tip."""
        origin = self.base / "origin.git"
        subprocess.run(["git", "clone", "--bare", "-q", str(self.repo), str(origin)], check=True)
        remotes = subprocess.run(["git", "-C", str(self.repo), "remote"], check=True,
                                 capture_output=True, text=True).stdout.split()
        verb = "set-url" if "origin" in remotes else "add"
        subprocess.run(["git", "-C", str(self.repo), "remote", verb, "origin", str(origin)], check=True)
        if ahead:
            writer = self.base / "writer"
            subprocess.run(["git", "clone", "-q", str(origin), str(writer)], check=True)
            subprocess.run(["git", "-C", str(writer), "-c", "user.name=Fixture", "-c", "user.email=fixture@example.test",
                            "commit", "--allow-empty", "-qm", "remote tip"], check=True)
            subprocess.run(["git", "-C", str(writer), "push", "-q", "origin", "HEAD"], check=True)
        return subprocess.run(["git", "--git-dir", str(origin), "rev-parse", "HEAD"], check=True,
                              capture_output=True, text=True).stdout.strip()

    def start_finished(self):
        started = subprocess.run([sys.executable, str(ROOT / "utilities/capability-route.py"), "start",
                                  "--route", str(self.route_file), "--jobs", str(self.jobs)],
                                 cwd=self.repo, env=os.environ.copy(), capture_output=True, text=True)
        self.assertEqual(started.returncode, 0, started.stderr)
        return json.loads(started.stdout)

    def checkout_state(self):
        git = lambda *args: subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                                           capture_output=True, text=True).stdout
        return git("rev-parse", "HEAD"), git("branch", "--show-current"), git("status", "--porcelain")

    def preparations(self):
        return [json.loads(path.read_text(encoding="utf-8"))
                for path in (self.root / ".runtime/worktree-preparation").glob("*.json")]

    def test_the_first_finish_and_every_replay_carry_the_same_next_leg(self):
        first = json.loads(self.finish().stdout)
        self.assertEqual(self.route["route_plan"]["index"], 0)
        next_leg = first["next_leg"]
        self.assertEqual((next_leg["index"], next_leg["leg"]["shape"]), (1, "staged"))
        import shlex
        argv = shlex.split(next_leg["compose_command"])
        self.assertEqual(argv[argv.index("--route-plan") + 1], f"{self.record_path}#1")
        self.assertEqual(argv[argv.index("--parent-cycle") + 1], self.cycle["cycle_id"])
        self.assertEqual(argv[argv.index("--campaign-key") + 1], "inline-finish-test")
        self.assertEqual(argv[argv.index("--graph") + 1], "execute,test")
        self.assertIn("--start", argv)
        replay = json.loads(self.finish().stdout)
        self.assertTrue(replay["replay"])
        self.assertEqual(replay["next_leg"], next_leg)
        self.assertEqual({k: v for k, v in replay.items() if k not in ("replay",)},
                         {k: v for k, v in first.items() if k not in ("replay",)})

    def test_the_stored_receipt_and_its_identity_are_untouched(self):
        self.finish()
        stored = artifact_producer and json.loads(
            (self.root / ".runtime/inline-finish/v1" / self.route["route_id"] / "finish.json").read_text())["receipt"]
        self.assertEqual(set(stored), {"schema", "inline_finish_id", "route_id", "route_hash", "cycle_id",
                                       "terminal_marker_digest", "manifest_digest", "commit", "replay"})

    def test_the_start_receipt_of_the_finished_route_and_route_status_carry_the_same_next_leg(self):
        next_leg = json.loads(self.finish().stdout)["next_leg"]
        self.add_origin()
        before = self.checkout_state()
        receipt = self.start_finished()
        # The start of a finished leg starts the plan's next leg (plan cursor). In a HOME with no
        # supported harness the leg cannot be prepared: the finished leg's receipt then says why,
        # beside the same next_leg. Either way the plan's next leg was taken up, never dropped.
        (prepared,) = self.preparations()
        allocation = Path(prepared["path"]).resolve()
        self.assertEqual((prepared["state"], allocation.parent), ("ready", (self.base / "repo-wt").resolve()))
        if "plan_advanced" in receipt:
            self.assertEqual(receipt["plan_advanced"]["leg"], next_leg["index"], receipt)
            started_leg = json.loads(Path(receipt["plan_advanced"]["route_file"]).read_text(encoding="utf-8"))
            self.assertEqual(started_leg["route_plan"]["index"], next_leg["index"])
            self.assertEqual(started_leg["cwd"], str(allocation))
        else:
            self.assertEqual((receipt["state"], receipt["next_leg"]), ("completed", next_leg), receipt)
            self.assertEqual((receipt["plan_advance"]["state"], receipt["plan_advance"]["leg"]),
                             ("not-started", next_leg["index"]), receipt)
        self.assertNotIn("next_leg", receipt.get("required_action") or "")
        self.assertEqual(self.checkout_state(), before)
        status = subprocess.run([sys.executable, str(ROOT / "utilities/capability-route.py"), "status",
                                 "--artifact-root", str(self.root)], cwd=self.repo, env=os.environ.copy(),
                                capture_output=True, text=True)
        self.assertEqual(status.returncode, 0, status.stderr)
        rows = [row for row in json.loads(status.stdout) if row["route_id"] == self.route["route_id"]]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["next_leg"], next_leg)
        self.assertTrue(rows[0]["closed"])

    def test_a_next_leg_without_its_worktree_keeps_the_plan_and_the_same_start_retries(self):
        next_leg = json.loads(self.finish().stdout)["next_leg"]
        published = lambda: sorted(p.name for p in (self.root / ".runtime/routes").glob("rt-*.json"))
        # A repository with no remote starts from its own branch; an origin that
        # cannot be reached is the retryable failure this test exercises.
        subprocess.run(["git", "-C", str(self.repo), "remote", "add", "origin",
                        str(self.base / "unreachable.git")], check=True)
        routes, before = published(), self.checkout_state()
        failed = self.start_finished()           # this checkout's origin cannot be fetched
        self.assertEqual((failed["state"], failed["reason"]),
                         ("needs-attention", "source-worktree-preparation-failed"), failed)
        self.assertEqual((failed["plan_advance"]["state"], failed["plan_advance"]["leg"]),
                         ("retryable", next_leg["index"]), failed)
        self.assertIn("remote-default-fetch-failed", failed["plan_advance"]["reason"])
        self.assertEqual(failed["next_leg"], next_leg)
        self.assertNotIn("required_action", failed)
        self.assertEqual((published(), self.preparations(), self.checkout_state()), (routes, [], before))
        self.add_origin()
        retried = self.start_finished()
        self.assertTrue("plan_advanced" in retried or retried["plan_advance"]["state"] == "not-started", retried)
        (prepared,) = self.preparations()
        self.assertEqual(Path(prepared["path"]).resolve().parent, (self.base / "repo-wt").resolve())

    def test_a_route_that_has_not_finished_has_no_next_leg_anywhere(self):
        status = subprocess.run([sys.executable, str(ROOT / "utilities/capability-route.py"), "status",
                                 "--artifact-root", str(self.root)], cwd=self.repo, env=os.environ.copy(),
                                capture_output=True, text=True)
        rows = [row for row in json.loads(status.stdout) if row["route_id"] == self.route["route_id"]]
        self.assertFalse(rows[0]["closed"])
        self.assertNotIn("next_leg", rows[0])

    def test_a_vanished_record_leaves_the_receipt_as_it_was_without_the_key(self):
        self.finish()
        self.record_path.unlink()
        replay = json.loads(self.finish().stdout)
        self.assertNotIn("next_leg", replay)
        self.assertTrue(replay["replay"])


class DirectNextLegFinishTest(NextLegFinishTest):
    """A direct next leg needs no harness probe, so its start runs in any HOME."""

    NEXT_LEG = {"shape": "direct", "graph": None}

    def test_the_successor_of_a_leg_in_the_primary_is_sealed_in_its_own_worktree(self):
        self.finish()
        self.assertEqual(Path(self.route["cwd"]).resolve(), self.repo.resolve())   # this leg ran in the primary
        tip = self.add_origin(ahead=True)
        before = self.checkout_state()
        receipt = self.start_finished()
        self.assertEqual((receipt["state"], receipt["plan_advanced"]["leg"]), ("inline", 1), receipt)
        started = json.loads(Path(receipt["plan_advanced"]["route_file"]).read_text(encoding="utf-8"))
        (prepared,) = self.preparations()
        self.assertEqual(started["cwd"], str(Path(prepared["path"]).resolve()))
        self.assertEqual(Path(started["cwd"]).parent, (self.base / "repo-wt").resolve())
        head = subprocess.run(["git", "-C", started["cwd"], "rev-parse", "HEAD"], check=True,
                              capture_output=True, text=True).stdout.strip()
        self.assertEqual((head, self.checkout_state()), (tip, before))
        self.assertNotEqual(tip, before[0].strip())                                  # origin's tip, not local HEAD


class LastLegFinishTest(NextLegFinishTest):
    PLAN_INDEX = 1

    def test_the_first_finish_and_every_replay_carry_the_same_next_leg(self):
        first = json.loads(self.finish().stdout)
        self.assertNotIn("next_leg", first)
        self.assertNotIn("next_leg", json.loads(self.finish().stdout))
        started = subprocess.run([sys.executable, str(ROOT / "utilities/capability-route.py"), "start",
                                  "--route", str(self.route_file), "--jobs", str(self.jobs)],
                                 cwd=self.repo, env=os.environ.copy(), capture_output=True, text=True)
        self.assertEqual(json.loads(started.stdout)["state"], "completed")
        self.assertNotIn("next_leg", started.stdout)
        status = subprocess.run([sys.executable, str(ROOT / "utilities/capability-route.py"), "status",
                                 "--artifact-root", str(self.root)], cwd=self.repo, env=os.environ.copy(),
                                capture_output=True, text=True)
        self.assertNotIn("next_leg", status.stdout)


class LegacyInlineFinishTest(InlineFinishFixture):
    """A single-inline-node route with a non-direct intensity (e.g. resplit-seal)
    finishes through the one `finish` command via the legacy path."""

    def _legacy_args(self):
        from types import SimpleNamespace
        return SimpleNamespace(evidence=str(self.evidence), summary_file=str(self.summary), commit=None)

    def test_legacy_shaped_route_finishes_through_the_legacy_path(self):
        import unittest.mock
        route = dict(self.route, effective_intensity="standard")
        with unittest.mock.patch.dict(os.environ, self.env):
            receipt = CAP._legacy_inline_finish(self._legacy_args(), route, str(self.route_file), CAP,
                                                entry_error=inline_finish.InlineFinishError("finish-route-not-direct"))
        self.assertEqual(receipt.get("state"), "legacy-finished")
        self.assertTrue(receipt.get("legacy"))
        self.assertTrue(CAP.outcome_path(self.route_file).exists())

    def test_second_finish_reports_already_closed(self):
        import unittest.mock
        route = dict(self.route, effective_intensity="standard")
        with unittest.mock.patch.dict(os.environ, self.env):
            CAP._legacy_inline_finish(self._legacy_args(), route, str(self.route_file), CAP,
                                      entry_error=inline_finish.InlineFinishError("finish-route-not-direct"))
            with self.assertRaisesRegex(inline_finish.InlineFinishError, "finish-route-already-closed"):
                CAP._legacy_inline_finish(self._legacy_args(), route, str(self.route_file), CAP,
                                          entry_error=inline_finish.InlineFinishError("finish-route-not-direct"))

    def test_multi_node_shape_reraises_the_entry_refusal(self):
        import unittest.mock
        route = dict(self.route, effective_intensity="standard",
                     nodes=[dict(self.route["nodes"][0]), dict(self.route["nodes"][0], id="extra")])
        with unittest.mock.patch.dict(os.environ, self.env):
            with self.assertRaisesRegex(inline_finish.InlineFinishError, "finish-route-not-direct"):
                CAP._legacy_inline_finish(self._legacy_args(), route, str(self.route_file), CAP,
                                          entry_error=inline_finish.InlineFinishError("finish-route-not-direct"))


# The plan subclasses only add their own tests: do not run the inherited ones a second time.
for _name in dir(DirectNextLegFinishTest):
    if _name.startswith("test_") and _name not in DirectNextLegFinishTest.__dict__:
        setattr(DirectNextLegFinishTest, _name, None)
LastLegFinishTest.test_the_stored_receipt_and_its_identity_are_untouched = None
LastLegFinishTest.test_a_vanished_record_leaves_the_receipt_as_it_was_without_the_key = None
LastLegFinishTest.test_the_start_receipt_of_the_finished_route_and_route_status_carry_the_same_next_leg = None
LastLegFinishTest.test_a_next_leg_without_its_worktree_keeps_the_plan_and_the_same_start_retries = None
LastLegFinishTest.test_a_route_that_has_not_finished_has_no_next_leg_anywhere = None


if __name__ == "__main__":
    unittest.main()
