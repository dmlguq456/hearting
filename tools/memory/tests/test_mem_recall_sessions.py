#!/usr/bin/env python3
"""`mem recall --sessions` searches Claude, Codex and OpenCode session records alike."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

MEM = Path(__file__).resolve().parents[1] / "mem.py"
TOKEN = "zzxsessionsneedlezz"


def encode_project_dir(path):
    spec = importlib.util.spec_from_file_location(
        "claude_project_dir_fixture", Path(__file__).resolve().parents[3] / "utilities" / "claude_project_dir.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.encode_project_dir(str(path))


class RecallSessionsCliTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="mem-recall-sessions-", dir="/tmp")
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.home = self.root / "home"
        self.home.mkdir()
        self.project = self.root / "project"
        self.project.mkdir()
        self.elsewhere = self.root / "elsewhere"
        self.elsewhere.mkdir()
        # Claude: one hit line in this project's per-project JSONL, many more for the cap test.
        self.claude_dir = self.root / "claude-projects" / encode_project_dir(self.project)
        self.claude_dir.mkdir(parents=True)
        self.claude_file = self.claude_dir / "sess.jsonl"
        self.claude_file.write_text(
            json.dumps({"type": "user", "message": {"content": f"before {TOKEN} after"}}) + "\n",
            encoding="utf-8")
        # Codex: rollout session_meta carries the cwd; a second rollout belongs elsewhere.
        self.codex_dir = self.root / "codex-sessions" / "2026" / "01" / "01"
        self.codex_dir.mkdir(parents=True)
        self._rollout("rollout-2026-01-01T00-00-00-01234567-89ab-cdef-0123-456789abcdef.jsonl", self.project)
        self._rollout("rollout-2026-01-01T01-00-00-fedcba98-7654-3210-fedc-ba9876543210.jsonl", self.elsewhere)
        (self.codex_dir / "rollout-2026-01-01T02-00-00-aaaaaaa0-1111-2222-3333-444444444444.jsonl.zst") \
            .write_bytes(b"not really zstd")
        # OpenCode: session DB with one session per directory, text parts carrying the token.
        self.opencode_db = self.root / "opencode.db"
        con = sqlite3.connect(self.opencode_db)
        con.execute("CREATE TABLE session(id TEXT, directory TEXT)")
        con.execute("CREATE TABLE message(id TEXT, session_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT)")
        con.execute("CREATE TABLE part(id TEXT, message_id TEXT, session_id TEXT, time_created INTEGER, time_updated INTEGER, data TEXT)")
        for sid, directory in (("ses_here", str(self.project)), ("ses_there", str(self.elsewhere))):
            con.execute("INSERT INTO session VALUES(?, ?)", (sid, directory))
            con.execute("INSERT INTO part VALUES(?,?,?,?,?,?)",
                        (f"prt-{sid}", f"msg-{sid}", sid, 1, 1,
                         json.dumps({"type": "text", "text": f"before {TOKEN} after"})))
        con.commit()
        con.close()
        self.env = self._environment()

    def _rollout(self, name, cwd):
        (self.codex_dir / name).write_text("\n".join([
            json.dumps({"type": "session_meta", "payload": {"cwd": str(cwd)}}),
            json.dumps({"type": "event_msg", "payload": {"message": f"before {TOKEN} after"}}),
        ]) + "\n", encoding="utf-8")

    def _environment(self, **extra):
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("MEM_", "AGENT_", "CODEX_", "OPENCODE_", "FLEET_"))}
        env.pop("PYTHONPYCACHEPREFIX", None)
        env.pop("PYTHONDONTWRITEBYTECODE", None)
        env.update({"HOME": str(self.home), "XDG_STATE_HOME": str(self.root / "state"),
                    "XDG_DATA_HOME": str(self.root / "data"),
                    "MEM_STORE": str(self.root / "store"),
                    "MEM_PROJECTS": str(self.root / "claude-projects"),
                    "CODEX_SESSIONS": str(self.root / "codex-sessions"),
                    "OPENCODE_DB": str(self.opencode_db),
                    "MEM_EXCHANGE_AUTO": "0", "TMPDIR": "/tmp"})
        env.update(extra)
        return env

    def run_mem(self, *args, env=None):
        merged = {**self.env, **(env or {})}
        return subprocess.run([sys.executable, str(MEM), *args], cwd=self.project, env=merged,
                              text=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)

    def labeled(self, out):
        return [line for line in out.splitlines()
                if line.startswith(("claude: ", "codex: ", "opencode: "))]

    def test_all_three_tools_hit_with_labels_scoped_to_this_project(self):
        result = self.run_mem("recall", TOKEN, "--sessions")
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = self.labeled(result.stdout)
        self.assertEqual([line.split(":", 1)[0] for line in lines], ["claude", "codex", "opencode"])
        # The other projects' Codex/OpenCode hits stay out of scope.
        self.assertEqual(sum(TOKEN in line for line in lines), 3)
        self.assertIn("(skipped 1 compressed codex session records (.jsonl.zst))", result.stdout)

    def test_all_scopes_include_the_other_projects_records(self):
        result = self.run_mem("recall", TOKEN, "--sessions", "--all")
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = self.labeled(result.stdout)
        self.assertEqual(len(lines), 5)

    def test_the_v2_opencode_tables_are_searched_when_they_are_all_there_is(self):
        # Current windows write session_v2/session_message only: a DB with just the
        # new tables (no session/part) still hits, scoped by session_v2.directory.
        db = self.root / "opencode-v2.db"
        con = sqlite3.connect(db)
        con.execute("CREATE TABLE session_v2(id TEXT, directory TEXT)")
        con.execute("CREATE TABLE session_message(id TEXT, session_id TEXT, type TEXT, seq INTEGER,"
                    " time_created INTEGER, time_updated INTEGER, data TEXT)")
        for sid, directory in (("ses_v2here", str(self.project)), ("ses_v2there", str(self.elsewhere))):
            con.execute("INSERT INTO session_v2 VALUES(?, ?)", (sid, directory))
        con.execute("INSERT INTO session_message VALUES('m1', 'ses_v2here', 'user', 1, 1, 1, ?)",
                    (json.dumps({"text": f"before {TOKEN} after", "time": {"created": 1}}),))
        con.execute("INSERT INTO session_message VALUES('m2', 'ses_v2here', 'assistant', 2, 2, 2, ?)",
                    (json.dumps({"content": [{"type": "tool", "text": TOKEN},
                                              {"type": "text", "text": f"assistant {TOKEN} here"}]}),))
        con.execute("INSERT INTO session_message VALUES('m3', 'ses_v2there', 'user', 1, 1, 1, ?)",
                    (json.dumps({"text": f"before {TOKEN} after", "time": {"created": 1}}),))
        con.commit()
        con.close()
        result = self.run_mem("recall", TOKEN, "--sessions", env={"OPENCODE_DB": str(db)})
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = [line for line in self.labeled(result.stdout) if line.startswith("opencode: ")]
        self.assertTrue(any("ses_v2here" in line for line in lines), result.stdout)
        self.assertFalse(any("ses_v2there" in line for line in lines), result.stdout)

    def test_a_project_rollout_survives_a_flood_of_other_projects_hits(self):
        # 400 hit lines in another project's rollout (written first, so a whole-tree
        # search capped before the cwd filter meets them first) must not crowd this
        # project's single Codex hit out.
        other = self.codex_dir / "rollout-2026-01-01T00-00-00-00000000-0000-0000-0000-000000000000.jsonl"
        own = self.codex_dir / "rollout-2026-01-01T00-00-00-01234567-89ab-cdef-0123-456789abcdef.jsonl"
        own.unlink()
        other.write_text("\n".join(
            [json.dumps({"type": "session_meta", "payload": {"cwd": str(self.elsewhere)}})]
            + [json.dumps({"message": f"hit {i} {TOKEN}"}) for i in range(400)]) + "\n",
            encoding="utf-8")
        self._rollout(own.name, self.project)
        result = self.run_mem("recall", TOKEN, "--sessions")
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = self.labeled(result.stdout)
        codex = [line for line in lines if line.startswith("codex: ")]
        self.assertEqual(len(codex), 1, result.stdout)
        self.assertIn(f"before {TOKEN} after", codex[0])

    def test_the_thirty_line_cap_holds_across_tools(self):
        self.claude_file.write_text(
            "".join(json.dumps({"message": {"content": f"hit {i} {TOKEN}"}}) + "\n" for i in range(35)),
            encoding="utf-8")
        result = self.run_mem("recall", TOKEN, "--sessions")
        self.assertEqual(result.returncode, 0, result.stderr)
        lines = self.labeled(result.stdout)
        self.assertLessEqual(len(lines), 30)
        self.assertEqual({line.split(":", 1)[0] for line in lines}, {"claude", "codex", "opencode"})


if __name__ == "__main__":
    unittest.main(verbosity=2)
