#!/usr/bin/env python3
"""A source-keyed overwrite must leave the previous body recoverable.

``mem add ... --source S`` updates the record with the same source in place.
That is the intended identity contract (profiles, pending handoffs, migrate
re-runs), but a different body used to replace the old one with no local
record of it.  These checks drive the public CLI in a throwaway store with the
exchange remote off.
"""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import json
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
HISTORY_NAME = "source-history.jsonl"

FIRST = "The first body written under this source key, kept for recovery."
SECOND = "The second body written under the same source key replaces it."
THIRD = "A third body under the same source key, longer than the others."


class SourceHistoryTest(unittest.TestCase):

    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.root = Path(self.tempdir.name)
        self.project = self.root / "project"
        self.project.mkdir()
        self.other_project = self.root / "other-project"
        self.other_project.mkdir()
        self.store = self.root / "store"
        self.projects = self.root / "projects"
        self.profile_dir = self.root / "profile"
        for path in (self.store, self.projects, self.profile_dir,
                     self.root / "home", self.root / "state"):
            path.mkdir()
        config = self.root / "config" / "hearting"
        config.mkdir(parents=True)
        (config / "memory-sync.json").write_text('{"enabled": false}\n')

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
            "MEM_PROFILE": str(self.profile_dir),
            "MEM_DUMP_COMMIT": "0",
            "MEM_EXCHANGE_AUTO": "0",
            "PYTHONDONTWRITEBYTECODE": "1",
        })
        env.update(extra)
        return env

    def mem(self, *args, cwd=None, env_extra=None, check=True):
        result = subprocess.run(
            [sys.executable, str(MEM), *args],
            cwd=cwd or self.project,
            env=self.env(**(env_extra or {})),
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

    def add(self, body, source, *extra, tier="durable", rtype="decision", cwd=None):
        return self.mem("add", tier, rtype, body, "--source", source, *extra, cwd=cwd)

    def row(self, rid):
        con = sqlite3.connect(self.store / "memory.db")
        try:
            return con.execute(
                "SELECT body, delivery_state, status FROM records WHERE id=?",
                (rid,)).fetchone()
        finally:
            con.close()

    def history_files(self):
        return sorted(self.store.glob("source-history*.jsonl"))

    def history_lines(self):
        lines = []
        for path in self.history_files():
            lines.extend(l for l in path.read_text().splitlines() if l.strip())
        return lines

    # -- the reported defect -------------------------------------------------

    def test_overwrite_keeps_previous_body_and_can_be_reverted(self):
        rid = self.written_id(self.add(FIRST, "test:overwrite"))
        second = self.add(SECOND, "test:overwrite")
        self.assertEqual(self.written_id(second), rid)
        self.assertEqual(self.row(rid)[0], SECOND)

        listing = self.mem("history", rid).stdout
        self.assertIn("test:overwrite", listing)
        self.assertIn("The first body", listing)

        shown = self.mem("history", rid, "--show", "1").stdout
        self.assertIn(FIRST, shown)

        self.mem("history", rid, "--restore", "1")
        self.assertEqual(self.row(rid)[0], FIRST)
        # The revert is itself a source overwrite: the round trip stays possible.
        self.mem("history", rid, "--restore", "1")
        self.assertEqual(self.row(rid)[0], SECOND)

    def test_overwrite_output_announces_the_kept_body(self):
        rid = self.written_id(self.add(FIRST, "test:announce"))
        second = self.add(SECOND, "test:announce")
        self.assertRegex(second.stdout, r"(?m)^\[upsert\] .*" + re.escape(rid) + r"$")
        self.assertRegex(second.stdout, rf"(?m)^\[history\] .*mem history {re.escape(rid)}")
        # Identity output stays parseable: one line carries the arrow and the id.
        self.assertEqual(sum("→" in line for line in second.stdout.splitlines()), 1)

    def test_same_body_again_creates_no_history(self):
        rid = self.written_id(self.add(FIRST, "test:same"))
        again = self.add(FIRST, "test:same")
        self.assertEqual(self.written_id(again), rid)
        self.assertNotIn("[history]", again.stdout)
        self.assertEqual(self.history_lines(), [])
        self.assertIn("no previous", self.mem("history", rid).stdout.lower())

    def test_history_record_shape_and_permissions(self):
        rid = self.written_id(self.add(FIRST, "test:shape", "--tags", "a,b"))
        self.add(SECOND, "test:shape")
        (path,) = self.history_files()
        self.assertEqual(path.name, HISTORY_NAME)
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        (entry,) = [json.loads(line) for line in self.history_lines()]
        self.assertEqual(entry["id"], rid)
        self.assertEqual(entry["source"], "test:shape")
        self.assertEqual(entry["tier"], "durable")
        self.assertEqual(entry["scope"], "project")
        self.assertEqual(entry["type"], "decision")
        self.assertEqual(entry["prev_body"], FIRST)
        self.assertEqual(entry["prev_tags"], ["a", "b"])
        self.assertTrue(entry["cwd_origin"])
        self.assertTrue(entry["prev_updated"])
        self.assertTrue(entry["replaced_at"])
        self.assertTrue(entry["actor"])
        self.assertIn("prev_headline", entry)
        # The write's own place in the store's commit order, never a clock.
        self.assertIsInstance(entry["write_replica"], str)
        self.assertTrue(entry["write_replica"])
        self.assertIs(type(entry["write_counter"]), int)
        self.assertGreater(entry["write_counter"], 0)
        self.assertNotIn("replaced_ns", entry)

    # -- source-keyed callers keep their ID and upsert meaning --------------

    def test_profile_source_keeps_id_and_newest_body(self):
        source = "user-profile:workstyle"
        first = self.written_id(self.add(
            FIRST, source, "--scope", "global", rtype="profile"))
        second = self.written_id(self.add(
            SECOND, source, "--scope", "global", rtype="profile"))
        self.assertEqual(first, second)
        self.assertEqual(self.row(first)[0], SECOND)
        self.assertIn(SECOND, self.mem("show", first).stdout)
        # Global records are readable from any project, so recovery is too.
        shown = self.mem("history", first, "--show", "1", cwd=self.other_project).stdout
        self.assertIn(FIRST, shown)
        self.mem("history", first, "--restore", "1", cwd=self.other_project)
        self.assertEqual(self.row(first)[0], FIRST)

    def test_ordinary_source_update_keeps_a_pending_thread_without_expiry(self):
        source = "fixture:pending-thread"
        kind = dict(tier="working", rtype="thread")
        rid = self.written_id(self.add(FIRST, source, "--requires-consume", **kind))
        self.assertEqual(self.written_id(self.add(SECOND, source, **kind)), rid)
        self.assertEqual(self.row(rid), (SECOND, "pending", "active"))
        with sqlite3.connect(self.store / "memory.db") as con:
            query = "SELECT expires FROM records WHERE id=?"
            self.assertIsNone(con.execute(query, (rid,)).fetchone()[0])
            self.mem("consume", rid)
            self.assertEqual(self.row(rid), (SECOND, "consumed", "active"))
            self.assertIsNotNone(con.execute(query, (rid,)).fetchone()[0])

    def test_pending_handoff_keeps_id_and_stays_pending(self):
        source = "handoff:test-thread"
        first = self.written_id(self.add(
            FIRST, source, "--requires-consume", rtype="handoff", tier="working"))
        second = self.written_id(self.add(
            SECOND, source, "--requires-consume", rtype="handoff", tier="working"))
        self.assertEqual(first, second)
        body, delivery, status = self.row(first)
        self.assertEqual((body, delivery, status), (SECOND, "pending", "active"))
        self.mem("history", first, "--restore", "1")
        body, delivery, _status = self.row(first)
        self.assertEqual((body, delivery), (FIRST, "pending"))

    def test_migrate_rerun_keeps_id_and_the_old_file_body(self):
        encoded = "-tmp-source-history-project"
        memory_dir = self.projects / encoded / "memory"
        memory_dir.mkdir(parents=True)
        note = memory_dir / "note.md"
        note.write_text(f"---\ntype: lesson\n---\n{FIRST}\n")
        self.mem("migrate", "--apply", "--all-projects")
        source = f"auto-memory:{encoded}/note.md"
        con = sqlite3.connect(self.store / "memory.db")
        try:
            (rid,) = con.execute(
                "SELECT id FROM records WHERE source=?", (source,)).fetchone()
        finally:
            con.close()
        note.write_text(f"---\ntype: lesson\n---\n{SECOND}\n")
        self.mem("migrate", "--apply", "--all-projects")
        con = sqlite3.connect(self.store / "memory.db")
        try:
            rows = con.execute(
                "SELECT id, body FROM records WHERE source=?", (source,)).fetchall()
        finally:
            con.close()
        self.assertEqual([r[0] for r in rows], [rid])
        self.assertIn("second body", rows[0][1])
        entries = [json.loads(line) for line in self.history_lines()]
        self.assertEqual([e["id"] for e in entries], [rid])
        self.assertIn("first body", entries[0]["prev_body"])
        # migrate runs again with no file change: no further history.
        self.mem("migrate", "--apply", "--all-projects")
        self.assertEqual(len(self.history_lines()), 1)

    # -- boundaries ---------------------------------------------------------

    def test_history_of_another_project_is_not_readable(self):
        rid = self.written_id(self.add(FIRST, "test:scoped"))
        self.add(SECOND, "test:scoped")
        refused = self.mem("history", rid, "--show", "1", cwd=self.other_project,
                           check=False)
        self.assertNotIn(FIRST, refused.stdout + refused.stderr)
        self.assertNotEqual(refused.returncode, 0)
        self.mem("history", rid, "--restore", "1", cwd=self.other_project, check=False)
        self.assertEqual(self.row(rid)[0], SECOND)

    def test_history_write_failure_does_not_fail_the_write(self):
        rid = self.written_id(self.add(FIRST, "test:diskfull"))
        (self.store / HISTORY_NAME).mkdir()  # unwritable as a file
        result = self.add(SECOND, "test:diskfull")
        self.assertEqual(self.written_id(result), rid)
        self.assertEqual(self.row(rid)[0], SECOND)
        warnings = [l for l in result.stderr.splitlines() if "[history]" in l]
        self.assertEqual(len(warnings), 1, result.stderr)

    def test_large_history_rotates_without_losing_bodies(self):
        rid = self.written_id(self.add("body number 0 " + "x" * 60, "test:rotate"))
        for n in range(1, 9):
            self.add(f"body number {n} " + "x" * 60, "test:rotate",
                     )
            # each overwrite records the body it replaced
        # Re-run with a tiny size cap so the file has to rotate.
        small = {"MEM_SOURCE_HISTORY_MAX_BYTES": "600"}
        for n in range(9, 16):
            self.mem("add", "durable", "decision", f"body number {n} " + "x" * 60,
                     "--source", "test:rotate", env_extra=small)
        self.assertGreater(len(self.history_files()), 1)
        bodies = {json.loads(line)["prev_body"].split()[2]
                  for line in self.history_lines()}
        self.assertEqual(bodies, {str(n) for n in range(0, 15)})
        # Recovery reads every generation, newest first.
        listing = self.mem("history", rid).stdout
        self.assertIn("body number 14", listing)
        self.assertIn("body number 0", listing)

    def test_concurrent_overwrites_lose_no_previous_body(self):
        rid = self.written_id(self.add("body number 0 " + "x" * 60, "test:race"))
        small = {"MEM_SOURCE_HISTORY_MAX_BYTES": "700"}
        procs = []
        for n in range(1, 13):
            procs.append(subprocess.Popen(
                [sys.executable, str(MEM), "add", "durable", "decision",
                 f"body number {n} " + "x" * 60, "--source", "test:race"],
                cwd=self.project, env=self.env(**small), text=True,
                stdout=subprocess.PIPE, stderr=subprocess.PIPE))
        for proc in procs:
            out, err = proc.communicate(timeout=120)
            self.assertEqual(proc.returncode, 0, err + out)
        final = self.row(rid)[0]
        kept = {json.loads(line)["prev_body"].split()[2] for line in self.history_lines()}
        written = {str(n) for n in range(0, 13)}
        # Every body but the one still in the record was replaced, and each is kept.
        self.assertEqual(kept, written - {final.split()[2]})
        self.assertGreater(len(self.history_files()), 1)
        self.assertEqual(len(self.history_lines()), 12)
        # Each append reached the disk, and each write has its own place in the commit order.
        dots = [(entry["write_replica"], entry["write_counter"])
                for entry in map(json.loads, self.history_lines())]
        self.assertEqual(len(set(dots)), 12)
        listed = self.listed(rid)
        self.assertEqual(len(listed), 12)
        counters = dict((entry["prev_body"].split()[2], entry["write_counter"])
                        for entry in map(json.loads, self.history_lines()))
        self.assertEqual([counters[n] for n in listed], sorted(counters.values(), reverse=True))

    # -- a damaged or reordered file (the work basis reads it too) ----------

    def listed(self, rid):
        """The body numbers ``mem history`` lists, newest first."""
        return [line.split(": ", 1)[1].split()[2] for line in self.mem("history", rid).stdout.splitlines()
                if re.match(r"^\s+\d+\. replaced ", line)]

    def driver(self, code):
        script = f"import sys\nsys.path.insert(0, {str(MEMORY_DIR)!r})\nimport mem\n{code}"
        return subprocess.run([sys.executable, "-c", script], cwd=self.project, env=self.env(), text=True,
                              capture_output=True, timeout=120)

    def numbered(self, rid, count, source):
        self.written_id(self.add("body number 0 " + "x" * 20, source))
        for n in range(1, count + 1):
            self.add(f"body number {n} " + "x" * 20, source)

    def test_an_append_after_a_torn_tail_starts_its_own_line(self):
        rid = self.written_id(self.add("body number 0 " + "x" * 20, "test:torn"))
        self.add("body number 1 " + "x" * 20, "test:torn")
        path = self.store / HISTORY_NAME
        line = json.dumps({"id": rid, "prev_body": "가나다라"}, ensure_ascii=False).encode("utf-8")
        with path.open("ab") as handle:         # an append that stopped inside a character
            handle.write(line[:line.index("다".encode("utf-8")) + 1])
        result = self.add("body number 2 " + "x" * 20, "test:torn")
        self.assertNotIn("could not keep", result.stderr)
        raw = path.read_bytes().split(b"\n")
        self.assertEqual(json.loads(raw[-2])["prev_body"].split()[2], "1")   # whole, on a line of its own
        self.assertEqual(raw[-1], b"")
        self.assertEqual(self.listed(rid), ["1", "0"])

    def test_appends_leave_no_empty_line_and_a_rotation_starts_clean(self):
        rid = self.written_id(self.add("body number 0 " + "x" * 60, "test:lines"))
        for n in (1, 2):
            self.add(f"body number {n} " + "x" * 60, "test:lines")
        data = (self.store / HISTORY_NAME).read_bytes()
        self.assertEqual(data.count(b"\n"), 2)
        self.assertNotIn(b"\n\n", data)
        self.assertTrue(data.endswith(b"\n") and data.startswith(b"{"))
        small = {"MEM_SOURCE_HISTORY_MAX_BYTES": str(len(data) + 10)}
        self.mem("add", "durable", "decision", "body number 3 " + "x" * 60, "--source", "test:lines",
                 env_extra=small)
        self.assertEqual(len(self.history_files()), 2)
        fresh = (self.store / HISTORY_NAME).read_bytes()
        self.assertTrue(fresh.startswith(b"{"))
        self.assertEqual(fresh.count(b"\n"), 1)
        self.assertEqual(self.listed(rid), ["2", "1", "0"])

    def test_the_append_reports_what_reached_the_disk(self):
        rid = self.written_id(self.add(FIRST, "test:append"))
        entry = {"v": 1, "id": rid, "prev_body": "kept body"}
        done = self.driver(f"print(mem._source_history_append({entry!r}))")
        self.assertEqual(done.stdout.strip(), "True", done.stderr)
        self.assertNotIn("could not keep", done.stderr)
        (line,) = self.history_lines()
        self.assertEqual(json.loads(line), entry)

    def test_an_append_without_the_lock_keeps_lines_mode_and_links_refused(self):
        rid = self.written_id(self.add(FIRST, "test:nolock"))
        unlocked = ("import contextlib\n"
                    "@contextlib.contextmanager\n"
                    "def busy(wait=0):\n"
                    "    yield False\n"
                    "mem._source_history_lock = busy\n")
        path = self.store / HISTORY_NAME
        path.write_bytes(b'{"id": "x", "prev_body": "\xea\xb0')         # a torn tail
        path.chmod(0o600)
        done = self.driver(unlocked + f"print(mem._source_history_append({{'id': {rid!r}, 'prev_body': 'b'}}))")
        self.assertEqual(done.stdout.strip(), "True", done.stderr)
        lines = path.read_bytes().split(b"\n")
        self.assertEqual(json.loads(lines[1]), {"id": rid, "prev_body": "b"})
        self.assertEqual((len(lines), lines[2]), (3, b""))
        self.assertEqual(path.stat().st_mode & 0o777, 0o600)
        target = self.root / "elsewhere.jsonl"
        target.write_bytes(b"")
        path.unlink()
        path.symlink_to(target)
        done = self.driver(unlocked + f"print(mem._source_history_append({{'id': {rid!r}, 'prev_body': 'c'}}))")
        self.assertEqual(done.stdout.strip(), "False")
        self.assertIn("could not keep", done.stderr)
        self.assertEqual(target.read_bytes(), b"")

    def test_history_lists_in_write_order_whatever_the_file_order(self):
        rid = self.written_id(self.add("body number 0 " + "x" * 20, "test:order"))
        for n in (1, 2, 3):
            self.add(f"body number {n} " + "x" * 20, "test:order")
        path = self.store / HISTORY_NAME
        lines = [line for line in path.read_bytes().split(b"\n") if line]
        path.write_bytes(b"\n".join([lines[2], lines[0], lines[1]]) + b"\n")
        self.assertEqual(self.listed(rid), ["2", "1", "0"])

    def test_an_entry_with_a_flag_for_a_counter_keeps_its_file_place(self):
        rid = self.written_id(self.add("body number 0 " + "x" * 20, "test:flag"))
        for n in (1, 2):
            self.add(f"body number {n} " + "x" * 20, "test:flag")
        path = self.store / HISTORY_NAME
        first, second = [json.loads(line) for line in path.read_bytes().split(b"\n") if line]
        odd = dict(first, prev_body="body number 9 x", write_counter=True)
        path.write_bytes(b"\n".join(json.dumps(entry, sort_keys=True, ensure_ascii=False).encode()
                                     for entry in (second, odd, first)) + b"\n")
        # the two dotted entries change places; the one whose counter is a flag stays in the middle
        self.assertEqual(self.listed(rid), ["1", "9", "0"])

    def test_whole_entries_an_older_writer_joined_are_each_listed(self):
        rid = self.written_id(self.add("body number 0 " + "x" * 20, "test:joined"))
        path = self.store / HISTORY_NAME

        def entry(body):
            return json.dumps({"v": 1, "id": rid, "scope": "project", "cwd_origin": self.project_key(),
                               "prev_body": body, "replaced_at": "2026-12-15T01:00:00", "source": "test:joined"},
                              sort_keys=True, ensure_ascii=False).encode("utf-8")
        torn = entry("body number 7 가나다")
        torn = torn[:torn.index("다".encode("utf-8")) + 1]
        cases = {"A+B": (entry("body number 1 x{") + entry("body number 2 y"), ["2", "1"]),
                 "frag+B": (torn + entry("body number 2 y"), ["2"]),
                 "A+frag": (entry("body number 1 x{") + torn, ["1"])}
        for name, (line, expected) in cases.items():
            with self.subTest(name):
                path.write_bytes(line + b"\n")
                self.assertEqual(self.listed(rid), expected)

    def test_a_whole_entry_followed_by_damage_on_its_line_is_listed(self):
        rid = self.written_id(self.add("body number 0 " + "x" * 20, "test:tail"))
        path = self.store / HISTORY_NAME
        entry = json.dumps({"v": 1, "id": rid, "scope": "project", "cwd_origin": self.project_key(),
                            "prev_body": "body number 1 x{", "replaced_at": "2026-12-15T01:00:00",
                            "source": "test:tail"}, sort_keys=True, ensure_ascii=False).encode("utf-8")
        for name, line in {"garbage": entry + b"garbage", "NULs": entry + b"\x00" * 40}.items():
            with self.subTest(name):
                path.write_bytes(line + b"\n")
                self.assertEqual(self.listed(rid), ["1"])

    def project_key(self):
        done = self.driver(f"from pathlib import Path\nprint(mem.project_key(Path({str(self.project)!r})))")
        return done.stdout.strip()

    # -- generations and the write order ------------------------------------

    def test_a_rotation_names_its_generation_after_the_newest_one_and_takes_no_used_name(self):
        """A rotation's stamp is one microsecond past the newest generation's when that is later than the
        local time, so a generation an older release named ahead of this clock is read before the new one. A
        writer without the lock whose name another writer took at the same moment moves one microsecond on
        instead of replacing that generation."""
        rid = self.written_id(self.add("body number 0 " + "x" * 20, "test:gen"))
        self.add("body number 1 " + "x" * 20, "test:gen")          # body 0 is kept in the active file

        def legacy(n):
            return json.dumps({"v": 1, "id": rid, "scope": "project", "cwd_origin": self.project_key(),
                               "prev_body": f"body number {n} x", "replaced_at": "2026-12-01T00:00:00",
                               "source": "test:gen"}, sort_keys=True, ensure_ascii=False)
        # an older release rotated when the clock read far later than now
        older = self.store / "source-history.20991231T235959000000.jsonl"
        older.write_text(legacy(9) + "\n")
        racer = legacy(8)
        code = ("import contextlib, os\n"
                "@contextlib.contextmanager\n"
                "def busy(wait=0):\n"
                "    yield False\n"
                "mem._source_history_lock = busy\n"
                "real_open = os.open\n"
                "def racing(path, flags, *args, **kwargs):\n"
                "    if (os.path.basename(path).startswith('source-history.2') and flags & os.O_EXCL\n"
                "            and not racing.taken):\n"
                "        racing.taken = os.path.basename(path)\n"
                f"        open(path, 'w').write({racer!r} + '\\n')    # another writer took this name\n"
                "    return real_open(path, flags, *args, **kwargs)\n"
                "racing.taken = None\n"
                "os.open = racing\n"
                "os.environ['MEM_SOURCE_HISTORY_MAX_BYTES'] = '1'\n"
                f"print(mem._source_history_append({json.loads(legacy(7))!r}))\n"
                "print(racing.taken)\n"
                "print(json.dumps([path.name for path in mem._source_history_files()]))\n")
        done = self.driver("import json\n" + code)
        self.assertEqual(done.stdout.splitlines()[0], "True", done.stderr)
        racer_name, ours = "source-history.20991231T235959000001.jsonl", "source-history.20991231T235959000002.jsonl"
        self.assertEqual(done.stdout.splitlines()[1], racer_name)          # the first name tried
        self.assertEqual(json.loads(done.stdout.splitlines()[2]), [older.name, racer_name, ours, HISTORY_NAME])
        self.assertEqual(json.loads(older.read_text())["prev_body"], "body number 9 x")
        self.assertEqual(json.loads((self.store / racer_name).read_text())["prev_body"],
                         "body number 8 x")                            # the other writer's generation is whole
        self.assertEqual(json.loads((self.store / ours).read_text())["prev_body"].split()[2], "0")
        self.assertEqual(self.listed(rid), ["7", "0", "8", "9"])

    def test_generations_are_read_in_name_order_and_a_rotation_follows_them_all(self):
        """Names order the generations (a name that is no stamp, as a test or a copy may leave, keeps its
        place in that order); a rotation takes a stamp after all of them. Past the last stamp a datetime holds
        nothing rotates and the entry is still kept."""
        entry = {"v": 1, "id": "r1", "prev_body": "kept body"}
        for case, names, rotates in (
                ("clock names", ("0000.", "20261216T030000000000.", "20261216T120000000000."), True),
                ("last stamp", ("99991231T235959999999.",), False)):
            with self.subTest(case):
                place = self.root / case.replace(" ", "-")
                place.mkdir()
                for middle in names:
                    (place / f"source-history.{middle}jsonl").write_text("")
                (place / HISTORY_NAME).write_text(json.dumps(entry) + "\n")
                done = self.driver("import json, os, pathlib\n"
                                   f"mem.SOURCE_HISTORY = pathlib.Path({str(place)!r}) / {HISTORY_NAME!r}\n"
                                   "os.environ['MEM_SOURCE_HISTORY_MAX_BYTES'] = '1'\n"
                                   "before = [path.name[15:-6] for path in mem._source_history_files()]\n"
                                   f"kept = mem._source_history_append({entry!r})\n"
                                   "after = [path.name[15:-6] for path in mem._source_history_files()]\n"
                                   "print(json.dumps([before, kept, after]))\n")
                before, kept, after = json.loads(done.stdout)
                self.assertEqual(before, [middle[:-1] for middle in names] + [""], done.stderr)
                self.assertIs(kept, True)
                if rotates:
                    self.assertEqual(after[:len(names)], before[:-1])
                    self.assertEqual(len(after), len(names) + 2)
                    self.assertRegex(after[-2], r"^\d{8}T\d{12}$")
                    self.assertGreater(after[-2], "20261216T120000000000")
                    self.assertEqual((place / f"source-history.{after[-2]}.jsonl").read_text(),
                                     json.dumps(entry) + "\n")
                else:
                    self.assertEqual(after, before)
                self.assertEqual((place / HISTORY_NAME).read_text().count("kept body"), 1 if rotates else 2)

    @staticmethod
    def copy_db(source, target):
        src, dst = sqlite3.connect(source), sqlite3.connect(target)
        try:
            src.backup(dst)
        finally:
            dst.close()
            src.close()

    def test_counters_used_again_after_the_database_went_back_keep_the_append_order(self):
        """Putting ``memory.db`` back to an older copy hands its counters out again, so they prove no order:
        that replica's entries are listed in the order they were appended and ``--restore 1`` brings back
        the body replaced last."""
        rid = self.written_id(self.add("body number 0 " + "x" * 20, "test:back"))
        for n in (1, 2, 3):
            self.add(f"body number {n} " + "x" * 20, "test:back")
        backup = self.root / "backup.db"
        self.copy_db(self.store / "memory.db", backup)
        for n in (4, 5, 6):
            self.add(f"body number {n} " + "x" * 20, "test:back")
        self.copy_db(backup, self.store / "memory.db")
        for n in (7, 8):
            self.add(f"body number {n} " + "x" * 20, "test:back")
        counters = [json.loads(line)["write_counter"] for line in self.history_lines()]
        self.assertLess(len(set(counters)), len(counters))            # the counters were used again
        self.assertEqual(self.listed(rid), ["7", "3", "5", "4", "3", "2", "1", "0"])
        self.mem("history", rid, "--restore", "1")
        self.assertEqual(self.row(rid)[0].split()[2], "7")

    def test_history_stays_out_of_the_dump(self):
        rid = self.written_id(self.add(FIRST, "test:dump"))
        self.add(SECOND, "test:dump")
        self.mem("sync")
        dump = self.store / "dump.jsonl"
        if dump.exists():
            self.assertNotIn(FIRST, dump.read_text())
        self.assertTrue(self.history_lines())
        self.assertEqual(self.row(rid)[0], SECOND)


if __name__ == "__main__":
    unittest.main()
