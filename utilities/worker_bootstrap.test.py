#!/usr/bin/env python3
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import errno
import importlib.util
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

import worker_bootstrap as W
import dispatch_terminal_commit as T
import artifact_producer as AP
import dispatch_contract as DC
import dispatch_wrapper_common as C
import route_identity
from split_module_fixture import patch_split

ROOT = Path(__file__).resolve().parents[1]
HANDOFF = "artifact: <canonical path | ->\nverdict: PASS | FAIL | BLOCKED\nblocker: none | <one line>"

_OPA_SPEC = importlib.util.spec_from_file_location(
    "owner_preview_for_bootstrap", Path(__file__).with_name("owner_preview_approval.test.py"))
OPA = importlib.util.module_from_spec(_OPA_SPEC)
_OPA_SPEC.loader.exec_module(OPA)


class WorkerBootstrapTest(unittest.TestCase):
    def test_printed_stage_commands_follow_current_after_release_retirement(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "current/core").mkdir(parents=True)
            (root / "current/core/CORE.md").touch()
            old = root / "releases/old"
            with mock.patch.object(W, "_REPO_ROOT", old):
                commands = [W.route_start_command("/route with spaces", "execute"),
                            W.inline_complete_command("execute", "/evidence with spaces")]
            for command in commands:
                self.assertNotIn(str(old), command)
                self.assertTrue(shlex.split(command)[1].startswith(str(root / "current/utilities")))

    def test_review_followup_uses_bound_result_and_quoted_same_start(self):
        import review_input
        import review_source_subject
        node = {"id": "plan-check", "kind": "review-worker"}
        route = {"route_id": "rt-test", "route_hash": "sha256:test", "nodes": [node]}
        metadata = {"attempt_id": "att-test", "route_id": "rt-test", "route_hash": "sha256:test",
                    "route_node": "plan-check", "note": "completed-review-blocking",
                    "review_input_digest": "bound"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            jobs, artifact, target = root / "jobs with space", root / "review.md", root / "plan with space.md"
            jobs.write_text(""); artifact.write_text("review"); target.write_text("plan")
            with mock.patch.object(W, "attempt_outcome", return_value={"artifact": str(artifact)}), \
                 mock.patch.object(DC, "observe_terminal_review_failure"), \
                 mock.patch.object(review_input, "read_binding", return_value={"path": str(target)}), \
                 mock.patch.object(review_source_subject, "read_binding", return_value={"family": "document:plan"}):
                fields = W.continuation_followup_fields(route, node, metadata, jobs, root / "route.json")
            self.assertEqual(fields["artifact"], str(artifact))
            self.assertEqual(fields["target"], str(target))
            argv = shlex.split(fields["command"])
            self.assertEqual(argv[argv.index("--reviewed-evidence") + 1], str(target))
            self.assertEqual(argv[argv.index("--jobs") + 1], str(jobs))
            self.assertIn("batch the findings", W.continuation_followup_text(fields))
            group = W.continuation_followup_text([fields, {**fields, "attempt": "att-peer", "artifact": "peer.md"}])
            self.assertIn("peer.md", group)
            self.assertEqual(group.count(fields["command"]), 1)
            self.assertEqual(W.continuation_followup_fields(route, node, {**metadata, "route_hash": "other"}, jobs, root / "route.json"), {})

    def test_passed_producer_reopens_only_for_verified_blocking_review(self):
        node = {"id": "execute", "kind": "pipeline-stage", "completion_gate": "code-execute"}
        review = {"id": "impl-review", "kind": "review-worker", "depends_on": ["execute"]}
        route = {"route_id": "rt-test", "route_hash": "sha256:test", "nodes": [node, review]}
        producer = {"attempt_id": "att-execute", "route_id": "rt-test", "route_hash": "sha256:test",
                    "route_node": "execute", "parent_attempt_id": "att-owner", "note": "completed-marker", "failure_class": "pass"}
        judgment = {"attempt_id": "att-review", "route_id": "rt-test", "route_hash": "sha256:test",
                    "route_node": "impl-review", "worker_type": "review", "note": "completed-review-blocking"}
        with tempfile.TemporaryDirectory() as directory:
            jobs = Path(directory) / "jobs"; jobs.write_text("")
            artifact = Path(directory) / "review.md"; artifact.write_text("blocking finding")
            rows = {"execute": [("done", producer)], "impl-review": [("done", judgment)]}
            with mock.patch.object(W, "_lineage_rows", return_value=rows), \
                 mock.patch.object(W, "attempt_outcome", return_value={"artifact": str(artifact)}), \
                 mock.patch.object(DC, "attempt_process_quiescence", return_value=SimpleNamespace(state="quiescent")), \
                 mock.patch.object(DC, "observe_terminal_review_failure") as observe:
                self.assertTrue(W.correction_continuation_eligible(route, node, producer, jobs, "att-owner"))
                observe.assert_called_once()
                self.assertFalse(W.correction_continuation_eligible(route, node, producer, jobs, "other-owner"))
                rows["impl-review"] = []
                self.assertFalse(W.correction_continuation_eligible(route, node, producer, jobs, "att-owner"))

    def test_test_failure_followup_uses_bounded_producer_and_test_start(self):
        import codex_dispatch_terminal as terminal
        producer = {"id":"execute", "kind":"pipeline-stage", "completion_gate":"code-execute"}
        node = {"id":"test", "kind":"pipeline-stage", "completion_gate":"code-test", "depends_on":["execute"]}
        route = {"route_id":"rt-test", "route_hash":"sha256:test", "nodes":[producer,node]}
        metadata = {"attempt_id":"att-test", "route_id":"rt-test", "route_hash":"sha256:test",
                    "route_node":"test", "note":"dead-worker-fail", "failure_class":"fail", "worker_type":"test"}
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory); jobs=root/"jobs"; jobs.write_text(""); artifact=root/"test.md"; artifact.write_text("failure")
            with mock.patch.object(W,"_lineage_rows",return_value={"test":[("done",metadata)]}), \
                 mock.patch.object(W,"attempt_outcome",return_value={"artifact":str(artifact)}), \
                 mock.patch.object(DC,"attempt_process_quiescence",return_value=SimpleNamespace(state="quiescent")), \
                 mock.patch.object(terminal,"inspect_terminal_attempt",return_value={"state":"valid","verdict":"FAIL","artifact_state":"readable"}):
                fields=W.continuation_followup_fields(route,node,metadata,jobs,root/"route.json")
            self.assertEqual(fields["kind"],"review")
            self.assertIn("--node execute",fields["producer_command"])
            self.assertIn("--node test",fields["command"])

    def test_test_failure_correction_keeps_existing_pipeline_retry_ceiling(self):
        import codex_dispatch_terminal as terminal
        producer={"id":"execute","kind":"pipeline-stage","completion_gate":"code-execute"}
        test={"id":"test","kind":"pipeline-stage","completion_gate":"code-test","depends_on":["execute"]}
        route={"route_id":"rt-test","route_hash":"sha256:test","nodes":[producer,test],"effective_intensity":"standard"}
        passed={"attempt_id":"att-execute","route_id":"rt-test","route_hash":"sha256:test",
                "parent_attempt_id":"att-owner","note":"completed-marker","failure_class":"pass"}
        failure={"attempt_id":"att-test","route_id":"rt-test","route_hash":"sha256:test",
                 "note":"dead-worker-fail","failure_class":"fail","worker_type":"test"}
        with tempfile.TemporaryDirectory() as directory:
            jobs=Path(directory)/"jobs"; jobs.write_text("")
            artifact=Path(directory)/"test.md"; artifact.write_text("failed")
            rows={"execute":[("done",passed)],"test":[("done",failure)]}
            with mock.patch.object(W,"_lineage_rows",return_value=rows), \
                 mock.patch.object(W,"attempt_outcome",return_value={"artifact":str(artifact)}), \
                 mock.patch.object(DC,"attempt_process_quiescence",return_value=SimpleNamespace(state="quiescent")), \
                 mock.patch.object(terminal,"inspect_terminal_attempt",return_value={"state":"valid","verdict":"FAIL","artifact_state":"readable"}):
                self.assertTrue(W.correction_continuation_eligible(route,producer,passed,jobs,"att-owner"))
                rows["test"].append(("done",{**failure,"attempt_id":"att-test-2"}))
                self.assertFalse(W.correction_continuation_eligible(route,producer,passed,jobs,"att-owner"))
                rows["test"].pop(); route["effective_intensity"]="quick"
                self.assertFalse(W.correction_continuation_eligible(route,producer,passed,jobs,"att-owner"))

    def test_stage_attempt_budget_prompt_and_legacy_rendering(self):
        from datetime import datetime, timezone
        args = SimpleNamespace(worker_type="stage", foreground_timeout=3600)
        rendered = W.runtime_progress_prompt(
            args, now=datetime(2026, 10, 22, 5, 0, tzinfo=timezone.utc))
        self.assertIn("3600 seconds (60 minutes)", rendered)
        self.assertIn("approximate deadline: 2026-10-22 06:00:00 UTC", rendered)
        self.assertIn("waiting with sleep, use this budget", rendered)
        self.assertIn("No per-tool heartbeat", W.runtime_progress_prompt())
        self.assertNotIn("execution budget", W.runtime_progress_prompt(
            SimpleNamespace(worker_type="owner", foreground_timeout=3600)))
        short = W.runtime_progress_prompt(
            SimpleNamespace(worker_type="stage", foreground_timeout=90),
            now=datetime(2026, 10, 22, 5, 0, tzinfo=timezone.utc))
        self.assertIn("90 seconds (1.5 minutes)", short)

    def test_stage_commit_policy_normalizes_sealed_and_legacy_inputs(self):
        args = SimpleNamespace(worker_type="stage", commit_expected=True,
                               subsession_id=None, stage_authority=1)
        self.assertTrue(W.stage_commit_enabled(args))
        with tempfile.TemporaryDirectory() as directory:
            route_path = Path(directory) / "route.json"
            args.route_file, args.route_node = str(route_path), "execute"
            route_path.write_text(json.dumps({"nodes": [{"id": "execute", "commit_expected": False}]}))
            self.assertFalse(W.stage_commit_enabled(args), "sealed policy beats the legacy value")
            route_path.write_text(json.dumps({"nodes": [{"id": "execute", "commit_expected": True}]}))
            args.commit_expected = False
            self.assertTrue(W.stage_commit_enabled(args))
            args.subsession_id = "slice-1"
            self.assertFalse(W.stage_commit_enabled(args))
            args.subsession_id, args.stage_authority = None, 0
            self.assertFalse(W.stage_commit_enabled(args))
            args.stage_authority, args.worker_type = 1, "owner"
            self.assertFalse(W.stage_commit_enabled(args))
            args.worker_type = "stage"
            route_path.write_text("broken JSON")
            self.assertFalse(W.stage_commit_enabled(args))

    def test_issued_cycle_context_supplies_missing_output_directory(self):
        env = {"AGENT_ARTIFACT_CYCLE_ID": "cyc-test", "AGENT_ARTIFACT_CYCLE_DIR": "/issued/cycle"}
        values = W.artifact_cycle_environment(env)
        self.assertEqual(values["AGENT_ARTIFACT_OUTPUT_DIR"], "/issued/cycle/artifacts")
        self.assertIn("/issued/cycle/artifacts", W.artifact_context_prompt(env))
        self.assertNotIn("AGENT_ARTIFACT_OUTPUT_DIR", env)
        self.assertEqual(W.artifact_context_prompt({}), "")

    def test_runtime_candidate_and_best_effort_preparation(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            project = base / "project"
            artifacts = project / ".agent_reports"
            artifacts.mkdir(parents=True)
            primary = W.runtime_dir_candidate(artifacts, {})
            self.assertEqual(primary, str(project / ".agent_runtime"))
            self.assertEqual(W.runtime_dir_candidate(artifacts, {"AGENT_RUNTIME_DIR": primary}), primary)
            explicit = base / "dedicated-runtime"
            self.assertEqual(W.runtime_dir_candidate(artifacts, {"AGENT_RUNTIME_DIR": str(explicit)}),
                             str(explicit))
            self.assertEqual(W.runtime_dir_candidate(artifacts, {"AGENT_RUNTIME_DIR": "relative"}), "")
            self.assertEqual(W.runtime_dir_candidate(artifacts, {"AGENT_RUNTIME_DIR": str(project / "cache")}), "")
            home_override = Path.home() / "unsafe-runtime-override"
            self.assertEqual(W.runtime_dir_candidate(artifacts, {"AGENT_RUNTIME_DIR": str(home_override)}), "")
            prepared = W.prepare_runtime_dir(str(explicit))
            self.assertEqual(prepared, str(explicit))
            self.assertEqual((explicit / ".gitignore").read_bytes(), b"*\n")
            self.assertFalse((explicit / "CACHEDIR.TAG").exists())
            conflict = base / "conflict"
            conflict.mkdir()
            (conflict / ".gitignore").write_text("keep-me\n")
            self.assertEqual(W.prepare_runtime_dir(str(conflict)), "")
            self.assertEqual((conflict / ".gitignore").read_text(), "keep-me\n")
            prompt = W.artifact_context_prompt({"AGENT_ARTIFACT_OUTPUT_DIR": "/out",
                                               "AGENT_RUNTIME_DIR": str(explicit)})
            self.assertIn(f"- runtime_dir: {explicit}", prompt)
            # No separate raw_data_dir: the runtime line says so (no reason given here).
            scratch = ("a repository copy or test folder only this stage uses in `mktemp -d`, removed by the same "
                       "command, pass or fail (if several commands share it, enter it only as `(cd … && …)` and "
                       "remove it in the last one)")
            self.assertIn("- Put environments, caches, external checkouts kept for later work, checkpoints, raw "
                          f"results under runtime_dir (no raw_data_dir); {scratch}; "
                          "keep reports and provenance in artifacts.\n", prompt)
            prompt = W.artifact_context_prompt({"AGENT_ARTIFACT_OUTPUT_DIR": "/out",
                                               "AGENT_RUNTIME_DIR": str(explicit),
                                               "AGENT_RAW_DATA_DIR": "/raw/proj"})
            # Outside any artifact root there is no cycle folder to name.
            self.assertIn("- Put environments, caches, external checkouts kept for later work under runtime_dir; "
                          f"{scratch}; checkpoints and raw results under raw_data_dir (/raw/proj); "
                          "reports and summaries in artifacts.\n", prompt)

    def test_runtime_root_survives_a_launcher_preparing_it_mid_write(self):
        # Two starts prepare one new root. The second ran while the first had
        # created the marker but not yet filled it, read it empty, and launched
        # without runtime_dir (CI run 43419406229: duplicate codex start sealed
        # a different launch input and exited 73 attempt-identity-conflict).
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp) / "project" / ".agent_runtime"
            real_write = Path.write_bytes
            concurrent = []

            def write_in_two_steps(self, data):
                if self.parent == runtime and not concurrent:
                    concurrent.append(None)
                    with open(self, "wb"):
                        pass  # created, not yet filled
                    concurrent[0] = W.prepare_runtime_dir(str(runtime))
                return real_write(self, data)

            with mock.patch.object(Path, "write_bytes", write_in_two_steps):
                first = W.prepare_runtime_dir(str(runtime))
            self.assertEqual([first, *concurrent], [str(runtime), str(runtime)])
            self.assertEqual((runtime / ".gitignore").read_bytes(), b"*\n")
            self.assertEqual(sorted(p.name for p in runtime.iterdir()), [".gitignore"])

    def test_runtime_root_survives_a_launcher_preparing_it_without_hard_links(self):
        # PR #1605 review: where `link` fails (EXDEV, EPERM, ENOTSUP), the
        # fallback created the marker and then filled it; a second start
        # arriving the moment it appeared still read it empty and got "".
        # The second start runs at the first instant the marker exists, and
        # the first goes on filling it only after the second has read it.
        for code in (errno.EXDEV, errno.EPERM, errno.ENOTSUP):
            with self.subTest(errno=errno.errorcode[code]), tempfile.TemporaryDirectory() as tmp:
                runtime = Path(tmp) / "project" / ".agent_runtime"
                marker = runtime / ".gitignore"
                concurrent, second_read = [], threading.Event()
                real_read = Path.read_bytes

                def read_and_tell(self):
                    content = real_read(self)
                    if self == marker and threading.current_thread() is not threading.main_thread():
                        second_read.set()
                    return content

                def then_second_start(call):
                    def wrapper(*args, **kwargs):
                        result = call(*args, **kwargs)
                        if not concurrent and (marker.exists() or marker.is_symlink()):
                            second = threading.Thread(target=lambda: concurrent.append(
                                W.prepare_runtime_dir(str(runtime))))
                            concurrent.append(second)
                            second.start()
                            second_read.wait(5)
                        return result
                    return wrapper

                with mock.patch.object(W.os, "link", side_effect=OSError(code, os.strerror(code))), \
                     mock.patch.object(Path, "read_bytes", read_and_tell), \
                     mock.patch.object(Path, "open", then_second_start(Path.open)), \
                     mock.patch.object(W.os, "open", then_second_start(os.open)), \
                     mock.patch.object(W.os, "rename", then_second_start(os.rename)), \
                     mock.patch.object(W.os, "replace", then_second_start(os.replace)):
                    first = W.prepare_runtime_dir(str(runtime))
                    concurrent[0].join(10)
                self.assertTrue(second_read.is_set())
                self.assertEqual([first, *concurrent[1:]], [str(runtime), str(runtime)])
                self.assertEqual(marker.read_bytes(), b"*\n")
                self.assertEqual(sorted(p.name for p in runtime.iterdir()), [".gitignore"])

    def test_runtime_marker_fallback_never_replaces_a_marker_published_at_the_last_instant(self):
        # PR #1605 review r2: without hard links, another launcher completes a
        # different marker after the last look and right before this one
        # publishes. The publication must not replace it (a rename did, and
        # the root was then taken as this launcher's own).
        for code in (errno.EXDEV, errno.EPERM, errno.ENOTSUP):
            with self.subTest(errno=errno.errorcode[code]), tempfile.TemporaryDirectory() as tmp:
                runtime = Path(tmp) / ".agent_runtime"
                marker = runtime / ".gitignore"
                real_open, inserted = os.open, []

                def foreign_first(call, target_of):
                    def wrapper(*args, **kwargs):
                        if not inserted and target_of(*args, **kwargs) == marker:
                            inserted.append(True)
                            descriptor = real_open(marker, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                            try:
                                os.write(descriptor, b"foreign-owner\n")
                            finally:
                                os.close(descriptor)
                        return call(*args, **kwargs)
                    return wrapper

                def path_open_target(path, mode="r", *_args, **_kwargs):
                    return Path(path) if any(flag in mode for flag in "wxa") else None

                def os_open_target(path, flags, *_args, **_kwargs):
                    return Path(path) if flags & os.O_CREAT else None

                with mock.patch.object(W.os, "link", side_effect=OSError(code, os.strerror(code))), \
                     mock.patch.object(Path, "open", foreign_first(Path.open, path_open_target)), \
                     mock.patch.object(W.os, "open", foreign_first(os.open, os_open_target)), \
                     mock.patch.object(W.os, "rename", foreign_first(os.rename, lambda _a, b: Path(b))), \
                     mock.patch.object(W.os, "replace", foreign_first(os.replace, lambda _a, b: Path(b))):
                    prepared = W.prepare_runtime_dir(str(runtime))
                self.assertEqual(inserted, [True])
                self.assertEqual(marker.read_bytes(), b"foreign-owner\n")
                self.assertEqual(prepared, "")
                self.assertEqual(sorted(p.name for p in runtime.iterdir()), [".gitignore"])

    def test_runtime_marker_left_unfilled_is_refused_in_bounded_time_and_kept(self):
        # A launcher that died between creating the marker and filling it
        # leaves it empty (or `*`). Later starts re-read it only briefly, then
        # launch without the root; nobody rewrites a marker they did not create.
        for left in (b"", b"*"):
            with self.subTest(left=left), tempfile.TemporaryDirectory() as tmp:
                runtime = Path(tmp) / ".agent_runtime"
                runtime.mkdir()
                (runtime / ".gitignore").write_bytes(left)
                started = time.monotonic()
                with mock.patch.object(W, "_RUNTIME_MARKER_SETTLE_SECONDS", 0.05):
                    self.assertEqual(W.prepare_runtime_dir(str(runtime)), "")
                self.assertLess(time.monotonic() - started, 5)
                self.assertEqual((runtime / ".gitignore").read_bytes(), left)

    def test_concurrent_launchers_without_hard_links_all_get_the_runtime_root(self):
        for code in (errno.EXDEV, errno.EPERM, errno.ENOTSUP):
            for count in (3, 8):
                with self.subTest(errno=errno.errorcode[code], count=count), \
                     tempfile.TemporaryDirectory() as tmp:
                    runtime = Path(tmp) / ".agent_runtime"
                    together = threading.Barrier(count)

                    def start(_index):
                        together.wait(5)
                        return W.prepare_runtime_dir(str(runtime))

                    with mock.patch.object(W.os, "link", side_effect=OSError(code, os.strerror(code))), \
                         ThreadPoolExecutor(count) as pool:
                        prepared = list(pool.map(start, range(count)))
                    self.assertEqual(prepared, [str(runtime)] * count)
                    self.assertEqual((runtime / ".gitignore").read_bytes(), b"*\n")
                    self.assertEqual(sorted(p.name for p in runtime.iterdir()), [".gitignore"])

    def test_runtime_marker_fallback_never_replaces_a_marker_that_appeared(self):
        # The fallback rename would replace a name; a foreign marker that
        # appears after the first look stays, and the root is refused.
        with tempfile.TemporaryDirectory() as tmp:
            runtime = Path(tmp) / ".agent_runtime"

            def foreign_appears_then_no_links(*_args):
                (runtime / ".gitignore").write_bytes(b"foreign\n")
                raise OSError(errno.EPERM, "no links")

            with mock.patch.object(W.os, "link", side_effect=foreign_appears_then_no_links):
                self.assertEqual(W.prepare_runtime_dir(str(runtime)), "")
            self.assertEqual((runtime / ".gitignore").read_bytes(), b"foreign\n")
            self.assertEqual(sorted(p.name for p in runtime.iterdir()), [".gitignore"])

    def test_non_git_runtime_uses_stable_state_and_exact_inheritance(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = base / "original"
            source.mkdir()
            artifact_root = base / "external-artifacts"
            artifact_root.mkdir()
            home = base / "home"
            xdg = base / "xdg"
            harness = base / "harness-state"
            digest = hashlib.sha256(str(artifact_root.resolve()).encode("utf-8")).hexdigest()

            cases = (
                ({"HOME": str(home)}, home / ".local/state/hearting/dispatch"),
                ({"HOME": str(home), "XDG_STATE_HOME": str(xdg)}, xdg / "hearting/dispatch"),
                ({"HOME": str(home), "XDG_STATE_HOME": str(xdg),
                  "HARNESS_STATE_ROOT": str(harness)}, harness / "dispatch"),
            )
            for environ, stable_root in cases:
                with self.subTest(environ=tuple(environ)):
                    expected = stable_root / "project-runtimes" / digest
                    candidate = W.runtime_dir_candidate(
                        artifact_root, environ, repository_kind="non-git", source_root=source)
                    self.assertEqual(candidate, str(expected))
                    self.assertFalse(expected.exists(), "candidate selection must not create runtime state")
                    inherited = {**environ, "AGENT_RUNTIME_DIR": str(expected)}
                    self.assertEqual(W.runtime_dir_candidate(
                        artifact_root, inherited, repository_kind="non-git", source_root=source),
                        str(expected))

            self.assertEqual(W.runtime_dir_candidate(
                artifact_root, {"HOME": str(home)}, repository_kind="git", source_root=source),
                str(artifact_root.parent / ".agent_runtime"))
            self.assertEqual(W.runtime_dir_candidate(artifact_root, {}),
                             str(artifact_root.parent / ".agent_runtime"))

            unsafe_generated = (
                home / ".local/state/hearting/dispatch/project-runtimes" / ("f" * 64),
                home / ".local/state/hearting/dispatch/project-runtimes" / digest / "suffix",
                home / ".local/state/hearting/dispatch/project-runtimes" / (digest + "0"),
            )
            for value in unsafe_generated:
                with self.subTest(value=value):
                    self.assertEqual(W.runtime_dir_candidate(
                        artifact_root, {"HOME": str(home), "AGENT_RUNTIME_DIR": str(value)},
                        repository_kind="non-git", source_root=source), "")

            dedicated = base.parent / f"{base.name}-dedicated-runtime"
            self.assertEqual(W.runtime_dir_candidate(
                artifact_root, {"AGENT_RUNTIME_DIR": str(dedicated)},
                repository_kind="non-git", source_root=source), str(dedicated))
            self.assertEqual(W.runtime_dir_candidate(
                artifact_root, {"HOME": str(home), "XDG_STATE_HOME": "relative"},
                repository_kind="non-git", source_root=source), "")
            # A broken state source cannot displace a valid explicit override.
            self.assertEqual(W.runtime_dir_candidate(
                artifact_root, {"XDG_STATE_HOME": "relative", "AGENT_RUNTIME_DIR": str(dedicated)},
                repository_kind="non-git", source_root=source), str(dedicated))

    def test_non_git_generated_runtime_fails_closed_on_source_artifact_release_and_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = base / "source"
            source.mkdir()
            artifact_root = base / "artifacts"
            artifact_root.mkdir()
            digest = hashlib.sha256(str(artifact_root.resolve()).encode("utf-8")).hexdigest()

            self.assertEqual(W.runtime_dir_candidate(
                artifact_root, {"HARNESS_STATE_ROOT": str(source)},
                repository_kind="non-git", source_root=source), "")
            self.assertEqual(W.runtime_dir_candidate(
                artifact_root, {"HARNESS_STATE_ROOT": str(artifact_root)},
                repository_kind="non-git", source_root=source), "")
            self.assertEqual(W.runtime_dir_candidate(
                artifact_root, {"HARNESS_STATE_ROOT": str(base / ".harness/releases/v1/state")},
                repository_kind="non-git", source_root=source), "")
            home_state = base / ".local/state/hearting/dispatch/project-runtimes"
            home_digest = hashlib.sha256(str(artifact_root.resolve()).encode("utf-8")).hexdigest()
            self.assertEqual(W.runtime_dir_candidate(
                artifact_root, {"HOME": str(base)}, repository_kind="non-git",
                source_root=base), str(home_state / home_digest))

            state = base / "state"
            stable = state / "dispatch"
            runtimes = stable / "project-runtimes"
            outside = base / "outside"
            outside.mkdir()
            stable.mkdir(parents=True)
            runtimes.symlink_to(outside, target_is_directory=True)
            self.assertEqual(W.runtime_dir_candidate(
                artifact_root, {"HARNESS_STATE_ROOT": str(state)},
                repository_kind="non-git", source_root=source), "")
            runtimes.unlink()
            runtimes.mkdir()
            (runtimes / digest).symlink_to(outside, target_is_directory=True)
            self.assertEqual(W.runtime_dir_candidate(
                artifact_root, {"HARNESS_STATE_ROOT": str(state)},
                repository_kind="non-git", source_root=source), "")
            self.assertEqual(list(outside.iterdir()), [])

    def test_non_git_generated_runtime_omits_namespace_parent_alias_before_preparation(self):
        for location, inherited in (("home", False), ("xdg", False), ("home", True)):
            for marker in (None, b"*\n"):
                with self.subTest(location=location, inherited=inherited, marker=marker), \
                        tempfile.TemporaryDirectory() as tmp:
                    base = Path(tmp)
                    source, artifacts, home = (base / name for name in ("source", "artifacts", "home"))
                    for path in (source, artifacts, home):
                        path.mkdir()
                    (source / "user.txt").write_bytes(b"preserve source\n")
                    (artifacts / "report.txt").write_bytes(b"preserve artifact\n")
                    values = {"HOME": str(home)}
                    if location == "xdg":
                        values["XDG_STATE_HOME"] = str(base / "xdg")
                    namespace = DC.stable_state_root(values) / "project-runtimes"
                    namespace.mkdir(parents=True)
                    (namespace / "other-project").mkdir()
                    (namespace / "other-project" / "checkpoint").write_bytes(b"preserve runtime\n")
                    if marker is not None:
                        (namespace / ".gitignore").write_bytes(marker)
                    digest = hashlib.sha256(str(artifacts.resolve()).encode("utf-8")).hexdigest()
                    alias = namespace / digest
                    alias.symlink_to(namespace, target_is_directory=True)
                    if inherited:
                        values["AGENT_RUNTIME_DIR"] = str(alias)

                    def snapshot():
                        return {str(path.relative_to(base)):
                                ("link", os.readlink(path)) if path.is_symlink() else
                                ("file", path.read_bytes(), path.stat().st_mtime_ns) if path.is_file() else
                                ("dir",) for path in base.rglob("*")}

                    before = snapshot()
                    candidate = W.runtime_dir_candidate(
                        artifacts, values, repository_kind="non-git", source_root=source)
                    record = {"campaign_id": "camp_test", "cycle_id": "cyc_test", "producer_id": "prod_test"}
                    route = {"source_commit": "unversioned", "cwd": str(source)}
                    with mock.patch.dict(os.environ, values, clear=True), \
                            patch_split(AP, "cycle_dir", return_value=artifacts / "cycle"), \
                            mock.patch("artifact_workflow_groups.group_for_cycle", return_value=None):
                        produced = AP._env_for(artifacts, record, route)
                    prepared = C.prepare_runtime_root(
                        str(artifacts), values, repository_kind="non-git", source_root=str(source))
                    self.assertEqual({"candidate": candidate, "producer": produced.get("AGENT_RUNTIME_DIR", ""),
                                      "prepared": prepared, "snapshot_unchanged": snapshot() == before},
                                     {"candidate": "", "producer": "", "prepared": "", "snapshot_unchanged": True})

    def test_non_git_parent_alias_keeps_existing_outside_home_explicit_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = base / "source"
            artifacts = source / ".agent_reports"
            source.mkdir()
            artifacts.mkdir()
            values = {"HOME": str(base / "home"), "XDG_STATE_HOME": str(base / "xdg")}
            namespace = DC.stable_state_root(values) / "project-runtimes"
            namespace.mkdir(parents=True)
            digest = hashlib.sha256(str(artifacts.resolve()).encode("utf-8")).hexdigest()
            alias = namespace / digest
            alias.symlink_to(namespace, target_is_directory=True)
            for explicit in (alias, namespace):
                with self.subTest(explicit=explicit):
                    # This is a generic dedicated override outside HOME, even
                    # when the generated candidate itself cannot be used.
                    self.assertEqual(W.runtime_dir_candidate(
                        artifacts, {**values, "AGENT_RUNTIME_DIR": str(explicit)},
                        repository_kind="non-git", source_root=source), str(namespace))
            self.assertFalse((namespace / ".gitignore").exists())

    def test_non_git_generated_runtime_keeps_safe_canonical_aliases_and_lazy_preparation(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source, artifacts = base / "source", base / "artifacts"
            source.mkdir()
            artifacts.mkdir()
            artifact_alias = base / "artifact-alias"
            artifact_alias.symlink_to(artifacts, target_is_directory=True)
            values = {"HOME": str(base / "home")}
            stable = DC.stable_state_root(values)
            namespace = stable / "canonical-runtimes"
            namespace.mkdir(parents=True)
            (stable / "project-runtimes").symlink_to(namespace, target_is_directory=True)
            digest = hashlib.sha256(str(artifacts.resolve()).encode("utf-8")).hexdigest()
            expected = namespace / "dedicated-runtime"
            (namespace / digest).symlink_to(expected, target_is_directory=True)
            for root in (artifacts, artifact_alias):
                for override in ({}, {"AGENT_RUNTIME_DIR": str(namespace / digest)},
                                 {"AGENT_RUNTIME_DIR": str(expected)}):
                    with self.subTest(root=root, override=override):
                        self.assertEqual(W.runtime_dir_candidate(
                            root, {**values, **override}, repository_kind="non-git", source_root=source),
                            str(expected))
                        self.assertFalse(expected.exists(), "selection must remain pure")
            self.assertEqual(C.prepare_runtime_root(
                str(artifact_alias), values, repository_kind="non-git", source_root=str(source)), str(expected))
            marker = expected / ".gitignore"
            before = marker.read_bytes(), marker.stat().st_mtime_ns
            self.assertEqual(C.prepare_runtime_root(
                str(artifacts), values, repository_kind="non-git", source_root=str(source)), str(expected))
            self.assertEqual((marker.read_bytes(), marker.stat().st_mtime_ns), before)
            self.assertEqual(before[0], b"*\n")
            self.assertEqual(list(source.iterdir()), [])
            self.assertEqual(list(artifacts.iterdir()), [])

    def test_producer_passes_only_validated_unversioned_route_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            source = base / "original"
            source.mkdir()
            artifact_root = base / "external-artifacts"
            artifact_root.mkdir()
            home = base / "home"
            record = {"campaign_id": "camp_test", "cycle_id": "cyc_test", "producer_id": "prod_test"}
            route = {"source_commit": "unversioned", "cwd": str(source)}
            values = {"HOME": str(home)}
            with mock.patch.dict(os.environ, values, clear=True), \
                    patch_split(AP, "cycle_dir", return_value=base / "cycle"), \
                    mock.patch("artifact_workflow_groups.group_for_cycle", return_value=None):
                produced = AP._env_for(artifact_root, record, route)
                legacy = AP._env_for(artifact_root, record, {"source_commit": "abc123", "cwd": str(source)})
                route_free = AP._env_for(artifact_root, record)
            expected = W.runtime_dir_candidate(
                artifact_root, values, repository_kind="non-git", source_root=source)
            self.assertEqual(produced["AGENT_RUNTIME_DIR"], expected)
            self.assertEqual(W.runtime_dir_candidate(
                artifact_root, {**values, **produced}, repository_kind="non-git",
                source_root=source), expected)
            self.assertEqual(legacy["AGENT_RUNTIME_DIR"], str(artifact_root.parent / ".agent_runtime"))
            self.assertEqual(route_free["AGENT_RUNTIME_DIR"], str(artifact_root.parent / ".agent_runtime"))
            self.assertFalse(Path(expected).exists(), "producer environment issuance must not prepare runtime")

    def test_home_source_uses_only_exact_managed_default_and_preserves_boundaries(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            home = base / "home"
            home.mkdir()
            artifact_root = base / "artifacts"
            artifact_root.mkdir()
            source = home.resolve()
            cases = (
                ({"HOME": str(home)}, home / ".local/state/hearting/dispatch"),
                ({"HOME": str(home), "XDG_STATE_HOME": str(home / ".state")},
                 home / ".state/hearting/dispatch"),
            )
            for values, stable in cases:
                digest = hashlib.sha256(str(artifact_root.resolve()).encode("utf-8")).hexdigest()
                expected = stable / "project-runtimes" / digest
                candidate = W.runtime_dir_candidate(
                    artifact_root, values, repository_kind="non-git", source_root=source)
                self.assertEqual(candidate, str(expected))
                self.assertFalse(expected.exists())
                self.assertEqual(W.runtime_dir_candidate(
                    artifact_root, {**values, "AGENT_RUNTIME_DIR": candidate},
                    repository_kind="non-git", source_root=source), str(expected))
                record = {"campaign_id": "camp_test", "cycle_id": "cyc_test", "producer_id": "prod_test"}
                route = {"source_commit": "unversioned", "cwd": str(source)}
                with mock.patch.dict(os.environ, values, clear=True), \
                        patch_split(AP, "cycle_dir", return_value=artifact_root / "cycle"), \
                        mock.patch("artifact_workflow_groups.group_for_cycle", return_value=None):
                    produced = AP._env_for(artifact_root, record, route)
                self.assertEqual(produced.get("AGENT_RUNTIME_DIR"), str(expected))
                self.assertEqual(C.prepare_runtime_root(
                    str(artifact_root), values, repository_kind="non-git", source_root=str(source)),
                    str(expected))
                self.assertEqual((expected / ".gitignore").read_bytes(), b"*\n")

            stable = home / ".local/state/hearting/dispatch"
            namespace = stable / "project-runtimes"
            outside = base / "outside-runtime"
            outside.mkdir()
            namespace.mkdir(parents=True, exist_ok=True)
            (namespace / "other-project").mkdir()
            self.assertEqual(W.runtime_dir_candidate(
                artifact_root, {"HOME": str(home), "AGENT_RUNTIME_DIR": str(namespace / "other-project")},
                repository_kind="non-git", source_root=source), "")
            alias = namespace / "alias"
            alias.symlink_to(outside, target_is_directory=True)
            self.assertEqual(W.runtime_dir_candidate(
                artifact_root, {"HOME": str(home), "AGENT_RUNTIME_DIR": str(alias)},
                repository_kind="non-git", source_root=source), "")
            self.assertEqual(W.runtime_dir_candidate(
                namespace, {"HOME": str(home)}, repository_kind="non-git",
                source_root=source), "")

    def test_nested_producer_environment_and_child_prompt_keep_default_runtime(self):
        with tempfile.TemporaryDirectory() as tmp:
            project = Path(tmp) / "project"
            artifact_root = project / ".agent_reports"
            artifact_root.mkdir(parents=True)
            runtime = project / ".agent_runtime"
            record = {"campaign_id": "camp_test", "cycle_id": "cyc_test", "producer_id": "prod_test"}
            with mock.patch.dict(os.environ, {"AGENT_RUNTIME_DIR": str(runtime)}, clear=False), \
                    patch_split(AP, "cycle_dir", return_value=project / "child-cycle"), \
                    mock.patch("artifact_workflow_groups.group_for_cycle", return_value=None):
                child_env = AP._env_for(artifact_root, record)
            self.assertEqual(child_env["AGENT_RUNTIME_DIR"], str(runtime))
            self.assertEqual(W.runtime_dir_candidate(artifact_root, child_env), str(runtime))
            self.assertIn(f"- runtime_dir: {runtime}", W.artifact_context_prompt(child_env))

    def test_deterministic_fallback_types(self):
        self.assertEqual(W.resolve_worker_type(explicit=None, dispatch_depth=1), "owner")
        self.assertEqual(
            W.resolve_worker_type(explicit=None, dispatch_depth=2, route_node="test"),
            "stage",
        )
        self.assertEqual(
            W.resolve_worker_type(explicit=None, dispatch_depth=2, route_node="plan-review"),
            "review",
        )
        self.assertEqual(W.resolve_worker_type(explicit=None, dispatch_depth=2), "support")

    def test_worker_role_is_only_a_legacy_fallback(self):
        self.assertEqual(
            W.resolve_worker_type(
                explicit="support",
                dispatch_depth=2,
                worker_role="external-adversary",
                route_node="review",
            ),
            "support",
        )
        self.assertEqual(
            W.resolve_worker_type(explicit=None, dispatch_depth=2, worker_role="code-test"),
            "stage",
        )

    def test_explicit_and_profile_precedence(self):
        self.assertEqual(
            W.resolve_worker_type(
                explicit="review", dispatch_depth=1, profile_type="stage"
            ),
            "review",
        )
        self.assertEqual(
            W.resolve_worker_type(explicit=None, dispatch_depth=1, profile_type="support"),
            "support",
        )

    def test_explicit_frame_beats_depth_one_owner_fallback(self):
        # frame-universal (2026-09-10): a depth-1 frame node's explicit
        # worker_type must win over the dispatch_depth==1 "owner" fallback --
        # the same precedence already pinned for review at depth 1 above, now
        # pinned for frame too, so a depth-1 frame node is never silently
        # resolved away from "frame" (here to "owner"; elsewhere, if it ever
        # reached the unrelated topology-kind fallback, to "support").
        self.assertEqual(
            W.resolve_worker_type(explicit="frame", dispatch_depth=1),
            "frame",
        )
        self.assertEqual(
            W.resolve_worker_type(
                explicit="frame", dispatch_depth=1, worker_role="map-worker",
                route_node="frame",
            ),
            "frame",
        )

    def test_render_has_one_kernel_one_type_and_exact_handoff(self):
        rendered = W.render_worker_bootstrap(ROOT, "stage")
        self.assertEqual(rendered.count("# Portable Worker Kernel"), 1)
        self.assertEqual(rendered.count("# Worker Type:"), 1)
        self.assertIn(HANDOFF, rendered)
        self.assertIn("nothing after them", rendered)
        self.assertNotIn("```text\nartifact:", rendered)
        self.assertNotIn("# Worker Type: Owner", rendered)
        self.assertNotIn("# Worker Type: Review", rendered)

    def test_recurring_terminal_contract_is_the_kernel_section_only(self):
        contract = W.worker_terminal_contract(ROOT)
        self.assertIn(contract, W.render_worker_bootstrap(ROOT, "stage"))
        self.assertIn(HANDOFF, contract)
        self.assertIn("runtime_wait: registered-children", contract)
        self.assertIn("assigned completion", contract)
        prose = " ".join(contract.split())
        self.assertIn("Continue in the same attempt while you can make progress within the approved scope.", prose)
        self.assertIn(
            "Use `BLOCKED` only when no judgment was reached and missing authority, missing input, "
            "an unresolved runtime condition, or a person's decision prevents further progress.",
            prose,
        )
        self.assertIn("Name what blocks progress on the blocker line.", prose)
        self.assertNotIn("assigned items left unfinished", prose)
        self.assertNotIn("Portable Worker Kernel", contract)
        self.assertNotIn("memory lifecycle", contract)
        self.assertNotIn("worker-terminal-contract:", W.render_worker_bootstrap(ROOT, "stage"))

    def test_a_registered_worker_ends_blocked_instead_of_asking_a_native_question(self):
        # No supervisor reads a registered worker's native question tool, so the one way a
        # worker asks a person is the blocker line of its terminal response.
        for worker_type in ("owner", "stage", "review", "support", "frame"):
            with self.subTest(worker_type=worker_type):
                rendered = W.render_worker_bootstrap(ROOT, worker_type)
                self.assertIn("native question tool", rendered)
                self.assertIn("`accepted`", rendered)
                self.assertIn("blocker line", rendered)
                self.assertIn("`BLOCKED`", rendered)
        contract = W.worker_terminal_contract(ROOT)
        self.assertIn("native question tool", contract)
        self.assertIn(HANDOFF, contract)
        self.assertIn("runtime_wait: registered-children", contract)

    def test_task_publication_scope_stays_with_the_approved_owner(self):
        owner = W.render_worker_bootstrap(ROOT, "owner")
        self.assertIn("When the sealed entry scope is `complete`", owner)
        self.assertIn("sealed entry scope is `complete`", owner)
        self.assertIn("only `report` withholds it", owner)
        self.assertIn("ordinary non-force push", owner)
        self.assertIn("request wording is not an additional authorization test.", owner)
        self.assertIn("supervisor responsibilities", owner)
        for worker_type in ("stage", "review", "support", "frame"):
            text = W.render_worker_bootstrap(ROOT, worker_type)
            self.assertIn("Stage, review, support, and frame workers do not publish", text)
            self.assertNotIn("ordinary non-force push", text)

    def test_ordinary_worker_does_not_receive_chain_bookkeeping(self):
        for worker_type in W.WORKER_TYPES:
            text=W.render_worker_bootstrap(ROOT,worker_type)
            self.assertNotIn("after at most three",text)
            self.assertNotIn("Native helper support",text)
        self.assertIn("No per-tool heartbeat",W.runtime_progress_prompt())

    def test_render_appends_unit_persona_body(self):
        bare = W.render_worker_bootstrap(ROOT, "review")
        rendered = W.render_worker_bootstrap(ROOT, "review", unit="qa/code-review")
        self.assertTrue(rendered.startswith(bare.rstrip("\n")))
        self.assertIn("# Unit: qa/code-review", rendered)
        self.assertNotIn("worker_type: review\n", rendered)  # frontmatter stripped
        self.assertEqual(rendered.count("# Portable Worker Kernel"), 1)
        self.assertEqual(rendered.count("# Worker Type:"), 1)

    def test_review_stance_is_carried_once_just_before_the_unit_body(self):
        rendered = W.render_worker_bootstrap(ROOT, "review", unit="qa/code-review")
        self.assertEqual(rendered.count("Refute first"), 1)
        self.assertNotIn("# Shared Fragment: Review Stance", rendered)
        self.assertNotIn("> Referenced by every review", rendered)
        stance_at = rendered.index("Review adversarially by default")
        self.assertLess(stance_at, rendered.index("# Unit: qa/code-review"))
        self.assertLess(rendered.index("# Worker Type:"), stance_at)

    def test_review_stance_reaches_the_five_auxiliary_checks(self):
        for unit in ("assumption-check", "edge-case-check", "failure-mode-check",
                     "simplicity-check", "test-gap-check"):
            with self.subTest(unit=unit):
                text = W.render_worker_bootstrap(ROOT, "review", unit=f"qa/{unit}")
                self.assertEqual(text.count("Refute first"), 1)

    def test_unit_without_stance_renders_its_body_only(self):
        body = W.unit_persona_body(ROOT, "dev/backend")
        bare = W.render_worker_bootstrap(ROOT, "stage")
        self.assertEqual(W.render_worker_bootstrap(ROOT, "stage", unit="dev/backend"),
                         bare + "\n" + body + "\n")
        self.assertNotIn("Refute first", bare + body)

    def test_unresolvable_stance_ref_renders_body_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "roles" / "worker-types").mkdir(parents=True)
            (root / "roles" / "units" / "qa").mkdir(parents=True)
            (root / "roles" / "worker-bootstrap.md").write_text("kernel\n")
            (root / "roles" / "worker-types" / "review.md").write_text("type\n")
            for name, ref in (("a", "_shared/missing.md"), ("b", "../../../outside.md")):
                (root / "roles" / "units" / "qa" / f"{name}.md").write_text(
                    f"---\nunit: qa/{name}\nstance: {ref}\n---\n\n# Unit: qa/{name}\nbody\n")
                (root / "outside.md").write_text("# T\n\nleaked stance\n")
                self.assertEqual(W.render_worker_bootstrap(root, "review", unit=f"qa/{name}"),
                                 f"kernel\n\ntype\n\n# Unit: qa/{name}\nbody\n")

    def test_reserved_and_absent_units_render_unchanged(self):
        bare = W.render_worker_bootstrap(ROOT, "owner")
        self.assertEqual(W.render_worker_bootstrap(ROOT, "owner", unit="_kernel/owner"), bare)
        self.assertEqual(W.render_worker_bootstrap(ROOT, "owner", unit=None), bare)
        self.assertIsNone(W.unit_persona_path(ROOT, "_kernel/resource"))
        self.assertIsNone(W.unit_persona_body(ROOT, None))

    def test_unknown_or_malformed_unit_fails_loud(self):
        with self.assertRaisesRegex(ValueError, "unknown unit"):
            W.unit_persona_path(ROOT, "qa/does-not-exist")
        with self.assertRaisesRegex(ValueError, "invalid unit ref"):
            W.unit_persona_path(ROOT, "../escape/path")
        with self.assertRaisesRegex(ValueError, "invalid unit ref"):
            W.render_worker_bootstrap(ROOT, "stage", unit="Bad/Unit")

    def test_unit_persona_path_points_into_catalog(self):
        path = W.unit_persona_path(ROOT, "editorial/report")
        self.assertEqual(path, ROOT / "roles" / "units" / "editorial" / "report.md")
        body = W.unit_persona_body(ROOT, "editorial/report")
        self.assertTrue(body.startswith("# Unit: editorial/report"))

    def test_profile_type_scalar(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "profiles").mkdir()
            (root / "profiles" / "x.yaml").write_text(
                "name: x\nworker_type: review\n", encoding="utf-8"
            )
            self.assertEqual(W.profile_worker_type(root, "x"), "review")

    def test_assigned_stage_contract(self):
        self.assertEqual(
            W.assigned_contract(
                capability="autopilot-code",
                worker_type="stage",
                route_node="test",
                completion_gate="code-test",
                root=ROOT,
            ),
            "code-test",
        )
        self.assertEqual(
            W.assigned_contract(
                capability="autopilot-code",
                worker_type="owner",
                route_node=None,
                root=ROOT,
            ),
            "autopilot-code",
        )
        self.assertEqual(
            W.assigned_contract(
                capability="autopilot-design",
                worker_type="support",
                route_node="refs",
                completion_gate="design-refs",
                root=ROOT,
            ),
            "design-refs",
        )
        self.assertEqual(
            W.assigned_contract(
                capability="autopilot-spec",
                worker_type="support",
                route_node="research",
                completion_gate="spec-research",
                root=ROOT,
            ),
            "autopilot-spec",
        )

    def test_topology_kind_maps_only_to_bootstrap_type(self):
        self.assertEqual(W.worker_type_for_kind("capability-owner"), "owner")
        self.assertEqual(W.worker_type_for_kind("pipeline-stage"), "stage")
        self.assertEqual(W.worker_type_for_kind("review-worker"), "review")
        self.assertEqual(W.worker_type_for_kind("map-worker"), "support")
        with self.assertRaises(ValueError):
            W.worker_type_for_kind("resource-runner")

    def test_frame_contract_is_its_unit_even_with_legacy_owner_default(self):
        self.assertEqual(W.assigned_contract(capability="autopilot-code",worker_type="frame",
            route_node="frame",explicit="autopilot-code",unit="plan/frame",root=ROOT),"plan/frame")


class NodeScopeTest(unittest.TestCase):
    def test_quick_owner_without_node_argument_gets_its_result_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            route_file = Path(tmp) / "route.json"
            route = {"capability": "autopilot-design", "cwd": tmp, "nodes": [{"id": "one-shot",
                     "kind": "capability-owner", "unit": "_kernel/owner", "dispatch_depth": 1,
                     "write_scope": ["designs/**", "render-output"], "outputs": ["designs/**"]}]}
            route_file.write_text(json.dumps(route))
            args = SimpleNamespace(worker_type="owner", route_file=str(route_file), route_node=None)
            prompt = W.declared_scope_prompt(args, {"AGENT_ARTIFACT_OUTPUT_DIR": tmp + "/artifacts"})
            self.assertIn("project_output_root=", prompt)
            route["capability"] = "autopilot-research"
            route_file.write_text(json.dumps(route))
            prompt = W.declared_scope_prompt(args, {"AGENT_ARTIFACT_OUTPUT_DIR": tmp + "/artifacts"})
            self.assertNotIn("project_output_root=", prompt)

    def test_owner_keeps_out_of_scope_research_and_design_results_in_the_cycle(self):
        for capability, scope, filename in (
            ("autopilot-research", "research/<topic>/**", "PC9-RESULT.md"),
            ("autopilot-design", "designs/**", "NEWREC-DESIGN-RESULT.md"),
        ):
            with self.subTest(capability=capability), tempfile.TemporaryDirectory() as tmp:
                root = Path(tmp)
                output = root / "campaigns/demo/cycle/artifacts"
                requested = root / "campaigns/demo/APP-PC/PAR-1215" / filename
                route = {"capability": capability, "cwd": str(root / "project"), "delivers": "deliverable",
                         "nodes": [{"id": "one-shot", "kind": "capability-owner", "unit": "_kernel/owner",
                                    "dispatch_depth": 1, "terminal": True, "write_scope": [scope, "render-output"]}]}
                route_file = root / "route.json"
                route_file.write_text(json.dumps(route), encoding="utf-8")
                args = SimpleNamespace(worker_type="owner", route_file=str(route_file), route_node=None)
                env = {"AGENT_ARTIFACT_OUTPUT_DIR": str(output)}
                task = W.assignment_prompt(args, f"Write the result to {requested}", env)
                self.assertIn(str(requested), task)
                declared = W.declared_scope_prompt(args, env)
                self.assertIn(str(output / scope), declared)
                self.assertNotIn(str(requested), declared)
                self.assertIn("target.json", declared)
                contract = " ".join(W.render_worker_bootstrap(ROOT, "owner").split())
                for clause in ("result path outside your declared write scope", "finish the result in the cycle",
                               "record both paths in your report", "complete normally", "parent handles any shared copy"):
                    self.assertTrue(clause in contract, f"missing owner instruction: {clause}")

    def test_result_scope_uses_sealed_purpose_and_only_approved_applies(self):
        recipes = json.loads((ROOT / "capabilities" / "topologies.json").read_text())["recipes"]
        for name, node_id in (("autopilot-design", "handoff"), ("autopilot-research", "report")):
            recipe = next(row for row in recipes if row["capability"] == name)
            node = next(row for row in recipe["standard_plus"]["nodes"] if row["id"] == node_id)
            for scopes in (node["write_scope"], recipe["quick"]["write_scope"]):
                self.assertIn("render-output", scopes)
                scope = W.NodeScope("/artifacts", "/project", ("report/**",), tuple(scopes), "env")
                route = {"capability": name, "delivers": "deliverable"}
                prompt = W.node_scope_prompt(scope, route)
                self.assertIn("project_output_root=/project", prompt)
                self.assertIn('"applied": false', prompt)
                if name == "autopilot-research":
                    for purpose in (None, "reference"):
                        self.assertNotIn("project_output_root", W.node_scope_prompt(scope, {**route, "delivers": purpose}))
        code = W.NodeScope("/artifacts", "/worktree", (), ("source-scoped",), "env")
        route = {"capability": "autopilot-code", "applies": [
            {"path": "assets/logo.svg", "copy": "copy/logo.svg", "sha256": "a" * 64}],
            "chosen": [{"path": "option.html", "sha256": "b" * 64, "match": "changed-after-completion", "completed_sha256": "c" * 64}]}
        prompt = W.node_scope_prompt(code, route, "/route.json")
        self.assertIn("deliverables apply-check --route /route.json", prompt)
        self.assertIn("normal edit", prompt)
        self.assertIn("now differs from the finished design result", prompt)
        self.assertNotIn("Approved to replace", W.node_scope_prompt(code, {"capability": "autopilot-code", "hands_over": ["assets/logo.svg"]}))

    """Item 7: a stage worker's prompt must carry the route node's resolved
    (absolute) scope -- env binding first, the owner's producer binding
    second, and an explicit unbound statement when neither is available."""

    def _route(self, tmp: Path) -> Path:
        route_file = tmp / "route.json"
        route_file.write_text(json.dumps({
            "route_id": "rt-scope-test",
            "artifact_root": str(tmp / "artifact_root"),
            "nodes": [{
                "id": "research",
                "outputs": ["shards/research/notes.md"],
                "write_scope": ["spec/<component>/_internal/research/**"],
            }],
        }), encoding="utf-8")
        return route_file

    def test_sealed_scope_passes_the_exact_route_file_to_the_shared_resolver(self):
        node = {"id": "execute", "outputs": ["dev_logs/execute.md"],
                "write_scope": ["dev_logs/**"]}
        route = {"route_id": "rt-" + "a" * 16, "route_hash": "sha256:" + "a" * 64,
                 "artifact_root": "/tmp/artifacts", "nodes": [node]}
        context = SimpleNamespace(
            node=node, cycle_record=None, output_dir=None, source_worktree=Path("/worktree"),
            inherited_cycle_mismatch=False,
        )
        exact_file = "/tmp/noncanonical-route.json"
        with mock.patch("artifact_context.resolve_context", return_value=context) as resolver:
            W.resolve_node_scope(
                route, "execute", {}, route_file=exact_file,
                source_worktree="/linked-worktree", source_worktree_verified=True,
            )
        self.assertEqual(resolver.call_args.kwargs["route_file"], exact_file)
        self.assertEqual(resolver.call_args.kwargs["explicit"],
                         {"source_worktree": "/linked-worktree",
                          "source_worktree_verified": True})

    def test_stage_worker_prompt_carries_resolved_node_scope(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            route_file = self._route(root)
            cycle_dir = root / "artifact_root" / "campaigns" / "camp1" / "cyc1"
            env = {"AGENT_ARTIFACT_CYCLE_ID": "cyc1", "AGENT_ARTIFACT_CYCLE_DIR": str(cycle_dir)}
            args = SimpleNamespace(worker_type="stage", route_file=str(route_file), route_node="research")
            prompt = W.assignment_prompt(args, "do the research", env)
            self.assertIn(
                str(cycle_dir / "artifacts" / "spec" / "<component>" / "_internal" / "research" / "**"),
                prompt,
            )
            self.assertIn(str(cycle_dir / "artifacts" / "shards" / "research" / "notes.md"), prompt)

    def test_completion_precedence_applies_without_route_or_done_when(self):
        task = ("Original request: O1 record the first result; O2 calculate all group totals; "
                "O3 inspect every file and report the findings. Execution scope: report.")
        for worker_type in ("owner", "stage", "review", "support"):
            with self.subTest(worker_type=worker_type):
                prompt = W.assignment_prompt(SimpleNamespace(worker_type=worker_type), task, {})
                self.assertTrue(prompt.startswith("Assignment:\n" + task + "\n\n"))
                self.assertIn("Completion precedence:", prompt)
                self.assertIn("within the approved endpoint and this node's assigned scope", prompt)
                self.assertIn("Stop at an approved report endpoint", prompt)
                self.assertIn("a bounded stage completes only its assigned portion", prompt)
                self.assertIn("report it with the existing outcome semantics", prompt)
                self.assertIn("presenting the whole request as complete", prompt)
                self.assertNotIn("Done when (sealed ids", prompt)

    def test_bounded_stage_keeps_its_scope_and_report_endpoint(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            route_file = self._route(root)
            task = "Original request: O1, O2, O3. Execution scope: report."
            cycle_dir = root / "artifact_root" / "campaigns" / "camp1" / "cyc1"
            prompt = W.assignment_prompt(
                SimpleNamespace(worker_type="stage", route_file=str(route_file), route_node="research"),
                task,
                {"AGENT_ARTIFACT_CYCLE_ID": "cyc1", "AGENT_ARTIFACT_CYCLE_DIR": str(cycle_dir)},
            )
            self.assertTrue(prompt.startswith("Assignment:\n" + task + "\n\nCompletion precedence:"))
            self.assertIn(str(cycle_dir / "artifacts" / "shards" / "research" / "notes.md"), prompt)
            self.assertIn("approved report endpoint", prompt)
            self.assertNotIn("Done when (sealed ids", prompt)

    def test_child_prompt_uses_child_node_and_preserves_exact_review_cycle_context(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            artifact_root = root / "artifacts"
            artifact_root.mkdir()
            child_worktree = root / "child-worktree"
            child_worktree.mkdir()
            parent_worktree = root / "parent-worktree"
            parent_worktree.mkdir()
            route = {
                "capability": "autopilot-code",
                "effective_intensity": "standard",
                "artifact_root": str(artifact_root),
                "cwd": str(child_worktree),
                "slug": "child-review-binding",
                "slug_truncated": False,
                "nodes": [
                    {"id": "parent", "outputs": ["parent-report.md"],
                     "write_scope": ["parent/**"]},
                    {"id": "child", "outputs": ["dev_logs/child.md"],
                     "write_scope": ["dev_logs/**"]},
                ],
            }
            route["route_hash"] = route_identity.route_hash(route)
            route["route_id"] = route_identity.route_id_from_hash(route["route_hash"])
            route_file = root / "sealed-child-route.json"
            route_file.write_text(json.dumps(route), encoding="utf-8")

            jobs = root / "jobs.log"
            jobs.write_text("", encoding="utf-8")
            with mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(jobs)}, clear=True):
                cycle = AP.begin(
                    artifact_root, route_file=route_file, capability="autopilot-code",
                    intensity="standard", require_cycle=True,
                )
            cycle_record = AP.read_cycle_record(artifact_root, cycle["cycle_id"])
            self.assertEqual(cycle_record["route_id"], route["route_id"])
            self.assertEqual(cycle_record["route_hash"], route["route_hash"])
            self.assertEqual(cycle_record["producer_id"], cycle["producer_id"])
            cycle_dir = AP.cycle_dir(
                artifact_root, cycle["campaign_id"], cycle["cycle_id"], cycle_record)
            review_output_path = cycle_dir / "artifacts" / "plans" / "registered-review.md"
            review_output_path.parent.mkdir(parents=True, exist_ok=True)
            review_output_path.write_text("registered review fixture\n", encoding="utf-8")
            review_binding = AP.prepare_review_output_binding(
                artifact_root, cycle_id=cycle["cycle_id"], producer_id=cycle["producer_id"],
                attempt_id="att-child-review", review_output=review_output_path,
                capability="autopilot-code", unit="qa/code-review", worktree=child_worktree,
            )
            review_output = review_binding["output_path"]
            review_metadata = (
                "attempt_schema_version=2,attempt_id=att-child-review,dispatch_depth=1,"
                "transport=headless,execution_surface=registered-headless,registered_worker=1,"
                "worker_type=review,unit=qa/code-review,capability=autopilot-code,"
                f"artifact_root={artifact_root},worktree={child_worktree},"
                f"review_cycle_id={cycle['cycle_id']},review_producer_id={cycle['producer_id']},"
                f"review_output_locator_b64={review_binding['locator_b64']},"
                f"review_output_digest={review_binding['digest']}"
            )
            jobs.write_text(
                f"2026-10-16T00:00:00Z\topen\t{child_worktree}\t{child_worktree}\t"
                f"review\t{review_metadata}\n",
                encoding="utf-8",
            )
            parent_env = {
                "AGENT_ARTIFACT_ROOT": str(artifact_root),
                "AGENT_ARTIFACT_CAMPAIGN_ID": cycle["campaign_id"],
                "AGENT_ARTIFACT_CYCLE_ID": cycle["cycle_id"],
                "AGENT_ARTIFACT_PRODUCER_ID": cycle["producer_id"],
                "AGENT_ARTIFACT_CYCLE_DIR": str(cycle_dir),
                "AGENT_ARTIFACT_OUTPUT_DIR": str(cycle_dir / "artifacts"),
                "AGENT_DISPATCH_JOBS": str(jobs),
                "AGENT_DISPATCH_ATTEMPT_ID": "att-parent-review",
                "AGENT_DISPATCH_PARENT_ATTEMPT_ID": "att-grandparent",
                "AGENT_DISPATCH_WORKTREE": str(parent_worktree),
                "AGENT_DISPATCH_UNIT": "qa/code-review",
                "AGENT_REVIEW_OUTPUT": review_output,
                "AGENT_REVIEW_CYCLE_ID": cycle["cycle_id"],
                "AGENT_REVIEW_PRODUCER_ID": cycle["producer_id"],
                "AGENT_ROUTE_ID": route["route_id"],
                "AGENT_ROUTE_NODE": "parent",
            }
            original_env = dict(parent_env)
            args = SimpleNamespace(
                worker_type="stage", route_file=str(route_file), route_id=route["route_id"],
                artifact_root=str(artifact_root), route_node="child", worktree=str(child_worktree),
                parent_attempt_id="att-grandparent", attempt_id="att-child-review",
            )
            observed_bindings = []

            production_validator = DC.validate_review_output_binding

            def validate_review_binding(jobs_path, **kwargs):
                result = production_validator(jobs_path, **kwargs)
                observed_bindings.append((dict(kwargs), result))
                return result

            for worker_type in ("stage", "frame"):
                args.worker_type = worker_type
                with self.subTest(worker_type=worker_type), \
                     patch_split(AP, "load_route", wraps=AP.load_route) as route_loader, \
                     patch_split(DC, "validate_review_output_binding",
                                       side_effect=validate_review_binding) as review_validator:
                    prompt = W.assignment_prompt(args, "prepare the child", parent_env)

                self.assertIn(str(cycle_dir / "artifacts" / "dev_logs" / "child.md"), prompt)
                self.assertNotIn("parent-report.md", prompt)
                self.assertEqual(len(observed_bindings), 1)
                validated, actual_binding = observed_bindings.pop()
                self.assertEqual(validated["attempt_id"], "att-child-review")
                self.assertEqual(validated["output_path"], review_output)
                self.assertEqual(validated["cycle_id"], cycle["cycle_id"])
                self.assertEqual(validated["producer_id"], cycle["producer_id"])
                self.assertEqual(validated["capability"], "autopilot-code")
                self.assertEqual(validated["unit"], "qa/code-review")
                self.assertEqual(Path(validated["worktree"]), child_worktree)
                self.assertEqual(Path(validated["artifact_root"]), artifact_root)
                self.assertEqual(actual_binding["attempt_id"], "att-child-review")
                self.assertEqual(actual_binding["output_path"], review_output)
                self.assertEqual(actual_binding["cycle_id"], cycle["cycle_id"])
                self.assertEqual(actual_binding["producer_id"], cycle["producer_id"])
                self.assertEqual(actual_binding["worktree"], str(child_worktree))
                self.assertEqual(actual_binding["artifact_root"], str(artifact_root))
                self.assertEqual(actual_binding["digest"], review_binding["digest"])
                self.assertEqual(actual_binding["_registry_status"], "open")
                review_validator.assert_called_once()
                route_loader.assert_called()
                self.assertTrue(any(
                    call.args[0] == artifact_root
                    and call.args[1] == route_file
                    and call.kwargs.get("expected_identity") == route
                    for call in route_loader.call_args_list
                ), "scope resolution must use the production loader for the sealed route")
                self.assertEqual(parent_env, original_env)

            with self.assertRaises(DC.DispatchContractError) as wrong_attempt:
                production_validator(
                    jobs, attempt_id="att-unregistered-review", output_path=review_output,
                    cycle_id=cycle["cycle_id"], producer_id=cycle["producer_id"],
                    capability="autopilot-code", unit="qa/code-review",
                    worktree=child_worktree, artifact_root=artifact_root,
                )
            self.assertEqual(wrong_attempt.exception.reason, "review-attempt-not-unique")

            with self.assertRaises(DC.DispatchContractError) as wrong_output:
                production_validator(
                    jobs, attempt_id="att-child-review",
                    output_path=cycle_dir / "artifacts" / "plans" / "other-review.md",
                    cycle_id=cycle["cycle_id"], producer_id=cycle["producer_id"],
                    capability="autopilot-code", unit="qa/code-review",
                    worktree=child_worktree, artifact_root=artifact_root,
                )
            self.assertEqual(wrong_output.exception.reason, "review-binding-locator-mismatch")

    def test_code_one_shot_owns_approved_cycle_deliverables_and_source_is_not_an_artifact(self):
        recipes = json.loads((ROOT / "capabilities" / "topologies.json").read_text(encoding="utf-8"))["recipes"]
        sealed = next(recipe for recipe in recipes if recipe["capability"] == "autopilot-code")["quick"]["write_scope"]
        # what a quick code route seals today (read from the recipe, so a change there is seen here),
        # and the two entries routes sealed before the recipe also published its spec
        for write_scope in (sealed, ["source-scoped", "plans/<cycle>/**"]):
            with self.subTest(write_scope=write_scope):
                self._assert_code_one_shot_scope(write_scope)

    def _assert_code_one_shot_scope(self, write_scope):
        declared = ["/primary/cycle/artifacts/" + entry for entry in write_scope if entry != "source-scoped"]
        node = {"id": "one-shot", "kind": "capability-owner", "unit": "_kernel/owner",
                "write_scope": list(write_scope)}
        route = {"capability": "autopilot-code", "effective_intensity": "quick",
                 "cwd": "/task/worktree", "nodes": [node]}
        before = json.dumps(route, sort_keys=True)
        env = {"AGENT_ARTIFACT_OUTPUT_DIR": "/primary/cycle/artifacts"}
        scope = W.resolve_node_scope(route, "one-shot", env)
        artifacts, source = W._resolved_write_scopes(scope)
        self.assertEqual(artifacts, ["/primary/cycle/artifacts/**"])
        self.assertEqual(source, ["/task/worktree/**"])
        self.assertIn("approved task", W.node_scope_prompt(scope))
        self.assertEqual(json.dumps(route, sort_keys=True), before)
        for changed in ({"capability": "autopilot-lab"},):
            narrow = W.resolve_node_scope({**route, **changed}, "one-shot", env)
            self.assertEqual(W._resolved_write_scopes(narrow)[0], declared)
        # the owner is the one that makes the work (a `one-shot` node), at any intensity: the middle cell's
        # owner (standard) holds the same wide scope; a team owner (no `one-shot` node) keeps the narrow one
        wide = W.resolve_node_scope({**route, "effective_intensity": "standard"}, "one-shot", env)
        self.assertEqual(W._resolved_write_scopes(wide)[0], ["/primary/cycle/artifacts/**"])
        team = {**route, "effective_intensity": "standard", "nodes": [{**node, "id": "execute"}]}
        narrow = W.resolve_node_scope(team, "execute", env)
        self.assertEqual(W._resolved_write_scopes(narrow)[0], declared)
        # a scope that names anything else is not the one-shot's reporting default and stays as sealed
        other = {**route, "nodes": [{**node, "write_scope": [*write_scope, "reviews/**"]}]}
        self.assertEqual(W._resolved_write_scopes(W.resolve_node_scope(other, "one-shot", env))[0],
                         [*declared, "/primary/cycle/artifacts/reviews/**"])
        # nor is one without the cycle's plans
        no_plans = {**route, "nodes": [{**node, "write_scope": ["source-scoped", "spec/**"]}]}
        self.assertEqual(W._resolved_write_scopes(W.resolve_node_scope(no_plans, "one-shot", env))[0],
                         ["/primary/cycle/artifacts/spec/**"])
        # a sealed route (the only kind a real assignment sees) takes the shared resolver's branch
        sealed_route = {**route, "route_id": "rt-" + "a" * 16, "route_hash": "sha256:" + "a" * 64,
                        "artifact_root": "/primary"}
        context = SimpleNamespace(node=node, cycle_record=None, output_dir=Path("/primary/cycle/artifacts"),
                                  source_worktree=Path("/task/worktree"), inherited_cycle_mismatch=False)
        with mock.patch("artifact_context.resolve_context", return_value=context):
            sealed_scope = W.resolve_node_scope(sealed_route, "one-shot", env)
        self.assertEqual(W._resolved_write_scopes(sealed_scope)[0], ["/primary/cycle/artifacts/**"])
        unbound = W.resolve_node_scope(route, "one-shot", {})
        self.assertIn("do not write durable artifacts", W.node_scope_prompt(unbound))

    def test_project_document_target_and_process_records_have_distinct_locations(self):
        node = {"id": "draft-production", "write_scope": ["target-artifact", "draft/**"],
                "outputs": ["draft/**"]}
        route = {"capability": "autopilot-draft", "cwd": "/project", "nodes": [node]}
        scope = W.resolve_node_scope(route, "draft-production",
                                     {"AGENT_ARTIFACT_OUTPUT_DIR": "/records/cycle/artifacts"})
        prompt = W.node_scope_prompt(scope)
        self.assertIn("project_document_root=/project", prompt)
        self.assertIn("from the first draft", prompt)
        self.assertIn("path and content version", prompt)
        self.assertIn("/records/cycle/artifacts/draft/**", prompt)
        self.assertNotIn("Source is read-only", prompt)
        review = W.resolve_node_scope({**route, "nodes": [{"id": "review", "write_scope": ["reviews/**"]}]},
                                      "review", {"AGENT_ARTIFACT_OUTPUT_DIR": "/records/cycle/artifacts"})
        self.assertIn("Source is read-only", W.node_scope_prompt(review))

    def test_a_stage_that_runs_an_experiment_hears_that_the_scope_is_about_its_records(self):
        """A smoke whose run writes its raw results outside the declared scope stopped before running it."""
        told = "goes to the folder its spec or the request names for it, else to the raw results folder above."
        nodes = [{"id": node_id, "write_scope": ["reviews/smoke/**", "reviews/smoke-attestation.json"]}
                 for node_id in ("eval-spec", "eval-smoke", "eval-run", "report")]
        with tempfile.TemporaryDirectory() as tmp:
            route_file = Path(tmp) / "route.json"
            route_file.write_text(json.dumps({"capability": "autopilot-lab", "cwd": tmp, "nodes": nodes}), encoding="utf-8")
            env = {"AGENT_ARTIFACT_OUTPUT_DIR": f"{tmp}/cycle/artifacts"}
            for node in nodes:
                args = SimpleNamespace(worker_type="review", route_file=str(route_file), route_node=node["id"])
                runs = node["id"] in ("eval-smoke", "eval-run")
                for prompt in (W.assignment_prompt(args, "Check it", env), W.declared_scope_prompt(args, env)):
                    self.assertEqual(prompt.count(told), int(runs), node["id"])
                    if runs:
                        self.assertLess(prompt.index("artifact_write_scope="), prompt.index(told))

    def test_scope_resolves_from_producer_binding_without_env(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            route_file = self._route(root)
            cycle_dir = root / "artifact_root" / "campaigns" / "camp1" / "cyc1"
            args = SimpleNamespace(
                worker_type="stage", route_file=str(route_file), route_node="research",
                parent_attempt_id="att-owner",
            )
            binding = T.ProducerBindingResult(
                "loaded", root / "binding.json",
                {"campaign_id": "camp1", "cycle_id": "cyc1"}, "digest", True,
            )
            with mock.patch.object(T, "load_producer_binding", return_value=binding), \
                 patch_split(AP, "cycle_dir", return_value=cycle_dir):
                prompt = W.assignment_prompt(args, "do the research", {})
            self.assertIn(
                str(cycle_dir / "artifacts" / "spec" / "<component>" / "_internal" / "research" / "**"),
                prompt,
            )

    def test_scope_unbound_is_stated_not_guessed(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            route_file = self._route(root)
            args = SimpleNamespace(worker_type="stage", route_file=str(route_file), route_node="research")
            prompt = W.assignment_prompt(args, "do the research", {})
            self.assertIn("no open cycle is bound", prompt)
            self.assertNotIn(str(root / "artifact_root"), prompt)

    def test_inputs_compose_took_from_an_earlier_cycle_are_named_by_absolute_path(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            route_file = root / "route.json"
            node = {"id": "execute", "outputs": ["dev_logs/execute.md"], "write_scope": ["dev_logs/**"],
                    "inputs": ["plan.md", "task"],
                    "input_sources": {"plan.md": {"cycle_id": "cyc_1", "path": "campaigns/c/cyc_1/artifacts/plan.md"}}}
            route_file.write_text(json.dumps({"route_id": "rt-src", "cwd": str(root), "artifact_root": str(root / "reports"),
                                              "nodes": [node, {"id": "test", "outputs": [], "write_scope": []}]}),
                                  encoding="utf-8")
            args = SimpleNamespace(worker_type="stage", route_file=str(route_file), route_node="execute")
            prompt = W.assignment_prompt(args, "edit module", {})
            self.assertIn("plan.md=" + str(root / "reports/campaigns/c/cyc_1/artifacts/plan.md"), prompt)
            args.route_node = "test"                                     # a node with no earlier-cycle input
            self.assertNotIn("earlier cycle", W.assignment_prompt(args, "run tests", {}))

    def test_source_and_test_scope_stay_in_worktree_while_reports_use_cycle(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            worktree = root / "linked-worktree"
            (worktree / "tests").mkdir(parents=True)
            (worktree / "module.py").write_text("before\n", encoding="utf-8")
            route_file = root / "route.json"
            route_file.write_text(json.dumps({
                "route_id": "rt-source-scope", "cwd": str(worktree),
                "artifact_root": str(root / "artifacts"),
                "nodes": [{"id": "execute", "outputs": ["dev_logs/execute.md"],
                           "write_scope": ["source/**", "source-alternative/**", "tests/**",
                                           str(root / "explicit-artifact.md")]}],
            }), encoding="utf-8")
            cycle_output = root / "canonical" / "artifacts"
            args = SimpleNamespace(worker_type="stage", route_file=str(route_file), route_node="execute")
            prompt = W.assignment_prompt(args, "edit module", {
                "AGENT_ARTIFACT_OUTPUT_DIR": str(cycle_output),
            })
            self.assertIn(str(worktree), prompt)
            self.assertIn(str(worktree / "tests"), prompt)
            self.assertIn(str(cycle_output / "dev_logs" / "execute.md"), prompt)
            self.assertIn(str(root / "explicit-artifact.md"), prompt)
            self.assertNotIn(str(cycle_output / "source"), prompt)
            (worktree / "module.py").write_text("after\n", encoding="utf-8")
            (cycle_output / "dev_logs").mkdir(parents=True)
            (cycle_output / "dev_logs" / "execute.md").write_text("handoff\n", encoding="utf-8")
            self.assertEqual((worktree / "module.py").read_text(), "after\n")
            self.assertTrue((cycle_output / "dev_logs" / "execute.md").is_file())


class OwnerGatePromptTest(unittest.TestCase):
    """The owner's assignment names the approval gate on a node it executes itself.

    Text only: the gate is still enforced by the runtime. The one shared renderer serves all
    three adapters, so one rendering test plus a check that each adapter calls it covers them.
    """

    def _route(self, tmp: Path, *, bound=True, owner_node=True) -> Path:
        node = {"id": "transaction", "kind": "capability-owner", "unit": "_kernel/owner",
                "dispatch_depth": 1, "terminal": True} if owner_node else {
                "id": "transaction", "kind": "review-worker", "unit": "editorial/review", "dispatch_depth": 2}
        route_file = tmp / "rt-gate.json"
        route_file.write_text(json.dumps({
            "route_id": "rt-gate-prompt", "artifact_root": str(tmp / "artifact_root"),
            "nodes": [{"id": "review", "dispatch_depth": 2, "unit": "editorial/review",
                       "continuation": {"kind": "human-gate", "gate": "preview-disposition"}}, node],
            "human_gate_bindings": ([{"gate": "preview-disposition", "node": "transaction", "position": "entry"}]
                                    if bound else []),
        }), encoding="utf-8")
        return route_file

    def _owner(self, route_file, *, via_binding=False):
        binding = SimpleNamespace(route_file=str(route_file), route_id="rt-gate-prompt")
        return SimpleNamespace(worker_type="owner", route_file=None if via_binding else str(route_file),
                               route_node=None, owner_route_binding=binding if via_binding else None,
                               jobs="/tmp/jobs.log")

    def test_the_owner_is_told_to_raise_the_gate_before_applying(self):
        with tempfile.TemporaryDirectory() as tmp:
            route_file = self._route(Path(tmp))
            for via_binding in (False, True):
                with self.subTest(via_binding=via_binding):
                    prompt = W.assignment_prompt(self._owner(route_file, via_binding=via_binding), "Refine it", {})
                    self.assertIn("preview-disposition", prompt)
                    self.assertIn("transaction", prompt)
                    self.assertIn("workflow-supervisor.py gate --route", prompt)
                    self.assertIn("--block", prompt)
                    self.assertIn(str(route_file), prompt)
                    self.assertIn("do not apply", prompt)
                    self.assertIn("BLOCKED", prompt)

    def test_a_route_without_the_binding_or_for_a_child_node_adds_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            plain = W.assignment_prompt(self._owner(self._route(Path(tmp), bound=False)), "Refine it", {})
            self.assertNotIn("preview-disposition", plain)
            self.assertNotIn("--block", plain)
            child_node = W.assignment_prompt(self._owner(self._route(Path(tmp), owner_node=False)), "Refine it", {})
            self.assertNotIn("--block", child_node)
            stage = SimpleNamespace(worker_type="stage", route_file=str(self._route(Path(tmp))), route_node="review")
            self.assertNotIn("--block", W.assignment_prompt(stage, "Review it", {}))

    def test_all_three_adapters_render_the_assignment_through_the_shared_function(self):
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                source = (ROOT / "adapters" / harness / "bin" / "dispatch-headless.py").read_text(encoding="utf-8")
                self.assertIn("DISPATCH_MAIN.assignment_prompt_tail(_ADAPTER, args, task,", source)
        # The wrappers render the assignment through the prompt tail they share.
        shared = (ROOT / "utilities" / "dispatch_headless_main.py").read_text(encoding="utf-8")
        self.assertIn("h.assignment_prompt(args, task, os.environ)", shared)


class WorkerEndingPromptTest(unittest.TestCase):
    TERMINAL = (
        "For the terminal final response, end with the kernel's exact three-line "
        "handoff as the entire message — no summary sentence before it, nothing after it.\n"
    )
    WAIT = (
        "End an intermediate child-registration or resource-wait turn only with the "
        "standalone line `runtime_wait: registered-children`, without a three-line handoff. "
        "That line must be your entire message — no receipt, summary, or other text before "
        "or after it. Never write a completion receipt; the runtime supplies it. "
    )

    @classmethod
    def setUpClass(cls):
        cls.adapters = {}
        for harness in ("claude", "codex", "opencode"):
            path = ROOT / "adapters" / harness / "bin" / "dispatch-headless.py"
            spec = importlib.util.spec_from_file_location(f"ending_{harness}_dispatch", path)
            module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
            cls.adapters[harness] = module

    def render(self, harness, *, intensity="standard", worker_type="owner", supervised=True):
        module = self.adapters[harness]
        args = module.parser().parse_args([
            "--worktree", str(ROOT), "--slug", "ending-fixture",
            "--capability", "autopilot-lab", "--capability-mode", "eval",
            "--qa", "standard", "--intensity", intensity,
            "--worker-type", worker_type,
            "--dispatch-depth", "1" if worker_type == "owner" else "2",
            "--prompt-text", "Run the assigned evaluation.",
        ])
        args.attempt_id = "att-ending-fixture"
        args.artifact_root = "/fixture/.agent_reports"
        args.resolved_completion_delivery = (
            "app-server-supervised" if harness == "codex" else "session-resume-supervised"
        ) if supervised else "poll-fallback"
        args.owner_route_binding = (
            SimpleNamespace(route_file=None)
            if supervised and worker_type == "owner" and intensity != "quick" else None
        )
        with mock.patch.dict(os.environ, {"AGENT_HOME": str(ROOT)}, clear=True):
            renderer = module.prompt if harness == "opencode" else module.dispatch_prompt
            return renderer(args)[0]

    def test_all_supervised_owners_receive_the_same_wait_and_terminal_rules(self):
        for intensity in ("quick", "standard", "strong", "thorough", "adversarial"):
            for harness in self.adapters:
                with self.subTest(harness=harness, intensity=intensity):
                    prompt = self.render(harness, intensity=intensity)
                    self.assertTrue(prompt.endswith(self.WAIT + self.TERMINAL))
                    self.assertEqual(prompt.count(self.WAIT), 1)
                    self.assertIn("The three-line handoff applies only to the terminal final response", prompt)

    def test_polling_owners_keep_the_terminal_ending(self):
        for harness in self.adapters:
            with self.subTest(harness=harness):
                prompt = self.render(harness, supervised=False)
                self.assertTrue(prompt.endswith(self.TERMINAL))
                self.assertNotIn(self.WAIT, prompt)
                # The full bootstrap must keep the wait directive conditional,
                # even when the adapter's trailing ending is correctly gated.
                # The kernel's terminal contract carries it once for every owner.
                compact = " ".join(prompt.split())
                self.assertIn(
                    "A supervised owner's intermediate child-registration, resource-wait, or "
                    "parent-deploy-request turn instead ends with the standalone line",
                    compact,
                )
                self.assertIn("polling fallback waits synchronously in the current turn.", compact)
                if harness == "claude":
                    self.assertIn("poll synchronously with utilities/dispatch-wait.sh in the current turn", compact)
                elif harness == "codex":
                    self.assertIn("after a child is registered, run only utilities/dispatch-wait.sh", compact)

    def test_stage_and_review_workers_keep_the_terminal_ending(self):
        for worker_type in ("stage", "review"):
            for harness in self.adapters:
                with self.subTest(harness=harness, worker_type=worker_type):
                    prompt = self.render(harness, worker_type=worker_type)
                    self.assertTrue(prompt.endswith(self.TERMINAL))
                    self.assertNotIn(self.WAIT, prompt)

    def test_supervised_owner_prompt_pins_sentinel_as_entire_message(self):
        # A supervised owner once appended a forged receipt after the sentinel and
        # read it back next turn; both shared clauses must forbid any text around it.
        clause = W.supervised_owner_prompt()
        self.assertIn(
            "Yield exactly `runtime_wait: registered-children` as your entire message "
            "— no receipt, summary, or other text before or after it.", clause)
        self.assertIn("Never write a completion receipt; the runtime supplies it.", clause)
        ending = W.worker_ending_prompt(supervised_owner=True)
        self.assertIn("That line must be your entire message", ending)
        self.assertIn("Never write a completion receipt; the runtime supplies it.", ending)
        self.assertNotIn("Never write a completion receipt", W.worker_ending_prompt())
        contract = " ".join(W.worker_terminal_contract(ROOT).split())
        self.assertIn("as its entire message", contract)
        self.assertIn("Never write a completion receipt; the runtime supplies it.", contract)


class OwnerInlineMarkerPromptTest(OPA.OwnerRefineBase):
    """The owner is told to finish its stage first and how to publish a stage it ran itself (D2, round 1).

    The OpenCode r3 owner ran `review` inline because nothing told it that the inline run still
    publishes a marker, and then could not settle. Text only: settlement still refuses an unmarked stage.
    """

    def prompt(self, **kw):
        args = SimpleNamespace(worker_type="owner", route_file=str(self.path), jobs=str(self.jobs),
                               attempt_id=self.owner, **kw)
        return W.assignment_prompt(args, "Refine the README", {})

    def test_the_refine_owner_is_told_review_first_and_the_named_command_publishes_the_marker(self):
        self.build("opencode", review=False, close=False, parent="poll-fallback")
        text = self.prompt()
        self.assertIn("first finish stage review", text)
        self.assertLess(text.index("first finish stage review"), text.index("--gate preview-disposition --block"))
        command = re.search(r"`([^`]*capability-route\.py complete[^`]*)`", text).group(1)
        for token in ("--inline", "--node", "--reason"):
            self.assertIn(token, command)
        self.assertNotIn("--jobs", command)
        # the rendered command, run as written, publishes the marker settlement asks for
        argv = [a.replace("<node>", "review").replace("<one line>", "review done") for a in shlex.split(command)]
        self.assertIn("--node review", command)
        if "--evidence" in argv:      # the block names the file the stage writes; write it, then publish
            evidence = Path(argv[argv.index("--evidence") + 1])
            evidence.parent.mkdir(parents=True, exist_ok=True)
            evidence.write_text("review done\n", encoding="utf-8")
        env = {**os.environ, "AGENT_ARTIFACT_ROOT": str(self.root), "AGENT_DISPATCH_JOBS": str(self.jobs),
               "AGENT_DISPATCH_REGISTERED_WORKER": "1", "AGENT_DISPATCH_ATTEMPT_ID": self.owner}
        done = subprocess.run([sys.executable, *argv[1:]], text=True, capture_output=True, env=env, cwd=str(OPA.R.ROOT))
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        node = next(n for n in self.route["nodes"] if n["id"] == "transaction")
        with self.env():
            self.assertEqual(OPA.R.owner_terminal_prerequisites(self.route, node, self.jobs), {})

    def test_the_text_is_one_rendering_for_every_harness(self):
        self.build("claude", review=False, close=False)
        texts = [self.prompt(adapter=harness) for harness in ("claude", "codex", "opencode")]
        self.assertEqual(texts[0], texts[1])
        self.assertEqual(texts[1], texts[2])
        self.assertIn("first finish stage review", texts[0])

    def test_no_text_without_a_route_or_for_a_stage_worker(self):
        prompt = W.assignment_prompt(SimpleNamespace(worker_type="owner"), "T", {})
        self.assertIn("Assignment:\nT\n\nCompletion precedence:", prompt)
        self.assertEqual(W.owner_inline_marker_prompt(SimpleNamespace(worker_type="stage", route_file="x")), "")

    def test_a_code_owner_gets_the_marker_line_and_no_gate_line(self):
        os.environ["AGENT_HOME"] = str(OPA.R.ROOT)
        self.activate()
        route = OPA.R.compose_route(
            capability="autopilot-code", capability_mode="dev", shape="staged", graph="plan,execute,test",
            slug="code-owner", cwd=OPA.R.ROOT, artifact_root=self.root, intensity="standard",
            dispatch_evidence={"tuples": [OPA.nested("claude", "codex")]}, unassigned=True,
            work_request={"text": "Fix it", "owner_harness": "claude"})
        path = Path(OPA.L.admit_runtime_route(self.root, route).route_file)
        text = W.assignment_prompt(
            SimpleNamespace(worker_type="owner", route_file=str(path), jobs=str(self.jobs), attempt_id="att-code"),
            "Fix it", {})
        self.assertIn("Route steps (sealed route", text)
        self.assertIn("Start now: `", text)
        self.assertRegex(text, r"`[^`]*capability-route\.py complete --inline --node plan [^`]*`")
        self.assertNotIn("A declared stage (", text)
        self.assertNotIn("Human gate", text)


def steps_route(**extra) -> dict:
    """A small sealed-shaped route: plan -> plan-check -> execute -> (owner-run) report."""
    nodes = [
        {"id": "plan", "kind": "pipeline-stage", "depends_on": [], "inputs": ["task"],
         "outputs": ["plan.md", "checklist.md"], "dispatch_depth": 2},
        {"id": "plan-check", "kind": "review-worker", "depends_on": ["plan"], "inputs": ["plan.md", "checklist.md"],
         "outputs": ["_internal/plan_reviews/round_1.md"], "dispatch_depth": 2},
        {"id": "execute", "kind": "pipeline-stage", "depends_on": ["plan-check"],
         "inputs": ["plan.md", "checklist.md", "source-diff", "dev_logs/**"],
         "outputs": ["source-diff", "dev_logs/**"], "dispatch_depth": 2},
        {"id": "report", "kind": "capability-owner", "unit": "_kernel/owner", "terminal": True,
         "depends_on": ["execute"], "outputs": ["final_report.md"], "dispatch_depth": 1},
    ]
    return {"route_id": "rt-steps", "route_hash": "sha256:" + "a" * 64, "artifact_root": "/unused",
            "human_gates": [], "human_gate_bindings": [], "nodes": nodes, **extra}


class OwnerRouteStepsPromptTest(unittest.TestCase):
    """The owner is handed the exact first command, output locations and entry-gate state (no contract digging)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.output_dir = str(self.root / "artifacts")

    def write(self, route) -> Path:
        path = self.root / "route with space.json"
        path.write_text(json.dumps(route), encoding="utf-8")
        return path

    def owner(self, path, **kw):
        return SimpleNamespace(worker_type=kw.pop("worker_type", "owner"), route_file=None, route_node=None,
                               owner_route_binding=SimpleNamespace(route_file=str(path)), **kw)

    def steps(self, route=None, environ=None, **kw) -> str:
        path = self.write(route or steps_route())
        return W.owner_route_steps_prompt(self.owner(path, **kw),
                                          {"AGENT_ARTIFACT_OUTPUT_DIR": self.output_dir} if environ is None else environ)

    def test_start_now_is_the_exact_first_command_and_its_flags_exist(self):
        text = self.steps()
        command = re.search(r"Start now: `([^`]+)`", text).group(1)
        argv = shlex.split(command)
        self.assertEqual(argv[0], "python3")
        self.assertEqual(Path(argv[1]).name, "stage-dispatch-fallback.py")
        self.assertTrue(Path(argv[1]).is_file())
        self.assertEqual(argv[2:], ["--route", str(self.root / "route with space.json"), "--node", "plan", "--start"])
        self.assertEqual(command, W.route_start_command(self.root / "route with space.json", "plan"))
        self.assertNotIn("--jobs", command)
        self.assertNotIn("--prompt-file", command)
        self.assertIn("Use each node's printed start command", text)
        help_text = subprocess.run([sys.executable, argv[1], "--help"], text=True, capture_output=True).stdout
        for flag in ("--route", "--node", "--start"):
            self.assertIn(flag, help_text)

    def test_outputs_share_one_absolute_prefix_and_owner_nodes_have_no_command(self):
        text = self.steps()
        self.assertIn(f"--evidence {self.output_dir}/plan.md", text)
        self.assertIn(f"--evidence {self.output_dir}/_internal/plan_reviews/round_1.md", text)
        self.assertIn(f"Outputs under {self.output_dir}/:\n1. plan → plan.md, checklist.md\n", text)
        self.assertIn("2. plan-check after plan → _internal/plan_reviews/round_1.md\n", text)
        self.assertIn("3. execute after plan-check → source-diff, dev_logs/**\n", text)
        self.assertIn("4. report after execute [you run it yourself] → final_report.md\n", text)
        self.assertEqual(text.count("--node plan-check"), 2)
        self.assertEqual(text.count("--start`"), 3)
        self.assertNotIn("--node report", text)
        for node in ("plan", "plan-check", "execute"):
            self.assertIn(W.route_start_command(self.root / "route with space.json", node), text)

    def test_inline_completion_command_is_concrete_with_the_first_evidence_file(self):
        text = self.steps()
        inline = re.search(r"`([^`]*capability-route\.py complete[^`]*)`", text).group(1)
        self.assertEqual(shlex.split(inline)[3:9], ["--inline", "--node", "plan", "--evidence", f"{self.output_dir}/plan.md", "--reason"])
        self.assertNotIn("<node>", text)
        self.assertIn("do not export them or add them to the printed commands", text)

    def test_unbound_cycle_states_it_and_never_guesses_a_path(self):
        text = self.steps(environ={})
        self.assertIn("Outputs (cycle unbound; names are relative to the cycle output directory the runtime binds):", text)
        self.assertNotIn("Outputs under", text)
        inline = re.search(r"`([^`]*capability-route\.py complete[^`]*)`", text).group(1)
        self.assertNotIn("--evidence", inline)
        self.assertNotIn(self.output_dir, text)

    def test_entry_gate_line_states_the_sealed_fact(self):
        self.assertIn("Entry gate: none sealed on this route (no frame-review); no intent.md is expected", self.steps())
        bound = steps_route(human_gate_bindings=[{"gate": "preview-disposition", "node": "report", "position": "entry"}])
        self.assertIn("Entry gates sealed: preview-disposition@report(entry)", self.steps(bound))
        self.assertNotIn("Entry gate: none", self.steps(bound))

    def test_several_ready_nodes_are_listed_without_a_single_command(self):
        route = steps_route()
        route["nodes"][1]["depends_on"] = []
        route["nodes"][2]["depends_on"] = ["plan", "plan-check"]
        text = self.steps(route)
        self.assertIn("Ready now: plan, plan-check\n", text)
        self.assertNotIn("Start now:", text)

    def test_parallel_group_members_are_marked(self):
        route = steps_route()
        route["nodes"][0]["parallel_group"] = "g1"
        self.assertIn("1. plan (parallel group g1) → plan.md", self.steps(route))

    def test_subdivision_gets_an_exact_slices_command_without_owner_flag_assembly(self):
        route = steps_route()
        route["nodes"][2]["subdivision"] = {"max_slices": 4}
        text = self.steps(route)
        command = re.search(r"If the plan declares slices, use: `([^`]+)`", text).group(1)
        self.assertEqual(shlex.split(command)[2:],
            ["--parallel-group", "execute", "--slices", f"{self.output_dir}/plan.md", "--start"])
        self.assertIn("single-session-required returns to this node's ordinary start command", text)

    def test_owner_arbitration_prints_bound_command_and_realized_leg_count(self):
        route = steps_route()
        anchor = route["nodes"][1]
        anchor.update(kind="review-worker", parallel_group="plan-check", parallel_leg_index=0)
        route["nodes"].insert(2, {**anchor, "id": "plan-check-aux", "parallel_leg_index": 1,
                                 "leg_class": "auxiliary"})
        text = self.steps(route)
        command = re.search(r"then run: `([^`]+)`", text).group(1)
        self.assertEqual(shlex.split(command)[2:], ["arbitrate", "--route",
            str(self.root / "route with space.json"), "--group", "plan-check", "--evidence",
            f"{self.output_dir}/_internal/plan-check-owner-merge.md"])
        self.assertIn("after every leg completes", text)
        self.assertIn("auxiliary_findings_considered with exactly 1 dispositions", text)
        self.assertNotIn("then run:", self.steps())
        self.assertNotIn("then run:", self.steps(route, environ={}))

    def test_node_arbitration_keeps_completion_evidence_with_the_declared_arbiter(self):
        route = steps_route()
        anchor = route["nodes"][0]
        anchor.update(kind="pipeline-stage", parallel_group="plan", parallel_leg_index=0)
        route["nodes"].insert(1, {**anchor, "id": "plan-aux", "parallel_leg_index": 1,
                                 "leg_class": "auxiliary"})
        route["nodes"][2].update(kind="review-worker", depends_on=["plan", "plan-aux"])
        text = self.steps(route)
        self.assertIn("in arbiter node plan-check's own completion evidence", text)
        self.assertIn("the owner does not run arbitrate for this group", text)
        self.assertNotIn("then run:", text)

    def test_nothing_without_a_dispatchable_stage_a_route_or_an_owner(self):
        self.assertEqual(self.steps(steps_route(nodes=[])), "")
        owner_only = steps_route()
        owner_only["nodes"] = owner_only["nodes"][-1:]
        owner_only["nodes"][0]["depends_on"] = []
        self.assertEqual(self.steps(owner_only), "")
        self.assertEqual(self.steps(worker_type="stage"), "")
        self.assertEqual(W.owner_route_steps_prompt(SimpleNamespace(worker_type="owner", route_file=None), {}), "")
        missing = SimpleNamespace(worker_type="owner", route_file=str(self.root / "missing.json"))
        self.assertEqual(W.owner_route_steps_prompt(missing, {}), "")

    def spec_route(self, *, staged):
        """An autopilot-spec update route shape: the owner-run PRD transaction, alone or after two stages."""
        transaction = {"id": "prd-transaction", "kind": "capability-owner", "unit": "_kernel/owner",
                       "terminal": True, "dispatch_depth": 1, "completion_gate": "spec-atomic-transaction",
                       "depends_on": ["review"] if staged else [],
                       "outputs": ["spec/prd.md", "spec/pipeline_state.yaml", "version-snapshot"],
                       "write_scope": ["spec/prd.md", "spec/pipeline_state.yaml", "spec/pipeline_summary.md",
                                       "spec/_internal/versions/**"]}
        stages = [{"id": "research", "kind": "pipeline-stage", "depends_on": [], "inputs": ["task"],
                   "outputs": ["research.md"], "dispatch_depth": 2},
                  {"id": "review", "kind": "review-worker", "depends_on": ["research"], "inputs": ["research.md"],
                   "outputs": ["review.md"], "dispatch_depth": 2}] if staged else []
        return {"route_id": "rt-spec", "route_hash": "sha256:" + "b" * 64,
                "artifact_root": str(self.root / "reports dir"), "cwd": str(self.root / "repo"),
                "human_gates": [], "human_gate_bindings": [], "nodes": [*stages, transaction]}

    def test_an_owner_run_prd_transaction_gets_its_exact_spec_transaction_command(self):
        route_path = self.root / "route with space.json"
        for staged in (False, True):
            with self.subTest(staged=staged):
                text = self.steps(self.spec_route(staged=staged))
                self.assertEqual(text.count("Route steps (sealed route rt-spec"), 1)
                commands = re.findall(r"`([^`]*spec-transaction\.py run[^`]*)`", text)
                self.assertEqual(len(commands), 1, text)
                argv = shlex.split(commands[0])
                self.assertEqual(argv[0], "python3")
                self.assertTrue(Path(argv[1]).is_file())
                self.assertEqual(argv[2:], ["run", "--artifact-root", str(self.root / "reports dir"),
                                            "--worktree", str(self.root / "repo"), "--route", str(route_path),
                                            "--node", "prd-transaction", "--", "<apply", "command>"])
                self.assertIn("Replace only `<apply command>`", text)
                # 12-30: without it the command takes the whole index, and a worker that did as told stopped there.
                self.assertIn("for a component's PRD, add `--spec-root <component folder>` before the `--`", text)
                self.assertIn("prd-transaction" + (" after review" if staged else "") + " [you run it yourself]", text)
                help_text = subprocess.run([sys.executable, argv[1], "run", "--help"], text=True,
                                           capture_output=True).stdout
                for flag in ("--artifact-root", "--worktree", "--route", "--node"):
                    self.assertIn(flag, help_text)
                if staged:
                    self.assertIn("once every node it runs after is finished", text)
                    self.assertIn("Start now: `" + W.route_start_command(route_path, "research") + "`", text)
                else:
                    self.assertNotIn("Start now", text)
                    self.assertNotIn("--start", text)
                    self.assertNotIn("complete --inline", text)
                    self.assertNotIn("Use each node's printed start command", text)
        assigned = self.steps(self.spec_route(staged=False), worktree=str(self.root / "owner worktree"))
        self.assertIn(shlex.join(["--worktree", str(self.root / "owner worktree")]), assigned)
        code_route = self.steps()
        self.assertNotIn("spec-transaction", code_route)

    def test_the_assignment_carries_the_block_once_and_drops_the_template_marker(self):
        path = self.write(steps_route())
        args = self.owner(path)
        text = W.assignment_prompt(args, "Fix it", {"AGENT_ARTIFACT_OUTPUT_DIR": self.output_dir})
        self.assertEqual(text.count("Route steps (sealed route rt-steps"), 1)
        self.assertEqual(text.count("complete --inline"), 3)
        self.assertNotIn("A declared stage (", text)
        self.assertIn("Assignment:\nFix it\n\n", text)

    def test_contract_read_line_points_an_owner_at_the_block(self):
        owners = []
        for harness in ("claude", "codex", "opencode"):
            owner = W.contract_read_prompt(SimpleNamespace(worker_type="owner", assigned_contract="autopilot-code"), harness)
            owners.append(owner)
            self.assertIn("capabilities/autopilot-code/references/owner-execution.md", owner)
            # An owner in another project must not miss its contract on a relative path.
            path = Path(owner.split("`")[1])
            self.assertTrue(path.is_absolute() and path.is_file(), owner)
            self.assertIn("Run only the runtime commands your Route steps and the latest receipt print", owner)
            self.assertIn("never assemble a runtime command yourself", owner)
            self.assertNotIn("SKILL.md", owner)
            self.assertNotIn("OPERATIONS.md", owner)
            self.assertNotIn("dev-pipeline.md", owner)
            stage = W.contract_read_prompt(SimpleNamespace(worker_type="stage", assigned_contract="autopilot-code",
                                                           completion_gate=None), harness)
            self.assertNotIn("Route steps", stage)
        self.assertEqual(len(set(owners)), 1)

    def test_an_opencode_stage_reads_its_skill_as_a_file_the_skill_list_withholds(self):
        gates = json.loads((ROOT / "capabilities/topologies.json").read_text())["completion_gate_contracts"].values()
        contracts = {Path(row["contract"]).stem for row in gates
                     if isinstance(row, dict) and row.get("kind") == "capability-doc" and row.get("contract")}
        contracts |= {"code-plan", "code-execute", "code-test", "code-report", "autopilot-spec", "autopilot-lab"}
        for contract in sorted(contracts):
            args = SimpleNamespace(worker_type="stage", assigned_contract=contract, completion_gate=None)
            line = W.contract_read_prompt(args, "opencode")
            path = Path(line.split("`")[1])
            self.assertTrue(path.is_absolute() and path.is_file(), line)
            self.assertEqual(path, ROOT / "adapters/opencode/skills" / contract / "SKILL.md")
            self.assertIn("named artifact inputs", line)
        # A contract with no Skill file keeps the general wording instead of naming a file that is not there.
        args = SimpleNamespace(worker_type="stage", assigned_contract="no-such-contract", completion_gate=None)
        self.assertIn("Read only the assigned no-such-contract Skill/mode", W.contract_read_prompt(args, "opencode"))

    def test_a_unit_without_a_skill_is_told_its_instructions_are_complete(self):
        unit = "ops/session-tidy-memory"
        self.assertIn(f"# Unit: {unit}", W.render_worker_bootstrap(ROOT, "support", unit=unit))
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                line = W.contract_read_prompt(SimpleNamespace(
                    worker_type="support", assigned_contract="session-tidy-memory", unit=unit,
                    completion_gate=None), harness)
                self.assertIn("Your unit instructions above are your whole contract", line)
                self.assertNotIn("SKILL.md", line)
                self.assertNotIn("Read only the exposed", line)
                # A contract that has a Skill still names it, with or without a unit.
                stage = W.contract_read_prompt(SimpleNamespace(
                    worker_type="stage", assigned_contract="code-test", unit="qa/test",
                    completion_gate=None), harness)
                self.assertIn("code-test", stage)
                self.assertNotIn("whole contract", stage)

    def test_a_space_in_the_route_path_is_quoted(self):
        command = W.route_start_command("/a b/route.json", "plan")
        self.assertIn("'/a b/route.json'", command)
        self.assertEqual(shlex.split(command)[3], "/a b/route.json")


class NodeInputsPromptTest(unittest.TestCase):
    def test_earlier_cycle_files_become_absolute_paths_and_semantic_inputs_are_skipped(self):
        route = steps_route()
        self.assertEqual(W.node_inputs_prompt(route, "plan-check", "/od"),
                         "Inputs from this cycle: plan.md=/od/plan.md, checklist.md=/od/checklist.md\n")
        self.assertEqual(W.node_inputs_prompt(route, "execute", "/od"),
                         "Inputs from this cycle: plan.md=/od/plan.md, checklist.md=/od/checklist.md\n")
        self.assertEqual(W.node_inputs_prompt(route, "plan", "/od"), "")

    def test_no_output_dir_or_unknown_node_yields_nothing(self):
        route = steps_route()
        self.assertEqual(W.node_inputs_prompt(route, "plan-check", None), "")
        self.assertEqual(W.node_inputs_prompt(route, "nope", "/od"), "")
        self.assertEqual(W.node_inputs_prompt(route, None, "/od"), "")


def code_leg_route(*, with_test=True, **extra) -> dict:
    """The standard+ code graph: plan -> plan-check -> execute -> impl-review -> test -> report."""
    nodes = [
        {"id": "plan", "kind": "pipeline-stage", "unit": "plan/plan-author", "depends_on": [],
         "outputs": ["plan.md", "checklist.md"], "write_scope": ["plan.md", "checklist.md"]},
        {"id": "plan-check", "kind": "review-worker", "unit": "qa/plan-review", "depends_on": ["plan"],
         "outputs": ["_internal/plan_reviews/round_1.md"], "write_scope": ["_internal/plan_reviews/**"]},
        {"id": "execute", "kind": "pipeline-stage", "unit": "dev/backend", "depends_on": ["plan-check"],
         "outputs": ["source-diff", "dev_logs/**"], "write_scope": ["source/**", "dev_logs/**", "evidence/**"]},
        {"id": "impl-review", "kind": "review-worker", "unit": "qa/code-review", "depends_on": ["execute"],
         "outputs": ["_internal/dev_reviews/phase_review.md"], "write_scope": ["_internal/dev_reviews/**"]},
        {"id": "test", "kind": "pipeline-stage", "unit": "qa/test", "depends_on": ["impl-review"],
         "outputs": ["test_logs/**"], "write_scope": ["test_logs/**"]},
        {"id": "report", "kind": "pipeline-stage", "unit": "editorial/report",
         "depends_on": ["test" if with_test else "impl-review"],
         "outputs": ["final_report.md"], "write_scope": ["final_report.md"]},
    ]
    if not with_test:
        nodes = [node for node in nodes if node["id"] != "test"]
    return {"route_id": "rt-code-leg", "nodes": nodes, **extra}


LEG = {"leg": {"done_when": [{"id": "d1", "text": "the socket tests pass", "check": "pytest -k socket"}],
               "verify": "run the whole suite"}}
VERDICT_HEADER = "Plan for this leg (approved in the frame interview; base the verdict on it):"
CONTEXT_HEADER = "Plan for this leg, as context (approved in the frame interview)."


class LegPlanRoleTest(unittest.TestCase):
    """A producing stage reads the leg's completion as context; the stages that judge it and the owner
    base their verdict on it (D1 seam 1)."""

    def render(self, route, node_id, primary=None):
        import route_plan as RP
        with mock.patch.object(RP, "leg_plan", return_value=LEG):
            return W.plan_leg_prompt(route, node_id, primary)

    def test_a_producing_stage_reads_the_leg_as_context_and_judges_keep_the_verdict(self):
        route = code_leg_route()
        execute = self.render(route, "execute")
        self.assertTrue(execute.startswith(CONTEXT_HEADER), execute)
        self.assertNotIn("base the verdict on it", execute)
        self.assertIn("The leg's verdict belongs to impl-review, test and the owner", execute)
        self.assertIn("base your verdict on your assignment and the checks your environment can run", execute)
        self.assertIn("handed over to test, not left unfinished", execute)
        self.assertIn("- d1: the socket tests pass (check: `pytest -k socket`)", execute)
        self.assertIn("Verify: run the whole suite", execute)
        self.assertIn("belongs to plan-check, impl-review, test and the owner", self.render(route, "plan"))
        for judge in ("plan-check", "impl-review", "test", None, "no-such-node"):
            with self.subTest(judge=judge):
                rendered = self.render(route, judge)
                self.assertTrue(rendered.startswith(VERDICT_HEADER), rendered)
                self.assertIn("- d1: the socket tests pass", rendered)

    def test_without_a_later_verification_stage_the_owner_judges_and_runs_the_handed_over_checks(self):
        report = self.render(code_leg_route(), "report")
        self.assertTrue(report.startswith(CONTEXT_HEADER), report)
        self.assertIn("The leg's verdict belongs to the owner;", report)
        self.assertIn("handed over to the owner", report)
        no_test = self.render(code_leg_route(with_test=False), "execute")
        self.assertIn("belongs to impl-review and the owner", no_test)
        self.assertIn("handed over to the owner", no_test)

    def test_results_the_plan_leaves_for_later_are_told_to_every_stage_and_never_started(self):
        import route_plan as RP
        later = {"leg": {}, "later": ["the provenance tally", "cleanup"]}
        for node in ("execute", "test", None):
            with self.subTest(node=node), mock.patch.object(RP, "leg_plan", return_value=later):
                text = W.plan_leg_prompt(code_leg_route(), node)
                self.assertIn("Outside this plan (left for later in the approved plan; no leg starts them; "
                              "report each as remaining, not done): the provenance tally; cleanup", text)
        with mock.patch.object(RP, "leg_plan", return_value={"leg": {}, "later": []}):
            self.assertEqual(W.plan_leg_prompt(code_leg_route(), "execute"), "")           # no plan text, as before

    def test_only_a_qa_verification_stage_gets_the_items_sidecar(self):
        with tempfile.TemporaryDirectory() as tmp:
            primary = str(Path(tmp) / "report.md")
            self.assertIn(primary + ".items.json", self.render(code_leg_route(), "test", primary))
            self.assertNotIn("items.json", self.render(code_leg_route(), "execute", primary))

    def test_completion_precedence_hands_an_unrunnable_check_over_instead_of_blocking(self):
        text = W.completion_scope_prompt()
        self.assertIn("runs the checks its environment can run, and one that ran and failed is a FAIL, "
                      "not a handed-over check", text)
        self.assertIn("handed-over: `<exact command>` (reason: <why it cannot run here>)", text)
        self.assertIn("it is not an unfinished duty of a stage that produces the work", text)
        self.assertIn("the verification stage or owner runs it", text)
        self.assertIn("do not replace requested investigation, deliverables, or verification", text)

    def test_the_worker_contracts_define_blocked_the_same_way(self):
        stage = W.render_worker_bootstrap(ROOT, "stage")
        contract = " ".join(W.worker_terminal_contract(ROOT).split())
        self.assertIn("A producing stage's handed-over check is not one of its unfinished items. A check whose input "
                      "no one has supplied yet is not handed over, and made-up input does not pass it: that is "
                      "`BLOCKED`.", contract)
        self.assertIn("the leg's wider\nverification belong to the later verification stage or the owner", stage)
        self.assertIn("a check that ran and failed is a `FAIL`, not a handed-over check", stage)
        self.assertIn("A verification\nstage runs the checks handed over to it", stage)
        self.assertIn("one your environment cannot run is handed over the same way, not left unfinished", stage)
        owner = W.render_worker_bootstrap(ROOT, "owner")
        self.assertIn("One your own environment cannot run either stays\nunverified", owner)
        self.assertIn("do not report it as PASS", owner)


class PriorRoundContextTest(unittest.TestCase):
    """A producing stage's next round reads the findings that judged it and what its last attempt
    did, from records the runtime already keeps (D1 seam 2)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.repo = self.root / "repo"
        self.repo.mkdir()
        git = lambda *args: subprocess.run(["git", "-C", str(self.repo), *args], check=True,
                                           capture_output=True, text=True).stdout.strip()
        self.git = git
        git("init", "-q")
        git("config", "user.email", "fixture@example.invalid")
        git("config", "user.name", "fixture")
        (self.repo / "engine.py").write_text("value = 1\n", encoding="utf-8")
        git("add", "engine.py")
        git("commit", "-q", "-m", "base")
        self.launch_head = git("rev-parse", "HEAD")
        (self.repo / "engine.py").write_text("value = 2\n", encoding="utf-8")
        git("commit", "-q", "-am", "execute round one")
        (self.repo / "notes.py").write_text("pending = True\n", encoding="utf-8")
        self.jobs = self.root / "jobs.log"
        self.jobs.write_text("", encoding="utf-8")
        self.route = code_leg_route(cwd=str(self.repo), artifact_root=str(self.root))
        self.review = self.root / "round_1.md"
        self.review.write_text("🔴 engine value is wrong\n", encoding="utf-8")

    def row(self, node, attempt, note, failure_class, **extra):
        meta = {"attempt_id": attempt, "route_id": "rt-code-leg", "route_node": node,
                "worker_type": "review" if node == "impl-review" else "stage",
                "note": note, "failure_class": failure_class, **extra}
        with self.jobs.open("a", encoding="utf-8") as stream:
            stream.write("\t".join(("2026-11-02T00:00:00Z", "done", str(self.repo), str(self.repo), attempt,
                                    ",".join(f"{k}={v}" for k, v in meta.items()))) + "\n")

    def encoded(self, path):
        import base64
        return base64.urlsafe_b64encode(str(path).encode("utf-8")).decode("ascii").rstrip("=")

    def test_blocking_review_names_findings_previous_attempt_and_changes(self):
        self.row("execute", "att-execute-1", "completed-marker", "pass", launch_head=self.launch_head)
        self.row("impl-review", "att-review-1", "completed-review-blocking", "fail",
                 review_artifact_b64=self.encoded(self.review))
        context = W.prior_round_context(self.route, "execute", self.jobs)
        self.assertIn("## Previous round (runtime record)", context)
        self.assertIn(f"Findings to close: impl-review att-review-1 (completed-review-blocking): `{self.review}`",
                      context)
        self.assertIn("Your previous attempt att-execute-1 ended completed-marker", context)
        self.assertRegex(context, rf"commits since `{self.launch_head[:12]}`: [0-9a-f]+ execute round one")
        self.assertIn(f"paths changed since `{self.launch_head[:12]}`: `engine.py`", context)
        # The judge's own round block, not this one, carries a review's context.
        self.assertEqual(W.prior_round_context(self.route, "impl-review", self.jobs), "")

    def test_passing_history_carries_nothing_and_own_blocked_round_carries_its_blocker(self):
        self.row("execute", "att-execute-1", "completed-marker", "pass", launch_head=self.launch_head)
        self.row("impl-review", "att-review-1", "completed-marker", "pass")
        self.assertEqual(W.prior_round_context(self.route, "execute", self.jobs), "")
        self.assertEqual(W.prior_round_context(self.route, "plan", self.jobs), "")
        log = self.root / "execute-2.log"
        with mock.patch("codex_dispatch_terminal.inspect_terminal_log",
                        return_value={"verdict": "BLOCKED", "blocker": "loopback bind EPERM in sandbox"}):
            self.row("execute", "att-execute-2", "dead-worker-blocked", "blocked",
                     launch_head=self.launch_head, log_file=str(log))
            context = W.prior_round_context(self.route, "execute", self.jobs)
        self.assertIn("Your previous attempt att-execute-2 ended dead-worker-blocked — blocker: "
                      "loopback bind EPERM in sandbox", context)
        self.assertNotIn("Findings to close", context)

    def test_a_test_after_the_review_is_followed_and_a_disposed_review_is_not_reopened(self):
        self.row("execute", "att-execute-1", "completed-marker", "pass", launch_head=self.launch_head)
        self.row("impl-review", "att-review-1", "completed-marker", "pass")
        self.row("test", "att-test-1", "dead-worker-fail", "fail")
        self.assertEqual([n["id"] for n in W.judging_stages(self.route, "execute")], ["impl-review", "test"])
        self.assertEqual([n["id"] for n in W.judging_stages(self.route, "plan")], ["plan-check"])
        context = W.prior_round_context(self.route, "execute", self.jobs)
        self.assertIn("Findings to close: test att-test-1 (dead-worker-fail)", context)
        # The owner closed a review in place: its findings were ruled on, not reopened.
        self.row("impl-review", "att-review-2", "completed-marker", "fail",
                 review_gate_closure="owner-closure", review_independence="owner-overridden")
        self.assertNotIn("impl-review", " ".join(W.judge_findings(self.route, "execute", jobs=self.jobs)))

    def test_unreadable_records_render_only_what_is_known(self):
        self.row("execute", "att-execute-1", "dead-worker-fail", "fail", launch_head="not-a-commit")
        context = W.prior_round_context(self.route, "execute", self.jobs)
        self.assertIn("Your previous attempt att-execute-1 ended dead-worker-fail", context)
        self.assertNotIn("commits since", context)
        self.assertEqual(W.prior_round_context(self.route, "execute", self.root / "absent.log"), "")
        self.assertEqual(W.prior_round_context(self.route, "missing-node", self.jobs), "")


class RepeatFailureTest(unittest.TestCase):
    """The same failure settling twice on a producing stage is one shared, registry-derived fact
    (D1 seam 3); judging stages are signed by their own blocking verdicts."""

    setUp = PriorRoundContextTest.setUp
    row = PriorRoundContextTest.row

    def blocked(self, attempt, blocker, unmet=None, **extra):
        log = self.root / f"{attempt}.log"
        self.blockers[str(log)] = {"verdict": "BLOCKED", "blocker": blocker}
        if unmet is not None:
            self.unmet[attempt] = frozenset(unmet)
        self.row("execute", attempt, "dead-worker-blocked", "blocked", log_file=str(log), **extra)

    def census(self):
        self.blockers = getattr(self, "blockers", {})
        self.unmet = getattr(self, "unmet", {})
        with mock.patch("codex_dispatch_terminal.inspect_terminal_log",
                        side_effect=lambda path: self.blockers.get(str(path))), \
                mock.patch("route_authority._blocked_round_items",
                           side_effect=lambda route, meta: self.unmet.get(meta.get("attempt_id"))):
            return W.repeat_failure(self.route, "execute", self.jobs)

    def test_blocker_lines_fall_into_the_fixed_classes(self):
        cases = {
            "connect: socket EPERM inside the sandbox": "environment",
            "Chromium is not installed here": "environment",
            "nodejs not found on PATH": "environment",
            "CUDA out of memory on the shared GPU": "host-resource",
            "the fix needs a file outside the write scope": "scope",
            "Owner must update the out-of-scope tests/test_x.py fixture": "scope",
            "prerequisites are outside the fixed-file scope": "scope",
            "Required incoming chain handoff was missing": "input",
            "check needs Node, absent from the runner's fixed PATH": "environment",
            "tsx 시험 5개는 소켓 경로가 너무 길어(EINVAL) 종료": "environment",
            "4 GiB/no-swap cgroup proof is unavailable": "host-resource",
            "3 tests failed in test_engine.py": "test-failure",
            "the plan contradicts itself": "other",
            "": "other",
        }
        for text, expected in cases.items():
            with self.subTest(text=text):
                self.assertEqual(W.blocker_class(text), expected)

    def test_the_same_signature_counts_and_another_one_starts_over(self):
        self.blockers = {}
        self.assertIsNone(self.census())
        self.blocked("att-execute-1", "loopback bind EPERM")
        self.assertEqual(self.census()["streak"], 1)
        self.blocked("att-execute-2", "socket: operation not permitted")
        repeat = self.census()
        self.assertEqual((repeat["streak"], repeat["class"], repeat["attempts"]),
                         (2, "environment", ["att-execute-1", "att-execute-2"]))
        self.blocked("att-execute-3", "the plan contradicts itself")
        self.assertEqual((self.census()["streak"], self.census()["class"]), (1, "other"))
        # A transport death is not a round; a pass of the stage itself ends its own run.
        self.row("execute", "att-execute-4", "dead-timeout", "runtime")
        self.blocked("att-execute-5", "the plan still contradicts itself")
        self.assertEqual(self.census()["streak"], 2)
        self.row("execute", "att-execute-6", "completed-marker", "pass")
        self.assertIsNone(self.census())
        self.blocked("att-execute-7", "the plan contradicts itself again")
        self.assertEqual(self.census()["streak"], 1)

    def test_unmet_items_follow_the_blocked_progress_rule(self):
        self.blockers, self.unmet = {}, {}
        self.blocked("att-execute-1", "remains unfinished", unmet={"d1"})
        self.blocked("att-execute-2", "remains unfinished", unmet={"d1", "d2"})
        self.assertEqual(self.census()["streak"], 2)        # worse is the same failure
        self.blocked("att-execute-3", "remains unfinished", unmet={"d1"})
        self.assertEqual(self.census()["streak"], 1)        # a strict subset is progress
        self.blocked("att-execute-4", "remains unfinished", unmet={"d1"})
        self.assertEqual(self.census()["streak"], 2)

    def test_one_sub_session_chain_is_one_round(self):
        self.blockers = {}
        for attempt in ("att-slice-a", "att-slice-b"):
            self.blocked(attempt, "needs a file outside its fixed_files", session_chain_id="chain-1",
                         subsession_id=attempt, subsession_mode="parallel")
        repeat = self.census()
        self.assertEqual((repeat["streak"], repeat["class"], repeat["attempts"]), (1, "scope", ["att-slice-b"]))
        self.blocked("att-gap", "needs a file outside its fixed_files", session_chain_id="chain-2",
                     subsession_id="att-gap", subsession_mode="serial")
        self.assertEqual(self.census()["streak"], 2)

    def test_blocking_verdicts_of_a_judging_stage_repeat_and_its_pass_ends_the_run(self):
        self.blockers = {}
        self.row("execute", "att-execute-1", "completed-marker", "pass")
        self.row("impl-review", "att-review-1", "completed-review-blocking", "fail")
        self.row("execute", "att-execute-2", "completed-marker", "pass")
        self.row("impl-review", "att-review-2", "completed-review-blocking", "fail")
        repeat = self.census()
        self.assertEqual((repeat["streak"], repeat["class"], repeat["signature"]),
                         (2, "judge", ("judge", "impl-review")))
        self.row("impl-review", "att-review-3", "completed-marker", "pass")
        self.assertIsNone(self.census())

    def test_a_test_after_the_review_repeats_and_a_disposed_review_ends_the_run(self):
        self.blockers = {}
        self.row("impl-review", "att-review-1", "completed-marker", "pass")
        self.row("test", "att-test-1", "dead-worker-fail", "fail")
        self.row("execute", "att-execute-1", "completed-marker", "pass")
        self.row("test", "att-test-2", "dead-worker-fail", "fail")
        repeat = self.census()
        self.assertEqual((repeat["streak"], repeat["signature"]), (2, ("judge", "test")))
        self.row("impl-review", "att-review-2", "completed-review-blocking", "fail")
        self.row("impl-review", "att-review-3", "completed-marker", "fail",
                 review_gate_closure="owner-closure", review_independence="owner-overridden")
        self.assertIsNone(self.census())


class HandedOverChecksTest(unittest.TestCase):
    """Checks unavailable upstream remain visible to the later verification stage."""

    def test_accepted_unavailable_check_is_not_an_unconditional_blocked_retry(self):
        self.write("dev_logs/step_01.md", "handed-over: `make legacy-fixture` (reason: release unavailable)\n")
        prompt = W.handed_over_prompt(code_leg_route(), "test", str(self.output))
        self.assertIn("unverified (reason), never PASS", prompt)
        self.assertIn("user already accepted that limit", prompt)
        self.assertIn("without repeating the unavailable check", prompt)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.cycle = self.root / "artifact_root" / "campaigns" / "camp1" / "cyc1"
        self.output = self.cycle / "artifacts"
        (self.output / "dev_logs").mkdir(parents=True)

    def write(self, relative, text):
        path = self.output / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        return path

    def test_only_earlier_declared_text_outputs_are_read(self):
        route = code_leg_route()
        self.write("dev_logs/step_01.md",
                   "Ran the unit tests.\n"
                   "- handed-over: `pytest -k socket` (reason: loopback bind EPERM in the sandbox)\n"
                   "Handed over by leg 0: not a stage line\n"
                   "  * Handed-Over: `node scripts/e2e.js` (reason: no Node in this environment)\n")
        self.write("dev_logs/nested/step_02.md", "handed-over: `nvidia-smi` (reason: no GPU)\n")
        self.write("evidence/slice-a/report.md", "handed-over: `make e2e` (reason: no browser)\n")
        self.write("source/handed.md", "handed-over: `a source scope is not an artifact`\n")
        self.write("dev_logs/raw.png", "handed-over: `binary is skipped`\n")
        self.write("notes/undeclared.md", "handed-over: `undeclared output is skipped`\n")
        self.write("test_logs/own.md", "handed-over: `the stage's own output is skipped`\n")
        outside = self.root / "outside.md"
        outside.write_text("handed-over: `outside the cycle is skipped`\n", encoding="utf-8")
        (self.output / "dev_logs" / "link.md").symlink_to(outside)
        rows = W.handed_over_checks(route, "test", str(self.output))
        self.assertEqual(rows, [
            ("`pytest -k socket` (reason: loopback bind EPERM in the sandbox)", "dev_logs/step_01.md"),
            ("`node scripts/e2e.js` (reason: no Node in this environment)", "dev_logs/step_01.md"),
            ("`nvidia-smi` (reason: no GPU)", "dev_logs/nested/step_02.md"),
            ("`make e2e` (reason: no browser)", "evidence/slice-a/report.md"),
        ])
        for node_id in ("execute", "impl-review", "report", None, "missing"):
            with self.subTest(node=node_id):
                self.assertEqual(W.handed_over_checks(route, node_id, str(self.output)), [])
        self.assertEqual(W.handed_over_checks(route, "test", None), [])
        self.assertEqual(W.handed_over_checks(route, "test", str(self.root / "absent")), [])

    def test_reading_is_bounded_and_deduplicated(self):
        lines = "".join(f"handed-over: `check {index}` (reason: sandbox)\n" for index in range(30))
        self.write("dev_logs/step_00.md", "handed-over: `" + "x" * 400 + "`\n")
        # the same command with another reason (a later correction round) is one check
        self.write("dev_logs/step_01.md", "handed-over: `check 0` (reason: sandbox)\n" + lines
                   + "handed-over: `check 0` (reason: still no loopback)\n")
        found = W.handed_over_scan(code_leg_route(), "test", str(self.output))
        rows = found.rows
        self.assertEqual(len(rows), 20)
        self.assertEqual(len({text for text, _ in rows}), 20)
        self.assertEqual(len(rows[0][0]), 300)
        self.assertEqual([text for text, _ in rows[1:3]],
                         ["`check 0` (reason: sandbox)", "`check 1` (reason: sandbox)"])
        self.assertEqual((found.omitted, found.files), (11, ["dev_logs/step_00.md", "dev_logs/step_01.md"]))
        prompt = W.handed_over_prompt(code_leg_route(), "test", str(self.output))
        self.assertIn("- +11 more not listed; see dev_logs/step_00.md, dev_logs/step_01.md\n", prompt)

    def test_common_markdown_forms_count_and_a_copied_template_does_not(self):
        self.write("dev_logs/step_01.md", "\n".join([
            "1. handed-over: `make one` (reason: a)",
            "2) handed-over: `make two` (reason: b)",
            "**handed-over:** `make three` (reason: c)",
            "- **handed-over**: `make four` (reason: d)",
            "- [ ] handed-over: `make five` (reason: e)",
            "> handed-over: `make six` (reason: f)",
            "| handed-over: `make seven` (reason: g) |",
            "handed-over: `<exact command>` (reason: <why it cannot run here>)",
            "- handed-over: <command> (reason: ...)",
            "This step handed-over nothing: not at the start of a line.",
        ]) + "\n")
        texts = [text for text, _ in W.handed_over_checks(code_leg_route(), "test", str(self.output))]
        self.assertEqual(texts, [f"`make {word}` (reason: {letter})" for word, letter in
                                 zip(("one", "two", "three", "four", "five", "six", "seven"), "abcdefg")])

    def test_the_owner_receives_what_no_later_verification_stage_takes(self):
        self.write("dev_logs/step_01.md", "handed-over: `pytest -k socket` (reason: loopback bind EPERM)\n")
        with_test, without_test = code_leg_route(), code_leg_route(with_test=False)
        self.assertEqual(W.owner_handed_over(with_test, "execute", str(self.output)).rows, [])
        self.assertEqual(W.owner_handed_over(without_test, "execute", str(self.output)).rows,
                         [("`pytest -k socket` (reason: loopback bind EPERM)", "dev_logs/step_01.md")])
        # a verification stage the owner now runs itself hands it everything it received
        self.assertEqual(W.owner_handed_over(with_test, "test", str(self.output)).rows,
                         W.handed_over_checks(with_test, "test", str(self.output)))
        for node_id in ("impl-review", "report", "missing"):
            with self.subTest(node=node_id):
                self.assertEqual(W.owner_handed_over(without_test, node_id, str(self.output)).rows, [])

    def test_the_verification_stage_assignment_carries_what_execute_handed_over(self):
        route = code_leg_route(artifact_root=str(self.root / "artifact_root"))
        route_file = self.root / "route.json"
        route_file.write_text(json.dumps(route), encoding="utf-8")
        env = {"AGENT_ARTIFACT_CYCLE_ID": "cyc1", "AGENT_ARTIFACT_CYCLE_DIR": str(self.cycle)}
        assign = lambda node: W.assignment_prompt(
            SimpleNamespace(worker_type="stage", route_file=str(route_file), route_node=node), "do it", env)
        self.assertNotIn("handed over (their environment", assign("test"))
        # execute finishes its own steps and records the check its sandbox refused
        self.write("dev_logs/step_01.md", "handed-over: `pytest -k socket` (reason: loopback bind EPERM)\n")
        test = assign("test")
        self.assertIn("Checks earlier stages handed over (their environment could not run them); "
                      "assess their available evidence and run checks whose result can still change the decision.", test)
        self.assertIn("- `pytest -k socket` (reason: loopback bind EPERM) [dev_logs/step_01.md]", test)
        self.assertIn("A required unknown leaves the verdict BLOCKED.", test)
        self.assertLess(test.index("Completion precedence:"), test.index("Checks earlier stages handed over"))
        for other in ("execute", "impl-review", "report"):
            with self.subTest(node=other):
                self.assertNotIn("Checks earlier stages handed over", assign(other))


class ReportContractTest(unittest.TestCase):
    def _contract(self, capability, gate, node, root=ROOT):
        return W.assigned_contract(capability=capability, worker_type="stage", route_node=node,
                                   completion_gate=gate, root=root)

    def test_report_gates_resolve_to_their_own_contract(self):
        self.assertEqual(self._contract("autopilot-lab", "lab-report", "report"), "autopilot-lab")
        self.assertEqual(self._contract("autopilot-research", "research-report", "report"), "autopilot-research")
        self.assertEqual(self._contract("audit", "audit-report", "report"), "audit")
        self.assertEqual(self._contract("autopilot-code", "code-report", "report"), "code-report")
        self.assertEqual(self._contract("autopilot-design", "design-handoff", "handoff"), "design-handoff")
        self.assertEqual(self._contract("autopilot-draft", "draft-finalize", "finalize"), "autopilot-draft")

    def test_every_recipe_node_matches_gate_contract_table(self):
        data = json.loads((ROOT / "capabilities" / "topologies.json").read_text(encoding="utf-8"))
        table = data["completion_gate_contracts"]
        worker_types = {"pipeline-stage": "stage", "review-worker": "review", "map-worker": "support"}
        checked = 0
        for recipe in data["recipes"]:
            for node in recipe["standard_plus"]["nodes"]:
                gate = node.get("completion_gate")
                if node.get("kind") not in worker_types or gate not in table:
                    continue
                entry = table[gate]
                expected = Path(entry["contract"]).stem if entry["kind"] == "capability-doc" else recipe["capability"]
                got = W.assigned_contract(capability=recipe["capability"], worker_type=worker_types[node["kind"]],
                                          route_node=node["id"], completion_gate=gate, root=ROOT)
                self.assertEqual(got, expected, f"{recipe['capability']}/{node['id']}/{gate}")
                checked += 1
        self.assertGreater(checked, 30)

    def test_node_id_fallback_is_autopilot_code_only(self):
        for node in ("report", "plan", "execute", "test"):
            self.assertEqual(W.assigned_contract(capability="autopilot-lab", worker_type="stage",
                                                 route_node=node, root=ROOT), "autopilot-lab")
        self.assertEqual(W.assigned_contract(capability="autopilot-code", worker_type="stage",
                                             route_node="report", root=ROOT), "code-report")

    def test_unreadable_gate_table_falls_back_quietly(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(self._contract("autopilot-lab", "lab-report", "report", root=Path(tmp)), "autopilot-lab")

    def test_report_reference_line_names_existing_lab_docs(self):
        lab = SimpleNamespace(worker_type="stage", completion_gate="lab-report", assigned_contract="autopilot-lab")
        for harness in ("claude", "codex", "opencode"):
            prompt = W.contract_read_prompt(lab, harness)
            self.assertIn(str(ROOT / "capabilities/autopilot-lab/references/eval-procedure.md"), prompt)
            self.assertIn(str(ROOT / "capabilities/autopilot-lab/references/data-contract.md"), prompt)
        code = SimpleNamespace(worker_type="stage", completion_gate="code-report", assigned_contract="code-report")
        self.assertNotIn("report format is specified in", W.contract_read_prompt(code, "claude"))
        review = SimpleNamespace(worker_type="review", completion_gate="lab-report", assigned_contract="autopilot-lab")
        self.assertNotIn("report format is specified in", W.contract_read_prompt(review, "claude"))


def _write(path: Path, size: int = 2048, text: str = "x") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text((text * size)[:size], encoding="utf-8")
    return path


def _cycle(root: Path, campaign: str, cycle: str, *, sealed: bool = True, files=()) -> Path:
    cycle_dir = root / "campaigns" / campaign / cycle
    (cycle_dir / "artifacts").mkdir(parents=True, exist_ok=True)
    if sealed:
        (cycle_dir / "manifest.json").write_text("{}", encoding="utf-8")
    for rel, size in files:
        _write(cycle_dir / "artifacts" / rel, size)
    return cycle_dir


class DeliverableExemplarTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name).resolve()
        self.root = self.tmp / ".agent_reports"
        self.root.mkdir()

    def _env(self, cycle: Path) -> dict:
        return {"AGENT_ARTIFACT_CYCLE_DIR": str(cycle)}

    def _current(self, campaign="camp-now", cycle="2026-09-30_now"):
        return _cycle(self.root, campaign, cycle, sealed=False, files=[("report/REPORT.md", 4096)])

    def test_same_campaign_sealed_report_is_preferred(self):
        current = self._current()
        same = _cycle(self.root, "camp-now", "2026-01-01_old", files=[("report/REPORT.md", 2048)])
        _cycle(self.root, "camp-other", "2026-09-01_newer", files=[("report/REPORT.md", 2048)])
        found = W._deliverable_exemplars("lab-report", self.root, self._env(current))
        self.assertEqual(found, [same / "artifacts/report/REPORT.md"])

    def test_design_handoff_prefers_flat_path_and_keeps_literal_legacy_path(self):
        current = self._current()
        previous = _cycle(self.root, "camp-now", "2026-01-01_design", files=[
            ("designs/05_handoff/handoff.md", 2048),
            ("designs/05_handoff/preview.html", 2048),
            ("designs/<cycle>/05_handoff/old.md", 2048),
            ("designs/<cycle>/05_handoff/old.html", 2048),
        ])
        found = W._deliverable_exemplars("design-handoff", self.root, self._env(current))
        self.assertEqual(found, [previous / "artifacts/designs/05_handoff/handoff.md",
                                 previous / "artifacts/designs/05_handoff/preview.html"])
        (previous / "artifacts/designs/05_handoff/handoff.md").unlink()
        (previous / "artifacts/designs/05_handoff/preview.html").unlink()
        found = W._deliverable_exemplars("design-handoff", self.root, self._env(current))
        self.assertEqual(found, [previous / "artifacts/designs/<cycle>/05_handoff/old.md",
                                 previous / "artifacts/designs/<cycle>/05_handoff/old.html"])

    def test_falls_back_to_project_when_campaign_has_none(self):
        current = self._current()
        _cycle(self.root, "camp-a", "2026-01-01_a", files=[("report/REPORT.md", 2048)])
        newer = _cycle(self.root, "camp-b", "2026-05-01_b", files=[("report/REPORT.md", 2048),
                                                                    ("report/index.html", 3000)])
        found = W._deliverable_exemplars("lab-report", self.root, self._env(current))
        self.assertEqual(found, [newer / "artifacts/report/REPORT.md", newer / "artifacts/report/index.html"])

    def test_current_and_unsealed_cycles_are_excluded(self):
        current = self._current()
        _cycle(self.root, "camp-now", "2026-09-29_open", sealed=False, files=[("report/REPORT.md", 2048)])
        self.assertEqual(W._deliverable_exemplars("lab-report", self.root, self._env(current)), [])
        (current / "manifest.json").write_text("{}", encoding="utf-8")
        self.assertEqual(W._deliverable_exemplars("lab-report", self.root, self._env(current)), [])

    def test_legacy_claude_reports_sibling_is_scanned(self):
        current = self._current()
        legacy = self.tmp / ".claude_reports"
        old = _cycle(legacy, "camp-old", "2025-01-01_old", files=[("experiments/e1/REPORT.md", 2048)])
        found = W._deliverable_exemplars("lab-report", self.root, self._env(current))
        self.assertEqual(found, [old / "artifacts/experiments/e1/REPORT.md"])

    def test_stub_and_internal_files_are_ignored(self):
        current = self._current()
        _cycle(self.root, "camp-a", "2026-02-01_stub", files=[("report/REPORT.md", 499)])
        _cycle(self.root, "camp-a", "2026-01-01_int", files=[("experiments/_internal/REPORT.md", 4096),
                                                             ("experiments/e1/REPORT.md", 5000)])
        found = W._deliverable_exemplars("lab-report", self.root, self._env(current))
        self.assertEqual([p.name for p in found], ["REPORT.md"])
        self.assertNotIn("_internal", str(found[0]))
        self.assertIn("2026-01-01_int", str(found[0]))

    def test_unknown_gate_has_no_exemplar(self):
        current = self._current()
        _cycle(self.root, "camp-a", "2026-01-01_a", files=[("report/REPORT.md", 2048)])
        self.assertEqual(W._deliverable_exemplars("no-such-gate", self.root, self._env(current)), [])
        self.assertEqual(W._deliverable_exemplars("lab-report", None, {}), [])

    def test_scan_respects_deadline(self):
        current = self._current()
        _cycle(self.root, "camp-a", "2026-01-01_a", files=[("report/REPORT.md", 2048)])
        self.assertEqual(W._deliverable_exemplars("lab-report", self.root, self._env(current), deadline_s=0), [])

    def test_scan_stops_after_max_cycles(self):
        current = self._current()
        for n in range(5):
            _cycle(self.root, "camp-a", f"2026-02-0{n}_x", sealed=False)
        _cycle(self.root, "camp-a", "2026-01-01_hit", files=[("report/REPORT.md", 2048)])
        self.assertEqual(W._deliverable_exemplars("lab-report", self.root, self._env(current), max_cycles=3), [])
        self.assertEqual(len(W._deliverable_exemplars("lab-report", self.root, self._env(current))), 1)


def _fake_unit_root(tmp: Path, frontmatter_extra: str, unit: str = "editorial/report") -> Path:
    path = tmp / "roles" / "units" / f"{unit}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"---\nunit: {unit}\nrole: deep editor\naliases: {{}}\n{frontmatter_extra}---\n\n# Unit: {unit}\n",
                    encoding="utf-8")
    return tmp


def _fake_mem(tmp: Path, body: str) -> None:
    path = tmp / "tools" / "memory" / "mem.py"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


class UnitBootstrapDeclarationTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_declaration_is_parsed_from_frontmatter(self):
        want = {"memory": ("report-format",), "exemplar": "deliverable", "gates": ("x-report",)}
        for block in (
            "bootstrap:\n  memory: [report-format]\n  exemplar: deliverable\n  gates: [x-report]\n",
            "bootstrap:   # note\n  memory:   [ report-format ]  # topics\n\texemplar:\tdeliverable\n  gates: [x-report]\n",
        ):
            root = _fake_unit_root(self.tmp / "a", block)
            self.assertEqual(W.unit_bootstrap_declaration(root, "editorial/report"), want)

    def test_undeclared_reserved_missing_and_broken_are_empty(self):
        root = _fake_unit_root(self.tmp, "")
        self.assertEqual(W.unit_bootstrap_declaration(root, "editorial/report"), {})
        self.assertEqual(W.unit_bootstrap_declaration(root, "_kernel/owner"), {})
        self.assertEqual(W.unit_bootstrap_declaration(root, None), {})
        self.assertEqual(W.unit_bootstrap_declaration(root, "qa/none"), {})
        self.assertEqual(W.unit_bootstrap_declaration(root, "../bad"), {})
        broken = _fake_unit_root(self.tmp / "b", "bootstrap:\n  memory: [\n  ???\n")
        self.assertIsInstance(W.unit_bootstrap_declaration(broken, "editorial/report"), dict)

    def _args(self, **kw):
        base = dict(worker_type="stage", unit="editorial/report", completion_gate="lab-report",
                    artifact_root=None, worktree=str(self.tmp))
        base.update(kw)
        return SimpleNamespace(**base)

    def _route(self, **kw):
        route = {"field": "code", "nodes": [{"id": "n", "dispatch_depth": 2}]}
        route.update(kw)
        path = self.tmp / f"route-{len(list(self.tmp.glob('route-*.json')))}.json"
        path.write_text(json.dumps(route), encoding="utf-8")
        return str(path)

    def _cmds(self, args, stdout="", root=None):
        """The ``mem`` commands one prompt assembly runs, and its section."""
        root = root or _fake_unit_root(self.tmp, "")
        seen = []

        def fake_run(cmd, **kw):
            seen.append(cmd)
            return SimpleNamespace(returncode=0, stdout=stdout)

        with mock.patch("subprocess.run", side_effect=fake_run):
            section = W.unit_bootstrap_prompt(args, "t", {}, root=root)
        return seen, section

    @staticmethod
    def _labels(cmd):
        return [cmd[i + 1] for i, v in enumerate(cmd) if v == "--topic"]

    def test_unit_without_a_record_gets_nothing(self):
        for args in (self._args(), self._args(route_file=self._route())):
            cmds, section = self._cmds(args)
            self.assertEqual(len(cmds), 1)
            self.assertEqual(section, "")
        with mock.patch("subprocess.run") as run:
            root = _fake_unit_root(self.tmp, "")
            for args in (self._args(worker_type=None), self._args(worktree=None),
                         self._args(unit="ops/session-tidy-memory", worker_type="support")):
                self.assertEqual(W.unit_bootstrap_prompt(args, "t", {}, root=root), "")
        run.assert_not_called()

    def test_a_worker_without_any_label_still_asks_for_the_shared_rules(self):
        body = "# The user's latest shared rules, title and ID only (x)\n- [durable/preference] i t · matched: latest\n"
        for args in (self._args(unit=None), self._args(unit="_kernel/owner", worker_type="owner"),
                     self._args(unit=None, worker_type="stage")):
            cmds, section = self._cmds(args, body)
            self.assertEqual((len(cmds), self._labels(cmds[0])), (1, []))
            self.assertNotIn("--query", cmds[0])
            self.assertIn("latest shared rules", section)

    def test_workers_of_one_route_ask_with_the_same_turn(self):
        def turn(**kw):
            cmds, _ = self._cmds(self._args(**kw))
            return [part for part in cmds[0] if part.startswith("--turn=")]
        route = self._route()
        stem = "--turn=" + Path(route).stem
        self.assertEqual(turn(route_file=route), [stem])
        self.assertEqual(turn(route_file=route, unit="qa/code-review", worker_type="review", attempt_id="att-2"), [stem])
        bound = SimpleNamespace(route_file=route)
        self.assertEqual(turn(owner_route_binding=bound, worker_type="owner", unit=None), [stem])
        self.assertEqual(turn(attempt_id="att-3"), ["--turn=att-3"])
        self.assertEqual(turn(), [])

    def test_every_unit_asks_for_its_unit_and_field_labels(self):
        body = "## [durable/preference] id1 (global)\nshort review comments\n"
        for worker_type, unit in (("stage", "editorial/report"), ("review", "qa/code-review"),
                                  ("support", "general/explore"), ("frame", None)):
            args = self._args(unit=unit, worker_type=worker_type, route_file=self._route())
            cmds, section = self._cmds(args, body)
            want = ["unit:" + (unit or "plan/frame"), "field:code"]
            self.assertEqual(self._labels(cmds[0]), want)
            self.assertNotIn("--query", cmds[0])
            self.assertIn("short review comments", section)
            self.assertIn("Your user's saved rules and working style, from memory (after this turn's instruction and the "
                          "project's conventions, before the unit's defaults; reference only; apply only what fits "
                          "your assignment; do not write, curate, or sync memory):\n", section)
            self.assertEqual(section.count("working style"), 1)
            self.assertNotIn("come first", section)
            self.assertNotIn("format follows", section)

    def test_labels_without_a_route_field_are_the_unit_only(self):
        for route in (self._route(field=None), self._route(field="Bad Value"), None):
            cmds, _ = self._cmds(self._args(route_file=route))
            self.assertEqual(self._labels(cmds[0]), ["unit:editorial/report"])

    def test_an_unreadable_route_costs_only_its_field_label(self):
        broken = self.tmp / "route-broken.json"
        broken.write_text("{not json", encoding="utf-8")
        listlike = self.tmp / "route-list.json"
        listlike.write_text("[1, 2]", encoding="utf-8")
        for route in (str(broken), str(listlike), str(self.tmp / "no-such-route.json")):
            cmds, _ = self._cmds(self._args(route_file=route))
            self.assertEqual(self._labels(cmds[0]), ["unit:editorial/report"], route)
        cmds, _ = self._cmds(self._args(unit=None, worker_type="owner", route_file=str(broken)))
        self.assertEqual(self._labels(cmds[0]), [])

    def test_a_declared_unit_root_still_gives_frame_and_one_shot_owner_no_query_group(self):
        root = _fake_unit_root(self.tmp, "bootstrap:\n  memory: [report-format]\n")
        one_shot = self._route(nodes=[{"id": "one-shot", "dispatch_depth": 1, "unit": "_kernel/owner"}])
        body = "## [durable/preference] i (global)\nb\n"
        scenes = (
            (self._args(worker_type="frame", route_file=self._route()), ["unit:editorial/report", "field:code"]),
            (self._args(worker_type="owner", route_file=one_shot), ["field:code"]),
        )
        for args, want in scenes:
            cmds, section = self._cmds(args, body, root=root)
            self.assertEqual(len(cmds), 1)
            self.assertEqual(self._labels(cmds[0]), want)
            self.assertNotIn("--query", cmds[0])
            self.assertNotIn("format follows", section)
            self.assertNotIn("come first", section)

    def test_one_shot_owner_asks_with_the_field_label_and_a_conductor_with_none(self):
        one_shot = self._route(nodes=[{"id": "one-shot", "dispatch_depth": 1, "unit": "_kernel/owner"}])
        args = self._args(unit="_kernel/owner", worker_type="owner", route_file=one_shot)
        cmds, section = self._cmds(args, "## [durable/preference] i (global)\nb\n")
        self.assertEqual(self._labels(cmds[0]), ["field:code"])
        self.assertIn("Unit bootstrap material", section)
        for route_file in (self._route(), None):
            cmds, section = self._cmds(self._args(unit=None, worker_type="owner", route_file=route_file))
            self.assertEqual((len(cmds), self._labels(cmds[0]), section), (1, [], ""))

    def _reads(self, args, task, *, ahead=False):
        """``(command, standard input)`` of each memory read one prompt assembly runs."""
        root = _fake_unit_root(self.tmp, "bootstrap:\n  memory: [report-format]\n")
        seen = []

        def fake_run(cmd, **kw):
            seen.append((cmd, kw["input"]))
            return SimpleNamespace(returncode=0, stdout="")

        with mock.patch.object(sys, "path", [str(ROOT / "tools" / "memory"), *sys.path]):
            import reach  # noqa: F401 -- from this tree, before the runtime root below becomes the fake one
        with mock.patch("subprocess.run", side_effect=fake_run), \
                mock.patch.object(W, "_REPO_ROOT", root), mock.patch.dict(W._MEMORY_AHEAD, clear=True):
            if ahead:       # the launch's early read resolves the same text, so its answer is the one used
                args.prompt_file, args.prompt_text = None, task
                W.read_memory_ahead(args, {})
            W.unit_bootstrap_prompt(args, task, {}, root=root)
        return seen

    def _expected(self, route_file, task, labels):
        mem = self.tmp / "tools" / "memory" / "mem.py"
        cmd = [sys.executable, str(mem), "bootstrap-context", "--cwd", str(self.tmp)]
        for label in labels:
            cmd += ["--topic", label]
        if route_file:
            cmd.append(f"--turn={Path(route_file).stem}")
        cmd += ["--query", W.BOOTSTRAP_MEMORY_TOPICS["report-format"], "--query", W._query_tokens(task, str(self.tmp))]
        return cmd + ["--max-bytes", "6144", "--examples-stdin"]

    def test_a_stage_task_without_purpose_lines_is_chosen_by_those_of_its_works_request(self):
        request = "Intent-like prose\nAssignment: Intent: tidy the slides\nScope: plots\nWhy: too long\n"
        route = self._route(work_request={"text": request})
        task, labels = "Run the requested portable harness work.\n" + "x " * 700, ["unit:editorial/report", "field:code"]
        chosen = ("Assignment: Intent: tidy the slides\nWhy: too long\n" + task)[:1200]
        for ahead in (False, True):
            self.assertEqual(self._reads(self._args(route_file=route), task, ahead=ahead),
                             [(self._expected(route, task, labels), chosen)], ahead)

    def test_every_other_worker_sends_the_same_command_and_input_as_before(self):
        said = {"text": "Intent: tidy the slides\nWhy: too long"}
        full = self._route(work_request=said)
        task, labels = "do the work", ["unit:editorial/report", "field:code"]
        own = "Why: the task says so itself\ndo the work"
        broken = self.tmp / "route-broken.json"
        broken.write_text("{", encoding="utf-8")
        for name, route, given, want in (
                ("the task has such a line", full, own, labels),
                ("the request has none", self._route(work_request={"text": "Fix it"}), task, labels),
                ("no request", self._route(), task, labels),
                ("a request that is not a record", self._route(work_request="Intent: x"), task, labels),
                ("an unreadable record", str(broken), task, labels[:1])):
            self.assertEqual(self._reads(self._args(route_file=route), given),
                             [(self._expected(route, given, want), given)], name)
        one_shot = self._route(work_request=said, nodes=[{"id": "one-shot", "dispatch_depth": 1}])
        for args, want in ((self._args(worker_type="frame", route_file=full), labels),
                           (self._args(worker_type="owner", route_file=one_shot), labels[1:])):
            cmd, sent = self._reads(args, task)[0]
            self.assertEqual((self._labels(cmd), sent), (want, task), args.worker_type)

    def test_declared_and_labelled_records_share_one_call(self):
        root = _fake_unit_root(self.tmp, "bootstrap:\n  memory: [report-format]\n")
        cmds, section = self._cmds(self._args(route_file=self._route()), "## [durable/preference] i (global)\nb\n",
                                   root=root)
        self.assertEqual(len(cmds), 1)
        self.assertEqual(self._labels(cmds[0]), ["unit:editorial/report", "field:code"])
        self.assertEqual(cmds[0].count("--query"), 2)
        self.assertEqual(section.count("## [durable/preference] i"), 1)
        self.assertIn("format follows", section)
        self.assertIn("Your user's saved rules and working style, from memory (after this turn's instruction and the "
                      "project's conventions, before the unit's defaults; reference only; apply only what fits "
                      "your assignment; do not write, curate, or sync memory):\n", section)

    def test_failures_and_no_records_leave_the_prompt_unchanged(self):
        root = _fake_unit_root(self.tmp, "")
        args = self._args(route_file=self._route())
        for body in ("import sys; sys.exit(1)\n", "import time; time.sleep(10)\n", "print('')\n"):
            _fake_mem(root, body)
            started = time.monotonic()
            self.assertEqual(W.unit_bootstrap_prompt(args, "t", {}, root=root), "", body)
            self.assertLess(time.monotonic() - started, 5)
        self.assertEqual(W.unit_bootstrap_prompt(self._args(route_file="/nonexistent"), "t", {}, root=root), "")

    def test_gate_limited_unit_skips_other_gates(self):
        root = _fake_unit_root(self.tmp, "bootstrap:\n  memory: [report-format]\n  gates: [research-report]\n",
                               unit="research/research-survey")
        _fake_mem(root, "print('# Saved preferences\\n## [durable/feedback] id (global)\\nbody')\n")
        args = self._args(unit="research/research-survey", completion_gate="research-retrieval")
        cmds, section = self._cmds(args, root=root)
        self.assertEqual(section, "")
        self.assertNotIn("--query", cmds[0])
        args = self._args(unit="research/research-survey", completion_gate="research-report")
        section = W.unit_bootstrap_prompt(args, "t", {}, root=root)
        self.assertIn("Unit bootstrap material", section)
        self.assertIn("body", section)

    def test_exemplar_without_a_location_row_still_carries_memory(self):
        root = _fake_unit_root(self.tmp, "bootstrap:\n  memory: [report-format]\n  exemplar: deliverable\n")
        _fake_mem(root, "print('## [durable/feedback] id (global)\\nprefer html')\n")
        section = W.unit_bootstrap_prompt(self._args(completion_gate="brand-new-gate"), "t", {}, root=root)
        self.assertIn("prefer html", section)
        self.assertNotIn("Format exemplar", section)

    def test_exemplar_line_and_missing_artifact_root(self):
        root = _fake_unit_root(self.tmp, "bootstrap:\n  exemplar: deliverable\n")
        reports = self.tmp / ".agent_reports"
        cycle = _cycle(reports, "c", "2026-01-01_a", files=[("report/REPORT.md", 3000)])
        section = W.unit_bootstrap_prompt(self._args(artifact_root=str(reports)), "t", {}, root=root)
        self.assertIn(str(cycle / "artifacts/report/REPORT.md"), section)
        self.assertIn("(3 KB)", section)
        self.assertNotIn("Saved preferences", section)
        args = self._args()
        del args.artifact_root
        self.assertEqual(W.unit_bootstrap_prompt(args, "t", {}, root=root), "")

    def test_memory_block_is_capped(self):
        root = _fake_unit_root(self.tmp, "bootstrap:\n  memory: [report-format]\n")
        _fake_mem(root, "print('Q' * 20000)\n")
        section = W.unit_bootstrap_prompt(self._args(), "t", {}, root=root)
        self.assertLessEqual(len(section.encode()), 6144 + 700)
        self.assertLess(section.count("Q"), 6145)

    def test_memory_failures_are_silent(self):
        root = _fake_unit_root(self.tmp, "bootstrap:\n  memory: [report-format]\n")
        for body in (None, "import sys; sys.exit(1)\n", "import time; time.sleep(10)\n", "print('')\n"):
            if body is not None:
                _fake_mem(root, body)
            got = W._bootstrap_memory_block(("report-format",), "t", str(self.tmp), root=root, timeout_s=0.5)
            self.assertEqual(got, "", body)
            self.assertEqual(W.unit_bootstrap_prompt(self._args(), "t", {}, root=root), "")

    def test_unknown_topic_and_kind_are_ignored(self):
        root = _fake_unit_root(self.tmp, "bootstrap:\n  memory: [nope]\n  exemplar: nothing\n")
        cmds, section = self._cmds(self._args(), root=root)
        self.assertEqual(section, "")
        self.assertNotIn("--query", cmds[0])

    def test_memory_query_carries_topic_project_and_task_words(self):
        root = _fake_unit_root(self.tmp, "bootstrap:\n  memory: [report-format]\n")
        wt = self.tmp / "My_Project-x"
        wt.mkdir()
        captured = {}

        def fake_run(cmd, **kw):
            captured["cmd"] = cmd
            return SimpleNamespace(returncode=0, stdout="## m\nbody\n")

        with mock.patch("subprocess.run", side_effect=fake_run):
            W._bootstrap_memory_block(("report-format",), "speech /path/x a=b 42 evaluation", str(wt), root=root)
        cmd = captured["cmd"]
        queries = [cmd[i + 1] for i, v in enumerate(cmd) if v == "--query"]
        self.assertIn("report", queries[0])
        self.assertEqual(queries[1], "My Project speech evaluation")
        self.assertNotIn("--limit", cmd)                # mem.py alone holds how much is carried
        self.assertEqual(cmd[cmd.index("--max-bytes") + 1], "6144")


class BlockedHandoffFollowupTest(unittest.TestCase):
    """A BLOCKED execute handoff is never continued by its wording; the follow-up names the one next step."""

    def test_followup_is_the_same_start_with_the_owners_remaining_work_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            artifact = Path(tmp) / "handoff.md"
            artifact.write_text("partial\n", encoding="utf-8")
            meta = {"attempt_id": "att-1", "review_artifact_b64": __import__("base64").b64encode(str(artifact).encode()).decode()}
            fields = W.blocked_handoff_followup({"cwd": tmp}, {"id": "execute"}, meta, Path(tmp) / "jobs.log", Path(tmp) / "route.json")
            text = W.continuation_followup_text(fields)
        self.assertEqual(fields["kind"], "unfinished")
        self.assertIn("att-1", text)
        self.assertIn(str(artifact), text)
        self.assertIn("If it needs the person, raise it to your parent.", text)
        self.assertIn("write the remaining items, plus any choice you made within the approved scope, to a file", text)
        self.assertTrue(text.endswith("--node execute --start --jobs " + str(Path(tmp) / "jobs.log") + " --prompt-file <file>"), text)

    def test_the_wording_check_is_gone(self):
        self.assertFalse(hasattr(W, "blocker_awaits_person"))
        self.assertFalse(hasattr(W, "incomplete_continuation_eligible"))


if __name__ == "__main__":
    unittest.main()
