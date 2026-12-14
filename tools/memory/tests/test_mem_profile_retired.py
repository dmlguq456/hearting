#!/usr/bin/env python3
"""The profile path is retired: commands guide and exit 2, inject omits it,
and legacy profile records stay archived (supersede still refuses them).

Preferences (durable `preference` records) replace per-aspect profile bodies.
Workers receive relevant preferences through `bootstrap-context`; the main
session finds them with `mem recall`. The one-version guidance below keeps
old callers from failing silently.
"""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from helpers import MEMORY_DIR


MEM = MEMORY_DIR / "mem.py"

PROFILE_BODY = """aspect: 06_collaboration_style

## 협업 방식
- 먼저 방향을 짧게 확인한다.
"""


class ProfileRetiredTest(unittest.TestCase):

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.store = self.root / "store"
        self.projects = self.root / "projects"
        for path in (self.store, self.projects,
                     self.root / "home", self.root / "state"):
            path.mkdir()
        config = self.root / "config" / "hearting"
        config.mkdir(parents=True)
        (config / "memory-sync.json").write_text('{"enabled": false}\n')
        self.profile_id = self.written_id(self.mem(
            "add", "durable", "profile", PROFILE_BODY, "--scope", "global",
            "--source", "user-profile:06_collaboration_style"))
        self.pref1_id = self.written_id(self.mem(
            "add", "durable", "preference", "먼저 방향을 짧게 확인한다.",
            "--scope", "global", "--source", "test:pref-one"))
        self.pref2_id = self.written_id(self.mem(
            "add", "durable", "preference", "먼저 방향을 짧게 확인하고 한 줄로 요약한다.",
            "--scope", "global", "--source", "test:pref-two"))

    def tearDown(self):
        self.tempdir.cleanup()

    def env(self, **extra):
        env = {
            key: value for key, value in os.environ.items()
            if not key.startswith(("MEM_", "AGENT_", "CODEX_", "OPENCODE_"))
        }
        env.update({
            "HOME": str(self.root / "home"),
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "XDG_STATE_HOME": str(self.root / "state"),
            "XDG_DATA_HOME": str(self.root / "data"),
            "MEM_STORE": str(self.store),
            "MEM_PROJECTS": str(self.projects),
            "MEM_DUMP_COMMIT": "0",
            "MEM_EXCHANGE_AUTO": "0",
            "PYTHONDONTWRITEBYTECODE": "1",
        })
        env.update(extra)
        return env

    def mem(self, *args, check=True):
        result = subprocess.run(
            [sys.executable, str(MEM), *args],
            cwd=self.project,
            env=self.env(),
            text=True,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=120,
        )
        if check:
            self.assertEqual(result.returncode, 0, result.stderr + result.stdout)
        return result

    @staticmethod
    def written_id(result):
        for line in reversed(result.stdout.splitlines()):
            if re.match(r"^\[(write|upsert|reinforce)\]", line):
                return line.rsplit(maxsplit=1)[-1]
        raise AssertionError(f"no record id in output: {result.stdout!r}")

    def status(self, rid):
        con = sqlite3.connect(self.store / "memory.db")
        try:
            (status,) = con.execute(
                "SELECT status FROM records WHERE id=?", (rid,)).fetchone()
            return status
        finally:
            con.close()

    def assert_retired(self, result):
        self.assertEqual(result.returncode, 2, result.stdout + result.stderr)
        self.assertEqual(result.stdout.strip(), "")
        lines = [ln for ln in result.stderr.splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1, result.stderr)
        self.assertIn("retired", lines[0])
        self.assertIn("recall", lines[0])

    def test_profile_command_is_retired_with_guidance(self):
        self.assert_retired(self.mem("profile", "06_collaboration_style", check=False))

    def test_profile_append_is_retired_with_guidance(self):
        self.assert_retired(self.mem(
            "profile-append", "06_collaboration_style", "새 메모 한 줄.", check=False))
        # Nothing was written: the profile body is unchanged.
        con = sqlite3.connect(self.store / "memory.db")
        try:
            (body,) = con.execute(
                "SELECT body FROM records WHERE id=?", (self.profile_id,)).fetchone()
            self.assertEqual(body, PROFILE_BODY)
        finally:
            con.close()

    def test_export_profile_target_is_retired_with_guidance(self):
        self.assert_retired(self.mem("export", "--target", "profile", check=False))

    def test_inject_no_longer_summarizes_profiles(self):
        self.mem("note", "이번 프로젝트 작업 메모 한 줄.")
        out = self.mem("inject").stdout
        self.assertIn("Working memory", out)
        self.assertNotIn("user profile", out)
        self.assertNotIn("profile aspects", out)

    def test_profile_supersede_stays_refused(self):
        # Archived profile records cannot be superseded or reactivated; the
        # v2 sync graph refuses profile endpoints, so the CLI refuses too.
        refused = self.mem("supersede", self.profile_id, "--by", self.pref1_id, check=False)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("refused profile", refused.stdout)
        self.assertEqual(self.status(self.profile_id), "active")

    def test_candidates_never_offer_an_archived_profile(self):
        # The prompt-time candidate probe must not surface retired profile
        # records (they stay archived for an explicit show only), while a
        # preference matching the same token is still offered.
        token = "archivedprobe9x"
        profile_id = self.written_id(self.mem(
            "add", "durable", "profile", f"{token} archived profile body.",
            "--scope", "global", "--source", "user-profile:candidate-archive"))
        pref_id = self.written_id(self.mem(
            "add", "durable", "preference", f"{token} preference rule body.",
            "--scope", "global", "--source", "test:candidate-pref"))
        out = self.mem("candidates", token).stdout
        self.assertNotIn(profile_id, out)
        self.assertIn(pref_id, out)
        shown = self.mem("show", profile_id, "--no-touch").stdout
        self.assertIn(token, shown)

    def test_pending_delivery_stays_protected_from_supersede(self):
        pending_id = self.written_id(self.mem(
            "add", "working", "handoff", "아직 소비하지 않은 의무 한 줄.",
            "--requires-consume"))
        refused = self.mem("supersede", self.pref1_id, "--by", pending_id, check=False)
        self.assertEqual(refused.returncode, 1)
        self.assertIn("pending-delivery", refused.stdout)
        self.assertEqual(self.status(self.pref1_id), "active")


if __name__ == "__main__":
    unittest.main()
