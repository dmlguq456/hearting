#!/usr/bin/env python3
"""Cross-harness session registry (F-26b, plan.md §7.1/§7.4) — B-8.

Covers: session_registry.py reader/writer contract, its claude.py/codex.py/opencode.py
consumers (B-3/B-4/B-5), the managed Codex launch lifecycle that writes it
(B-2a/B-2b/B-2c), and the four display-bug fixes (B-6).
"""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import json
import os
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

_TESTS_DIR = os.path.dirname(os.path.abspath(__file__))
_TOOLS_DIR = os.path.dirname(os.path.dirname(_TESTS_DIR))
_REPO_ROOT = os.path.dirname(_TOOLS_DIR)
if _TOOLS_DIR not in sys.path:
    sys.path.insert(0, _TOOLS_DIR)

from fleet import model, session_registry                        # noqa: E402
from fleet.collectors import claude as claude_collector           # noqa: E402
from fleet.collectors import codex as codex_collector             # noqa: E402
from fleet.collectors import liveness                             # noqa: E402
from fleet.model import Session                                   # noqa: E402


class _RegistryDirMixin:
    def test_shared_directory_cache_preserves_directory_declared_harness(self):
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, '123.json').write_text(json.dumps({'pid': 123, 'sessionId': 'same'}))
            cache = session_registry.PassiveReadCache()
            with mock.patch.object(session_registry, '_dir_for', return_value=directory):
                self.assertEqual(session_registry.read('claude', 123, validation_cache=cache)['harness'], 'claude')
                self.assertEqual(session_registry.read('codex', 123, validation_cache=cache)['harness'], 'codex')
                self.assertEqual(session_registry.read('claude', 123, validation_cache=cache)['harness'], 'claude')

    """Points FLEET_SESSION_REGISTRY_DIR at a private tmpdir for the test's duration."""

    def setUp(self):
        super().setUp()
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self._old_env = os.environ.get("FLEET_SESSION_REGISTRY_DIR")
        os.environ["FLEET_SESSION_REGISTRY_DIR"] = self._tmp.name
        self.addCleanup(self._restore_env)

    def _write(self, harness, pid, **fields):
        directory = os.path.join(self._tmp.name, harness)
        os.makedirs(directory, mode=0o700, exist_ok=True)
        with open(os.path.join(directory, "%d.json" % pid), "w", encoding="utf-8") as handle:
            json.dump({"pid": pid, **fields}, handle)

    def _restore_env(self):
        if self._old_env is None:
            os.environ.pop("FLEET_SESSION_REGISTRY_DIR", None)
        else:
            os.environ["FLEET_SESSION_REGISTRY_DIR"] = self._old_env


class ConstantsTest(unittest.TestCase):
    def test_frozen_shapes(self):
        self.assertEqual(session_registry.HARNESSES, ("claude", "codex", "opencode"))
        self.assertEqual(len(session_registry.FIELDS), 16)
        self.assertEqual(session_registry.STATUSES, ("idle", "busy", "shell", "exited"))
        self.assertEqual(
            session_registry.WRITER_SUPPORT,
            {"claude": "runtime-native", "codex": "not-implemented",
             "opencode": "not-implemented"},
        )

    def test_an_unknown_harness_is_refused(self):
        with self.assertRaises(ValueError):
            session_registry.registry_path("gpt-cli", 1)


class ReadTest(_RegistryDirMixin, unittest.TestCase):
    def test_passive_parse_reuse_preserves_fresh_default_and_file_safety(self):
        self._write('codex', 41, sessionId='old', cwd='/repo')
        path = Path(session_registry.registry_path('codex', 41))
        cache = session_registry.PassiveReadCache()
        with mock.patch.object(session_registry.json, 'load', wraps=json.load) as parse:
            first = session_registry.read('codex', 41, validation_cache=cache)
            first['cwd'] = '/caller-mutation'
            again = session_registry.read('codex', 41, validation_cache=cache)
            self.assertEqual(again['cwd'], '/repo')
            self.assertEqual(parse.call_count, 1)
            self.assertEqual(session_registry.read('codex', 41), again)
            self.assertEqual(parse.call_count, 2)
            replacement = path.with_suffix('.new')
            replacement.write_text(json.dumps(dict(sessionId='new', cwd='/repo')))
            replacement.replace(path)
            self.assertEqual(session_registry.read('codex', 41, validation_cache=cache)['sessionId'], 'new')
            path.rename(replacement)
            path.symlink_to(replacement)
            self.assertIsNone(session_registry.read('codex', 41, validation_cache=cache))

    def test_a_record_reads_with_every_field(self):
        self._write("codex", 4242, cwd="/repo", status="busy")
        record = session_registry.read("codex", 4242)
        self.assertEqual(record["cwd"], "/repo")
        self.assertEqual(record["status"], "busy")
        self.assertEqual(record["pid"], 4242)
        self.assertEqual(record["harness"], "codex")
        self.assertEqual(set(record), set(session_registry.FIELDS))

    def test_symlink_is_rejected(self):
        real = os.path.join(self._tmp.name, "elsewhere.json")
        with open(real, "w", encoding="utf-8") as handle:
            json.dump({"pid": 12, "cwd": "/x"}, handle)
        target_dir = os.path.join(self._tmp.name, "codex")
        os.makedirs(target_dir, exist_ok=True)
        os.symlink(real, os.path.join(target_dir, "12.json"))
        self.assertIsNone(session_registry.read("codex", 12))

    def test_foreign_uid_is_rejected(self):
        self._write("codex", 13, cwd="/repo")
        with mock.patch.object(session_registry.os, "getuid", return_value=os.getuid() + 1):
            self.assertIsNone(session_registry.read("codex", 13))

    def test_oversized_file_is_rejected(self):
        directory = os.path.join(self._tmp.name, "codex")
        os.makedirs(directory, exist_ok=True)
        path = os.path.join(directory, "14.json")
        with open(path, "w", encoding="utf-8") as handle:
            json.dump({"pid": 14, "cwd": "x" * (session_registry._MAX_BYTES + 1)}, handle)
        self.assertIsNone(session_registry.read("codex", 14))

    def test_corrupt_json_is_none(self):
        directory = os.path.join(self._tmp.name, "codex")
        os.makedirs(directory, exist_ok=True)
        with open(os.path.join(directory, "15.json"), "w", encoding="utf-8") as handle:
            handle.write("{not json")
        self.assertIsNone(session_registry.read("codex", 15))


class ApplyToSessionTest(unittest.TestCase):
    RECORD = {field: None for field in session_registry.FIELDS}

    def _record(self, **over):
        rec = dict(self.RECORD)
        rec.update(over)
        return rec

    def test_claude_and_codex_records_fill_the_same_session_fields(self):
        record = self._record(
            sessionId="sid-1", status="busy", name="my-session", nameSource="user",
            kind="interactive", procStart="123456", startedAt=1000000, updatedAt=1000500,
        )
        claude_sess = Session(harness="claude", pid=1)
        codex_sess = Session(harness="codex", pid=2)
        session_registry.apply_to_session(claude_sess, record, "claude")
        session_registry.apply_to_session(codex_sess, record, "codex")
        for field in ("session_id", "status", "slug", "registry_name", "runtime_name",
                      "kind", "registry_proc_start", "started_at", "updated_at"):
            self.assertEqual(
                getattr(claude_sess, field), getattr(codex_sess, field), field)
        self.assertEqual(claude_sess.session_id, "sid-1")
        self.assertEqual(claude_sess.status, "busy")

    def test_derived_tag_branch_is_claude_only(self):
        record = self._record(name="repo-a9", nameSource="derived")
        claude_sess = Session(harness="claude", pid=1)
        codex_sess = Session(harness="codex", pid=2)
        session_registry.apply_to_session(claude_sess, record, "claude")
        session_registry.apply_to_session(codex_sess, record, "codex")
        self.assertIsNotNone(claude_sess.session_tag)
        self.assertIsNone(codex_sess.session_tag)

    def test_absent_keys_are_none_not_synthesized(self):
        sess = Session(harness="codex", pid=3)
        session_registry.apply_to_session(sess, self._record(), "codex")
        self.assertIsNone(sess.status)
        self.assertIsNone(sess.started_at)
        self.assertIsNone(sess.updated_at)


class ClassifySessionTierOneTest(unittest.TestCase):
    """The registry's `status`/`procStart` reach classify_session harness-neutrally
    (model.py:1262 only special-cases codex when `st is None`)."""

    def setUp(self):
        model.reset_state_tracker()

    def test_status_busy_is_tier1_working(self):
        sess = Session(harness="codex", pid=os.getpid(), cwd="/repo")
        session_registry.apply_to_session(
            sess, {**ApplyToSessionTest.RECORD, "status": "busy"}, "codex")
        state = liveness.classify(sess, time.time())
        self.assertEqual(state, "working")
        self.assertEqual(sess.state_evidence["tier"], 1)

    def test_proc_start_mismatch_is_dead(self):
        sess = Session(harness="codex", pid=os.getpid(), cwd="/repo")
        session_registry.apply_to_session(
            sess,
            {**ApplyToSessionTest.RECORD, "status": "busy", "procStart": "not-the-real-one"},
            "codex",
        )
        state = liveness.classify(sess, time.time())
        self.assertEqual(state, "dead")


class ImportContractTest(unittest.TestCase):
    def test_importable_with_only_tools_on_sys_path(self):
        import subprocess
        code = (
            "import sys; sys.path.insert(0, %r); "
            "from fleet import session_registry; print(session_registry.state_root())"
        ) % _TOOLS_DIR
        with tempfile.TemporaryDirectory() as outside:
            env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
            result = subprocess.run(
                [sys.executable, "-c", code], cwd=outside, env=env,
                capture_output=True, text=True, timeout=20,
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertTrue(result.stdout.strip())


class DurationLabelTest(unittest.TestCase):
    def test_window_minutes_10080_labels_7d(self):
        win = codex_collector._window_from_limit(
            "primary", {"used_percent": 91, "window_minutes": 10080}, "5h")
        self.assertEqual(win["label"], "7d")
        self.assertEqual(win["duration_seconds"], 604800)

    def test_window_minutes_zero_or_missing_is_no_duration_source(self):
        for value in (0, None, True):
            with self.subTest(window_minutes=value):
                self.assertIsNone(codex_collector._limit_window_seconds({"window_minutes": value}))


class AppServerVisibilityTest(unittest.TestCase):
    def test_a_codex_app_server_is_a_session_only_with_its_id(self):
        for harness, sid, visible in (("codex", "sid-x", True), ("codex", None, False), ("claude", "sid-x", False)):
            with self.subTest(harness=harness, sid=sid):
                sess = Session(harness=harness, pid=1, app_server=True, session_id=sid, liveness="idle")
                self.assertIs(model.session_parent_visible(sess), visible)


class ResumeAliasTest(unittest.TestCase):
    """Prior session ids a resume/fork left behind, derived from the live process's own
    argv. Measured 2026-09-09: pid 2979449 ran
    `… --session-id 10000087-… --fork-session --resume …/10000072-….jsonl`, and the peer
    ledger held that conversation's receipts under BOTH ids — the older one carrying the
    sender identity the newer one lacked. Nothing on disk records the equivalence."""

    _NEW = "10000087-0000-4000-8000-000000000096"
    _OLD = "10000072-0000-4000-8000-000000000080"

    def test_resume_path_stem_becomes_an_alias(self):
        argv = ["claude", "--session-id", self._NEW, "--fork-session",
                "--resume", "/home/u/.claude/projects/-x/%s.jsonl" % self._OLD]
        self.assertEqual(session_registry.session_aliases("claude", 1, argv=argv), [self._OLD])

    def test_bare_resume_id_is_accepted_too(self):
        argv = ["claude", "--resume", self._OLD, "--session-id", self._NEW]
        self.assertEqual(session_registry.session_aliases("claude", 1, argv=argv), [self._OLD])

    def test_a_session_is_never_its_own_alias(self):
        argv = ["claude", "--session-id", self._NEW, "--resume", "%s.jsonl" % self._NEW]
        self.assertEqual(session_registry.session_aliases("claude", 1, argv=argv), [])

    def test_non_uuid_resume_values_are_ignored(self):
        for value in ("--last", "/x/latest.jsonl", "../../etc/passwd", ""):
            argv = ["claude", "--session-id", self._NEW, "--resume", value]
            self.assertEqual(session_registry.session_aliases("claude", 1, argv=argv), [])

    def test_alias_history_is_bounded(self):
        argv = ["claude"]
        for index in range(20):
            argv += ["--resume", "%08x-0000-4000-8000-000000000000" % index]
        aliases = session_registry.session_aliases("claude", 1, argv=argv)
        self.assertEqual(len(aliases), session_registry._MAX_ALIASES)
        self.assertEqual(len(set(aliases)), len(aliases))

    def test_support_is_declared_per_harness_and_gates_derivation(self):
        self.assertEqual(session_registry.ALIAS_SUPPORT["claude"], "proc-argv")
        for harness in ("codex", "opencode"):
            self.assertEqual(session_registry.ALIAS_SUPPORT[harness], "not-implemented")
            argv = ["x", "--session-id", self._NEW, "--resume", "%s.jsonl" % self._OLD]
            self.assertEqual(session_registry.session_aliases(harness, 1, argv=argv), [])
        with self.assertRaises(ValueError):
            session_registry.session_aliases("nope", 1, argv=["x"])

    def test_unreadable_process_is_silence_not_an_error(self):
        self.assertEqual(session_registry.session_aliases("claude", 2 ** 30), [])
        self.assertEqual(session_registry.session_aliases("claude", "not-a-pid"), [])


if __name__ == "__main__":
    unittest.main(verbosity=2)
