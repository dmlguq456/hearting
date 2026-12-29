"""Shared fixture of the ``inline_finish*.test.py`` suites: one direct route and its ``finish`` command."""
from __future__ import annotations

import fcntl
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "utilities"))
sys.path.insert(0, str(ROOT / "tools"))
import artifact_producer  # noqa: E402

CAP_SPEC = importlib.util.spec_from_file_location(
    "inline_finish_capability_route", ROOT / "utilities/capability-route.py")
CAP = importlib.util.module_from_spec(CAP_SPEC)
CAP_SPEC.loader.exec_module(CAP)


class InlineFinishFixture(unittest.TestCase):
    """A started direct route in a private root; the suites' subclasses add the tests."""

    CAPABILITY = "autopilot-code"
    CAPABILITY_MODE = "dev"
    CAMPAIGN_ARGUMENTS = ("--campaign-key", "inline-finish-test")
    non_git = False
    started = True
    ARTIFACT_ENV_KEYS = (
        "AGENT_ARTIFACT_ROOT", "AGENT_ARTIFACT_CAMPAIGN_ID", "AGENT_ARTIFACT_CYCLE_ID",
        "AGENT_ARTIFACT_PRODUCER_ID", "AGENT_ARTIFACT_CYCLE_DIR", "AGENT_ARTIFACT_OUTPUT_DIR",
        "AGENT_ARTIFACT_PARENT_OUTPUT_DIR", "AGENT_ARTIFACT_WORKFLOW_GROUP_ID")

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="inline-finish-test-")
        self.base = Path(self.temp.name)
        self.repo = self.base / "repo"
        self.repo.mkdir()
        self.root = self.base / "artifacts"
        self.root.mkdir()
        # The public compiler seals the harness source root as its runtime
        # identity. Keep that real source root while isolating mutable session
        # data with unique ids.
        self.home = ROOT
        self.jobs = self.base / "jobs.log"
        self.jobs.write_text("", encoding="utf-8")
        if not self.non_git:
            subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
            subprocess.run(["git", "-C", str(self.repo), "config", "user.email", "test@example.com"], check=True)
            subprocess.run(["git", "-C", str(self.repo), "config", "user.name", "Inline Finish Test"], check=True)
            # The sealed source has a parent, as a route started on a work branch does, so a
            # test can rebase it onto a moved base.
            for text in ("root\n", "base\n"):
                (self.repo / "README.md").write_text(text, encoding="utf-8")
                subprocess.run(["git", "-C", str(self.repo), "add", "README.md"], check=True)
                subprocess.run(["git", "-C", str(self.repo), "commit", "-qm", text.strip()], check=True)
        self.old_env = {key: os.environ.get(key) for key in (
            "AGENT_HOME", "AGENT_DISPATCH_JOBS", "AGENT_DISPATCH_DEPTH",
            "AGENT_DISPATCH_ATTEMPT_ID", "AGENT_ROUTE_FILE", "AGENT_ROUTE_ID",
            "AGENT_ROUTE_NODE", "CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID",
            "AGENT_DISPATCH_REGISTERED_WORKER",
            "OPENCODE_SESSION_ID", "AGENT_DISPATCH_CALLER_HARNESS", "XDG_STATE_HOME",
            "HEARTING_INLINE_FINISH_CRASH_AT", "AGENT_ARTIFACT_CHECKPOINT",
            "HEARTING_WORKFLOW_GROUP_REVIEW", "GIT_CEILING_DIRECTORIES", *self.ARTIFACT_ENV_KEYS)}
        os.environ.update({
            "AGENT_HOME": str(self.home), "AGENT_DISPATCH_JOBS": str(self.jobs),
            "GIT_CEILING_DIRECTORIES": str(self.base),
            "AGENT_DISPATCH_DEPTH": "0", "CODEX_THREAD_ID": "inline-finish-test-session",
            "XDG_STATE_HOME": str(self.base / "state"),
            # Isolate compose/start as well as finish: automatic detached
            # checkpoints must not outlive this fixture's temporary root.
            "AGENT_ARTIFACT_CHECKPOINT": "off",
            # Sealing also owns a separate detached group-review sweep. This
            # fixture tests finish/admission, not that background lifecycle.
            "HEARTING_WORKFLOW_GROUP_REVIEW": "off",
        })
        for key in ("AGENT_DISPATCH_ATTEMPT_ID", "AGENT_ROUTE_FILE", "AGENT_ROUTE_ID",
                    "AGENT_ROUTE_NODE", "CLAUDE_CODE_SESSION_ID", "OPENCODE_SESSION_ID",
                    "AGENT_DISPATCH_REGISTERED_WORKER",
                    "AGENT_DISPATCH_CALLER_HARNESS", "AGENT_DISPATCH_CURRENT_HARNESS",
                    "HEARTING_INLINE_FINISH_CRASH_AT"):
            os.environ.pop(key, None)
        for key in self.ARTIFACT_ENV_KEYS:
            os.environ.pop(key, None)
        self.assertFalse(any(key in os.environ for key in self.ARTIFACT_ENV_KEYS))
        artifact_producer.activate(
            self.root, repository_id="repo_" + "a" * 32,
            artifact_root_id="root_" + "b" * 32,
            w7={"campaign_id": "camp_" + "c" * 32},
        )
        gate = {
            "spec_read": {"satisfied": True, "source": "fixture"},
            "drift_verdict": "within-spec", "workflow_mode": "tracked",
            "artifact_guard": {"satisfied": True, "source": "fixture"},
        }
        self.prompt = self.base / "task.md"
        self.prompt.write_text("Exercise the direct inline finish transaction.\n", encoding="utf-8")
        compose = [sys.executable, str(ROOT / "utilities/capability-route.py"), "compose",
                   "--slug", "inline-finish-test", *self.CAMPAIGN_ARGUMENTS,
                   "--shape", "direct", "--capability", self.CAPABILITY, "--capability-mode", self.CAPABILITY_MODE,
                   "--intensity", "direct", "--cwd", str(self.repo),
                   "--artifact-root", str(self.root), "--tracking", "tracked",
                   "--prompt-file", str(self.prompt),
                   "--spec-read", "fixture", "--drift-verdict", "within-spec", "--artifact-guard", "fixture",
                   "--owner", "codex", "--parent-harness", "codex", *self.extra_compose_arguments()]
        composed = subprocess.run(compose, cwd=self.repo, env=os.environ.copy(), capture_output=True, text=True)
        self.assertEqual(composed.returncode, 0, composed.stderr)
        route_receipt = json.loads(composed.stdout)
        self.route_file = Path(route_receipt["route_file"])
        self.route = json.loads(self.route_file.read_text(encoding="utf-8"))
        # These are the historical cycle/v1 transaction tests. Reconstruct a
        # pre-journal seal (including its hash-derived ID), even for an old
        # route whose start never prepared a cycle. Fresh v2 public routes are
        # covered by artifact_journal.test.py without this fixture conversion.
        old_route_id = self.route["route_id"]
        self.route.pop("artifact_storage_contract_version", None)
        self.route["route_hash"] = CAP.route_hash(self.route)
        self.route["route_id"] = "rt-" + self.route["route_hash"].split(":", 1)[1][:16]
        old_path = self.route_file
        self.route_file = old_path.with_name(self.route["route_id"] + ".json")
        self.route_file.write_text(json.dumps(self.route))
        if old_path != self.route_file:
            old_path.unlink()
        start_output = composed.stdout + composed.stderr
        if self.started:
            started = subprocess.run([sys.executable, str(ROOT / "utilities/capability-route.py"), "start",
                                      "--route", str(self.route_file), "--jobs", str(self.jobs)],
                                     cwd=self.repo, env=os.environ.copy(), capture_output=True, text=True)
            self.assertEqual(started.returncode, 0, started.stderr)
            # stdout stays the one JSON receipt; one plain "next:" line closes stderr.
            json.loads(started.stdout)
            self.assertTrue(started.stderr.rstrip().splitlines()[-1].startswith("next: "), started.stderr)
            start_output = started.stdout + started.stderr
        self.cycle = artifact_producer.route_cycle_for(self.root, self.route) if self.started else None
        if self.started:
            self.assertIsNotNone(self.cycle, start_output + repr(artifact_producer.status(self.root)))
            self.cycle_dir = artifact_producer.cycle_dir(
                self.root, self.cycle["campaign_id"], self.cycle["cycle_id"], self.cycle)
            self.evidence = self.cycle_dir / "artifacts/documents/evidence.md"
            self.evidence.parent.mkdir(parents=True)
            self.evidence.write_bytes(b"exact terminal evidence\n")
        else:
            # The interrupted direct start left this route without a cycle: its
            # evidence still lives outside, exactly as the real incident's did.
            self.cycle_dir = None
            self.evidence = self.base / "outside-evidence.md"
            self.evidence.write_bytes(b"exact terminal evidence\n")
        self.summary = self.base / "summary.md"
        self.summary.write_text("Finished the inline route.\n", encoding="utf-8")
        self.command = [
            sys.executable, str(ROOT / "utilities/capability-route.py"), "finish",
            "--route", str(self.route_file), "--evidence", str(self.evidence),
            "--summary-file", str(self.summary),
        ]
        self.env = os.environ.copy()
        # `complete` would start a detached checkpoint that outlives the fixture root.
        self.env["AGENT_ARTIFACT_CHECKPOINT"] = "off"

    def extra_compose_arguments(self):
        return []

    def tearDown(self):
        lock = self.root / ".runtime/artifact-entrance-refresh.lock"
        if lock.exists():
            with lock.open("rb") as stream:
                fcntl.flock(stream, fcntl.LOCK_EX)
        for key, value in self.old_env.items():
            if value is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = value
        self.temp.cleanup()

    def finish(self, fault=None):
        env = self.env.copy()
        if fault:
            env["HEARTING_INLINE_FINISH_CRASH_AT"] = fault
        else:
            env.pop("HEARTING_INLINE_FINISH_CRASH_AT", None)
        return subprocess.run(self.command, cwd=self.repo, env=env, capture_output=True, text=True)

    def finish_as(self, harness, session_id):
        env = self.env.copy()
        for key in ("CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID", "OPENCODE_SESSION_ID"):
            env.pop(key, None)
        env[{"codex":"CODEX_THREAD_ID", "claude":"CLAUDE_CODE_SESSION_ID",
             "opencode":"OPENCODE_SESSION_ID"}[harness]] = session_id
        env["AGENT_DISPATCH_CALLER_HARNESS"] = harness
        return subprocess.run(self.command, cwd=self.repo, env=env, capture_output=True, text=True)
