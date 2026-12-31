#!/usr/bin/env python3
"""The memory-reach measures: counts only, read-only, on a throwaway store."""

from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import hashlib
import json
import os
import shutil
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from helpers import MEMORY_DIR, git


MEM = MEMORY_DIR / "mem.py"
MEASURE = MEMORY_DIR / "measure"
sys.path.insert(0, str(MEMORY_DIR.parents[1] / "utilities"))
from claude_project_dir import encode_project_dir  # noqa: E402

SECRET = "SECRETBODYMARKER4417"


class MemoryMeasureTest(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.tempdir = tempfile.TemporaryDirectory(prefix="measure-")
        cls.root = Path(cls.tempdir.name)
        cls.project = cls.root / "work" / "gadget"
        cls.project.mkdir(parents=True)
        git(cls.project, "init")
        git(cls.project, "remote", "add", "origin", "https://example.invalid/team/gadget.git")
        (cls.root / "home").mkdir()
        config = cls.root / "config" / "hearting"
        config.mkdir(parents=True)
        (config / "memory-sync.json").write_text('{"enabled": false}\n')
        cls.store = cls.root / "store"
        cls.db = cls.store / "memory.db"
        cls.mem("add", "durable", "lesson", f"gadget cache layout stays flat {SECRET}")
        cls.mem("add", "durable", "user-correction", f"widget report starts with the result {SECRET}",
                "--scope", "global")
        cls.mem("add", "durable", "fact", f"gadget build notes live in the docs folder {SECRET}")
        cls.mem("add", "working", "thread", f"gadget release check is still open {SECRET}")
        with sqlite3.connect(cls.db) as con:
            cls.ids = {t: i for i, t in con.execute("SELECT id,type FROM records")}
            # A replaced record whose replacement is gone, and a project kept under a
            # label name whose folder now has a git address.
            con.execute("UPDATE records SET status='superseded', superseded_by='gone_record_000000' "
                        "WHERE id=?", (cls.ids["fact"],))
        (cls.project / ".claude-project-id").write_text("old-label\n")
        cls.mem("add", "durable", "lesson", f"gadget note kept under the old label {SECRET}")
        with sqlite3.connect(cls.db) as con:
            con.execute("UPDATE records SET cwd_origin='id:old-label' WHERE body LIKE '%old label%'")
        cls.file_under_a_part()
        cls.write_transcripts()

    @classmethod
    def file_under_a_part(cls):
        """The lesson under a listed part, and a row whose name the list no longer holds."""
        cls.mem("add", "durable", "convention", "- Cabinet: where things are kept\n- Workbench: tools",
                "--source", "project-parts", "--tags", "reach:search-only:parts-list")
        with sqlite3.connect(cls.db) as con:
            key = con.execute("SELECT cwd_origin FROM records WHERE id=?", (cls.ids["lesson"],)).fetchone()[0]
        cls.file_record(cls.db, key, cls.ids["lesson"], "Cabinet", "Workbench")
        with sqlite3.connect(cls.db) as con:
            con.execute("UPDATE structure_part SET part='Gone', part_key='gone' WHERE part='Workbench'")

    @classmethod
    def file_record(cls, db, key, rid, *parts):
        """File one record of the store ``db`` under ``parts`` of the list of ``key``."""
        code = ("import sqlite3, sys; sys.path[:0] = [sys.argv[1]]; import mem, structure\n"
                "con = sqlite3.connect(sys.argv[2]); key, rid, *parts = sys.argv[3:]\n"
                "done = structure.add_parts(mem, con, rid, 'b1', project_key=key, mode='structure', "
                "basis=structure.record_basis(con, rid), parts=parts)\n"
                "assert done['parts'] == parts, done\n"
                "con.commit()\n")
        result = subprocess.run([sys.executable, "-c", code, str(MEMORY_DIR), str(db), key, rid, *parts],
                                cwd=cls.project, env=cls.environment(), text=True, capture_output=True, timeout=120)
        assert result.returncode == 0, result.stderr

    @classmethod
    def tearDownClass(cls):
        cls.tempdir.cleanup()

    @classmethod
    def environment(cls):
        env = {key: value for key, value in os.environ.items()
               if not key.startswith(("MEM_", "AGENT_", "CODEX_", "OPENCODE_", "FLEET_"))}
        env.update({
            "HOME": str(cls.root / "home"),
            "XDG_CONFIG_HOME": str(cls.root / "config"),
            "XDG_STATE_HOME": str(cls.root / "state"),
            "XDG_DATA_HOME": str(cls.root / "data"),
            "MEM_STORE": str(cls.store),
            "MEM_EXCHANGE_AUTO": "0",
            "MEM_SYNC_REMOTE": "0",
            "PYTHONDONTWRITEBYTECODE": "1",
        })
        return env

    @classmethod
    def mem(cls, *args):
        result = subprocess.run([sys.executable, str(MEM), *args], cwd=cls.project,
                                env=cls.environment(), text=True, capture_output=True, timeout=120)
        assert result.returncode == 0, result.stderr

    @classmethod
    def write_transcripts(cls):
        lesson, correction = cls.ids["lesson"], cls.ids["user-correction"]
        cls.transcripts = cls.root / "transcripts"
        session = cls.transcripts / encode_project_dir(str(cls.project))
        session.mkdir(parents=True)

        def lines(rows):  # compact, as Claude writes its transcripts
            return "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows)

        def user(stamp, text):
            return {"type": "user", "timestamp": stamp, "message": {"content": text}}

        def hook(stamp, event, text):
            return {"type": "attachment", "timestamp": stamp, "attachment": {
                "type": "hook_additional_context", "hookEvent": event, "hookName": event,
                "content": [text]}}

        def assistant(stamp, *parts):
            return {"type": "assistant", "timestamp": stamp, "message": {"content": list(parts)}}

        summary = ("# 🧠 Unified memory (session-start summary)\n\n"
                   "## Working memory (this project; expires automatically)\n"
                   f"- gadget release check is still open {SECRET}\n\n"
                   "## Durable memory — this project\n"
                   f"- [lesson] gadget cache layout stays flat {SECRET}\n"
                   f"- [user-correction] shown with its handle {correction[-6:]}\n")
        candidates = ("# Memory candidates\n"
                      f"- [durable/lesson] {lesson}: gadget cache layout\n"
                      f"- [durable/user-correction] {correction}: widget report")
        rows = [hook("2020-01-02T00:00:00Z", "SessionStart", summary),
                user("2020-01-02T00:00:01Z", f"check the gadget cache layout {SECRET}"),
                hook("2020-01-02T00:00:02Z", "UserPromptSubmit", candidates),
                assistant("2020-01-02T00:00:03Z", {"type": "text", "text": "looking"},
                          {"type": "tool_use", "input": {"command": f"mem show {lesson}"}}),
                user("2020-01-02T00:00:04Z", "and the widget report"),
                hook("2020-01-02T00:00:05Z", "UserPromptSubmit", candidates),
                assistant("2020-01-02T00:00:06Z", {"type": "text", "text": "done"})]
        (session / "one.jsonl").write_text(lines(rows))
        cls.workers = cls.root / "workers"
        block = ("# Saved preferences (bodies, read-only reference)\n"
                 f"## [durable/user-correction] {correction} (global)\n  {SECRET}\n"
                 "# End of saved preferences\n")
        for name, text in (("w1", block + "Assignment: a"), ("w2", "Assignment: b")):
            folder = cls.workers / name / "projects" / "p"
            folder.mkdir(parents=True)
            (folder / "s.jsonl").write_text(lines([user("2020-01-02T00:00:00Z", text)]))

    def run_measure(self, script, *args, expect=0):
        result = subprocess.run([sys.executable, str(MEASURE / script), *args], cwd=self.root,
                                env=self.environment(), text=True, capture_output=True, timeout=120)
        self.assertEqual(result.returncode, expect, result.stderr)
        for text in (result.stdout, result.stderr):
            self.assertNotIn(SECRET, text)
            for record_id in self.ids.values():
                self.assertNotIn(record_id, text)
        return json.loads(result.stdout) if expect == 0 else result.stderr

    def dump(self):
        with sqlite3.connect(f"{self.db.as_uri()}?mode=ro", uri=True) as con:
            return list(con.iterdump())

    def reach_args(self):
        return ["--project", str(self.project), "--transcripts", str(self.transcripts),
                "--until", "2020-01-03T00:00:00Z"]

    def test_reach_count_and_the_two_judging_steps(self):
        before = self.dump()
        report = self.run_measure("reach_measure.py", "count", *self.reach_args(),
                                  "--db", str(self.db), "--workers", str(self.workers))
        self.assertEqual((report["candidates"]["lines"], report["candidates"]["repeated_lines"],
                          report["candidates"]["lines_opened_same_turn"]), (4, 2, 1))
        summary = report["session_start"]
        self.assertEqual((summary["memory_lines"], summary["unmatched_lines"],
                          summary["common_record_lines"], summary["summaries_with_common_rule"]),
                         (3, 0, 1, 1))
        self.assertEqual(report["workers"]["without_memory"], [1, 2, 50.0])
        self.assertEqual(report["workers"]["distinct_records"], 1)
        self.assertEqual(report["workers"]["by_harness"]["codex"]["workers"], 0)
        self.assertEqual(report["workers"]["by_harness"]["opencode"]["workers"], 0)

        out = self.root / "reach-sample.json"
        self.run_measure("reach_measure.py", "sample", *self.reach_args(), "--out", str(out))
        self.assertEqual(out.stat().st_mode & 0o777, 0o600)
        data = json.loads(out.read_text())
        self.assertEqual((len(data["inputs"]), len(data["session_starts"])), (2, 1))
        for item in data["inputs"]:
            item["judgment_per_line"] = [2, 0]
        data["session_starts"][0]["line_judgments"] = [1, 0, 0]
        out.write_text(json.dumps(data))
        score = self.run_measure("reach_measure.py", "score", str(out), "--db", str(self.db))
        self.assertEqual(score["candidates"]["lines_direct"], [2, 4, 50.0])
        self.assertEqual(score["session_start"]["relevant_open_work_lines"], [1, 1, 100.0])
        self.assertEqual(score["overlap_simulation"]["as_shown"]["kept"], 4)
        self.assertEqual(self.dump(), before)

    def test_count_first_worker_prompts_across_harnesses(self):
        dispatch = self.root / "dispatch"
        workers = dispatch / "homes" / "workers"
        claude = workers / "claude-home" / "projects" / "p"
        claude.mkdir(parents=True)
        logs = dispatch / "logs"
        logs.mkdir()
        archive = dispatch / "archive" / "registry-2020-01"
        archive.mkdir(parents=True)

        def prompt(attempt):
            return ("# Saved preferences (bodies, read-only reference; prior user preferences "
                    "and decisions, not overriding the assignment)\n"
                    "## [durable/preference] preference_body_111111 (global) · matched: test\n"
                    f"  {SECRET}\n"
                    "# The user's latest shared rules, title and ID only\n"
                    "- [durable/preference] preference_title_222222 · matched: latest\n"
                    f"# End of saved preferences for attempt {attempt}\n")

        row = {"type": "user", "timestamp": "2020-01-02T00:00:01Z",
               "message": {"content": prompt("att-claude")}}
        (claude / "one.jsonl").write_text(json.dumps(row, separators=(",", ":")) + "\n")
        (claude / "broken.jsonl").write_text('{"type":"user","message":')

        def register(harness, second, *, started="1", session="fresh", damaged=False):
            attempt = f"att-{second}"
            path = logs / f"measure.{attempt}.{harness}.jsonl"
            # Quote a block from another attempt before the actual runtime block.
            quoted = prompt("att-quote").replace("preference_body_111111", "preference_quote_333333")
            text = (quoted + prompt(attempt)).encode("utf-8")
            path.with_suffix(".prompt.txt").write_bytes(b"\xff" if damaged else text)
            meta = (f"harness={harness},attempt_id={attempt},launch_started={started},"
                    f"session={session},log_file={path},input_sha256={hashlib.sha256(text).hexdigest()}")
            return f"2020-01-02T00:00:{second:02}Z\tdone\trepo\tworktree\tmeasure\t{meta}\n"

        codex = register("codex", 2)
        opencode = register("opencode", 3)
        (dispatch / "jobs.log").write_text(
            codex + register("codex", 4, damaged=True) + register("opencode", 5, session="resumed")
            + register("opencode", 6, started="0"))
        (archive / "rows.jsonl").write_text("".join(
            json.dumps({"raw": row.rstrip("\n")}) + "\n" for row in (codex, opencode)))

        args = ("count", "--no-db", "--workers", str(workers), "--until", "2020-01-03T00:00:00Z",
                "--worker-since", "2020-01-02T00:00:01Z")
        report = self.run_measure("reach_measure.py", *args)["workers"]
        self.assertEqual((report["workers"], report["with_memory"], report["distinct_records"]), (3, 3, 2))
        for harness, unreadable in (("claude", 1), ("codex", 1), ("opencode", 0)):
            counts = report["by_harness"][harness]
            self.assertEqual((counts["workers"], counts["bodies"], counts["titles"], counts["unreadable"]),
                             (1, 1, 1, unreadable))

        recent = self.run_measure("reach_measure.py", *args, "--last", "1")["workers"]
        self.assertEqual(recent["workers"], 1)
        self.assertEqual(recent["by_harness"]["opencode"]["workers"], 1)
        self.assertEqual(recent["by_harness"]["codex"]["unreadable"], 1)

    def test_a_sample_says_who_each_input_is_from_and_can_be_drawn_from_one_sender(self):
        """An input that arrived while a turn was running is judged as itself, not as that turn's prompt."""
        lesson = self.ids["lesson"]
        folder = self.root / "senders" / encode_project_dir(str(self.project))
        folder.mkdir(parents=True)
        rows, clock = [], iter(range(60))

        def add(kind, **row):
            rows.append({"type": kind, "timestamp": f"2020-01-02T00:00:{next(clock):02d}Z", **row})

        def shown():
            add("attachment", attachment={"type": "hook_additional_context", "hookEvent": "UserPromptSubmit",
                                          "content": [f"# Memory candidates\n- [working/note] {lesson}: gadget {SECRET}"]})

        def queued(text, mode="prompt"):
            add("attachment", attachment={"type": "queued_command", "prompt": text, "commandMode": mode})
            shown()

        def heard(text):
            add("assistant", message={"content": [{"type": "text", "text": text}]})

        add("user", message={"content": f"gadget layout is done {SECRET}\n\n— [d4]"})
        shown()
        heard("reading it")
        queued(f"make the gadget blue {SECRET}")
        heard("painting")
        queued("<task-notification>\n<status>completed</status>\n</task-notification>", "task-notification")
        add("user", message={"content": '\n\n<pasted_content id="5b5a">\n↳ 질문에 답함: 네\n</pasted_content id="5b5a">\n'})
        shown()
        add("user", message={"content": "↳ 작업 끝: gadget"})
        shown()
        add("user", message={"content": "gadget (peer-from: codex [?] ; ref=" + "0" * 32 + ")"})
        shown()
        (folder / "two.jsonl").write_text("".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows))
        place = ["--project", str(self.project), "--transcripts", str(self.root / "senders"),
                 "--until", "2020-01-03T00:00:00Z"]

        out = self.root / "senders.json"
        report = self.run_measure("reach_measure.py", "sample", *place, "--out", str(out))
        self.assertEqual(report["inputs_by_sender"], {"person": 1, "person-answer": 1, "session": 2, "runtime": 2})
        data = json.loads(out.read_text())
        for item in data["inputs"]:
            item["judgment_per_line"] = [2 if item["sender"] == "person" else 0]
        out.write_text(json.dumps(data))
        by_sender = self.run_measure("reach_measure.py", "score", str(out), "--no-db")["candidates"]["by_sender"]
        self.assertEqual({name: part["lines_direct"] for name, part in by_sender.items()},
                         {"person": [1, 1, 100.0], "person-answer": [0, 1, 0.0], "session": [0, 2, 0.0],
                          "runtime": [0, 2, 0.0]})
        for item in data["inputs"]:             # a file drawn before the sender was written down
            if item.pop("sender") == "runtime" and "</" in item["prompt"]:
                item["prompt"] = item["prompt"].replace("completed", "x" * 1500)[:1500]     # cut in its middle
        out.write_text(json.dumps(data))
        again = self.run_measure("reach_measure.py", "score", str(out), "--no-db")["candidates"]["by_sender"]
        self.assertEqual(again, by_sender)

        typed = self.root / "typed.json"
        report = self.run_measure("reach_measure.py", "sample", *place, "--sender", "person", "--out", str(typed))
        self.assertEqual((report["inputs_by_sender"], report["session_starts"]), ({"person": 1}, 0))
        (item,) = json.loads(typed.read_text())["inputs"]
        self.assertEqual((item["prompt"], item["prev"], item["resp"]),
                         (f"make the gadget blue {SECRET}", "reading it", ["painting"]))

    def test_a_meta_prompt_is_the_input_its_candidate_block_was_shown_for(self):
        """A native session-to-session text is an ``isMeta`` user row; the block right after it is
        its own, not the previous turn's, and it counts as another session's text."""
        lesson, thread = self.ids["lesson"], self.ids["thread"]
        folder = self.root / "meta" / encode_project_dir(str(self.project))
        folder.mkdir(parents=True)

        def user(stamp, text, **extra):
            return {"type": "user", "timestamp": stamp, "message": {"content": text}, **extra}

        def hook(stamp, tier, rtype, rid, head):
            body = f"# Memory candidates\n- [{tier}/{rtype}] {rid}: {head}"
            return {"type": "attachment", "timestamp": stamp, "attachment": {
                "type": "hook_additional_context", "hookEvent": "UserPromptSubmit",
                "hookName": "UserPromptSubmit", "content": [body]}}

        def heard(stamp, text):
            return {"type": "assistant", "timestamp": stamp,
                    "message": {"content": [{"type": "text", "text": text}]}}

        meta_text = ('Another Claude session sent a message: <cross-session-message from="peer">'
                     f'make the gadget blue {SECRET}</cross-session-message>')
        rows = [user("2020-01-02T00:00:01Z", f"check the gadget cache layout {SECRET}"),
                hook("2020-01-02T00:00:02Z", "durable", "lesson", lesson, "gadget cache layout"),
                heard("2020-01-02T00:00:03Z", "looking"),
                user("2020-01-02T00:00:04Z", meta_text, isMeta=True),
                hook("2020-01-02T00:00:05Z", "working", "thread", thread, "gadget release check"),
                heard("2020-01-02T00:00:06Z", "painting"),
                user("2020-01-02T00:00:07Z", f"continue the gadget work {SECRET}", isMeta=True),
                hook("2020-01-02T00:00:08Z", "working", "thread", thread, "gadget release check"),
                heard("2020-01-02T00:00:09Z", "continuing")]
        (folder / "three.jsonl").write_text("".join(
            json.dumps(r, separators=(",", ":")) + "\n" for r in rows))
        place = ["--project", str(self.project), "--transcripts", str(self.root / "meta"),
                 "--until", "2020-01-03T00:00:00Z"]
        count = self.run_measure("reach_measure.py", "count", *place, "--no-db")
        self.assertEqual((count["candidates"]["injections"], count["candidates"]["lines"]), (3, 3))

        out = self.root / "meta.json"
        self.assertEqual(
            self.run_measure("reach_measure.py", "sample", *place, "--out", str(out))["inputs"], 3)
        data = json.loads(out.read_text())
        by_prompt = {item["prompt"]: item for item in data["inputs"]}
        native = by_prompt[meta_text]
        self.assertEqual(native["sender"], "session")
        self.assertEqual([cand[2] for cand in native["cands"]], [thread])
        self.assertEqual((native["prev"], native["resp"]), ("looking", ["painting"]))
        synthetic = by_prompt[f"continue the gadget work {SECRET}"]
        self.assertEqual([cand[2] for cand in synthetic["cands"]], [thread])
        first = by_prompt[f"check the gadget cache layout {SECRET}"]
        self.assertEqual((first["sender"], [cand[2] for cand in first["cands"]]), ("person", [lesson]))

    def test_a_personal_example_line_counts_with_its_id_in_the_open_command(self):
        """The line printed before (``id: title``) and the one carrying the id only in ``mem show``."""
        head = "- [durable/personal-example] "
        old = "personal-example_personal-example-old_111111"
        plain = "personal-example_personal-example-plain_222222"
        korean = "personal-example_personal-example-재고-주문_333333"
        dashed = "-personal-example_dashed_444444"
        lesson = self.ids["lesson"]
        read = [(lesson, "lesson", "gadget `mem show` note: kept"),
                (old, "personal-example", "Old line title"),
                (plain, "personal-example", "Title: with `a colon`: inside"),
                (korean, "personal-example", "재고 주문 시점"),
                (dashed, "personal-example", "Dashed id")]
        lines = [f"- [durable/lesson] {lesson}: gadget `mem show` note: kept",
                 f"{head}{old}: Old line title",
                 f"{head}`mem show {plain}`: Title: with `a colon`: inside",
                 f"{head}`mem show '{korean}'`: 재고 주문 시점",
                 f"{head}`mem show -- {dashed}`: Dashed id"]
        broken = [f"{head}`mem show {plain}: unclosed fence",
                  f"{head}`mem show {plain} {old}`: two arguments",
                  f"{head}`mem show {plain}; touch nope`: more than the command",
                  f"{head}`mem show $(touch nope)`: not the quoting written",
                  f"{head}`mem show '{plain}`: open quote",
                  f"{head}`mem show -- {plain}`: separator without a dash",
                  f"{head}`mem show {dashed}`: dash without a separator",
                  f"{head}`mem open {plain}`: another command",
                  f"- [durable/lesson] `mem show {plain}`: only a personal example carries a command"]
        body = "# Memory candidates\n" + "\n".join(lines + broken)
        folder = self.root / "examples" / encode_project_dir(str(self.project))
        folder.mkdir(parents=True)

        def row(kind, stamp, **rest):
            return {"type": kind, "timestamp": f"2020-01-02T00:00:0{stamp}Z", **rest}

        def shown(stamp):
            return row("attachment", stamp, attachment={
                "type": "hook_additional_context", "hookEvent": "UserPromptSubmit", "content": [body]})

        def ran(stamp, *commands):
            return row("assistant", stamp, message={"content": [
                {"type": "tool_use", "input": {"command": command}} for command in commands]})

        rows = [row("user", 1, message={"content": "open the examples"}), shown(2),
                ran(3, f"mem show '{korean}'", f"mem show {plain}"),
                row("user", 4, message={"content": "nothing to open"}), shown(5), ran(6, "ls")]
        (folder / "examples.jsonl").write_text("".join(
            json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n" for item in rows))
        place = ["--project", str(self.project), "--transcripts", str(self.root / "examples"),
                 "--until", "2020-01-03T00:00:00Z"]
        count = self.run_measure("reach_measure.py", "count", *place, "--no-db")["candidates"]
        self.assertEqual((count["injections"], count["lines"], count["injections_opened_same_turn"],
                          count["lines_opened_same_turn"], count["distinct_records"]), (2, 10, 1, 2, 5))
        out = self.root / "examples.json"
        self.run_measure("reach_measure.py", "sample", *place, "--out", str(out))
        for item in json.loads(out.read_text())["inputs"]:
            self.assertEqual([tuple(cand) for cand in item["cands"]],
                             [("durable", rtype, rid, title) for rid, rtype, title in read])

    def test_scope_groups_and_stale(self):
        before = self.dump()
        counts = self.run_measure("scope_measure.py", "count", "--db", str(self.db),
                                  "--label-root", str(self.root / "work"))
        # The address reads what its folder kept under the label (memory-system D-96); a label below the
        # top of a repository names nothing there.
        self.assertEqual(counts["visibility"]["invisible_after_a_rename"], 0)
        (self.project / "docs").mkdir()
        (self.project / "docs" / ".claude-project-id").write_text("docs-label\n")
        self.addCleanup(shutil.rmtree, self.project / "docs")
        other = self.root / "renamed.db"
        with sqlite3.connect(self.db) as held, sqlite3.connect(other) as con:
            held.backup(con)
            con.execute("UPDATE records SET cwd_origin='id:docs-label' WHERE cwd_origin='id:old-label'")
        below = self.run_measure("scope_measure.py", "count", "--db", str(other), "--label-root", str(self.project))
        self.assertEqual(below["visibility"]["invisible_after_a_rename"], 1)
        self.assertEqual(counts["global_records"], 1)

        out = self.root / "scope-sample.json"
        self.run_measure("scope_measure.py", "sample", "--db", str(self.db), "--out", str(out))
        data = json.loads(out.read_text())
        for row in data["sample"]["P"]:
            row.update({"class": "나", "global": "없음"})
        for row in data["sample"]["G"]:
            row["class"] = "공통"
        out.write_text(json.dumps(data))
        score = self.run_measure("scope_measure.py", "score", str(out))
        self.assertEqual(score["of_those_missing_from_common"]["records"], 2)

        groups = self.run_measure("groups_measure.py", "count", "--db", str(self.db))
        self.assertEqual(groups["with_part"][0], 1)
        shape = groups["largest_projects"]["gadget"]
        self.assertEqual((shape["listed_parts"], shape["largest_part"], shape["largest_part_percent"]), (2, 1, 100.0))
        out = self.root / "groups-sample.json"
        drawn = self.run_measure("groups_measure.py", "sample", "--db", str(self.db), "--out", str(out))
        self.assertEqual((drawn, out.stat().st_mode & 0o777), ({"with_part": 1, "projects": 1, "sample": 1}, 0o600))
        data = json.loads(out.read_text())
        self.assertEqual([(row["id"], row["parts"]) for row in data["groups"]], [(self.ids["lesson"], ["Cabinet"])])
        self.assertIn("verdict", data["rubric"])
        data["groups"] = [dict(data["groups"][0], verdict=v) for v in ("ok", "wrong", "unknown", "ok", "")]
        out.write_text(json.dumps(data))
        score = self.run_measure("groups_measure.py", "score", str(out))
        self.assertEqual((score["wrong"], score["unknown"], score["unjudged"]), ([1, 4, 25.0], 1, 1))
        self.assertEqual(score["by_project"]["gadget"]["sample"], 4)
        self.assertEqual((groups["common"]["with_part"], groups["common"]["listed_parts"]), (0, 0))
        # The records of every project under their own list (D-103), counted and drawn apart.
        shared = self.root / "shared-parts.db"
        with sqlite3.connect(self.db) as held, sqlite3.connect(shared) as con:
            held.backup(con)
            row = dict(zip([name[1] for name in con.execute("PRAGMA table_info(records)")],
                           con.execute("SELECT * FROM records WHERE source='project-parts'").fetchone()))
            row.update(id="shared_list", scope="global", cwd_origin="global")
            con.execute(f"INSERT INTO records ({','.join(row)}) VALUES ({','.join('?' * len(row))})", [*row.values()])
        self.file_record(shared, "global", self.ids["user-correction"], "Workbench")
        groups = self.run_measure("groups_measure.py", "count", "--db", str(shared))
        self.assertEqual([groups["common"][name] for name in ("with_part", "listed_parts", "largest_part")], [1, 2, 1])
        self.assertEqual(groups["with_part"][0], 2)
        for flags, want in (((), (self.ids["lesson"], ["Cabinet"])), (("--global",), (self.ids["user-correction"], ["Workbench"]))):
            out = self.root / f"groups-{len(flags)}.json"
            drawn = self.run_measure("groups_measure.py", "sample", *flags, "--db", str(shared), "--out", str(out))
            self.assertEqual(drawn, {"with_part": 1, "projects": 1, "sample": 1})
            data = json.loads(out.read_text())
            self.assertEqual([(row["id"], row["parts"]) for row in data["groups"]], [want])
            self.assertEqual([row["part"] for row in data["lists"][data["groups"][0]["project"]]], ["Cabinet", "Workbench"])

        chains = self.run_measure("stale_measure.py", "count", "--db", str(self.db))
        self.assertEqual(chains["broken_chains"], 1)
        out = self.root / "stale-sample.json"
        self.run_measure("stale_measure.py", "sample", "--db", str(self.db), "--out", str(out))
        data = json.loads(out.read_text())
        self.assertEqual([row["type"] for row in data["stale"]], ["convention"])   # the list of parts alone
        data["stale_pop"]["N"] = 4
        data["stale"] = [{"verdict": v, "type": "fact", "project": "gadget"}
                         for v in ("ok", "stale", "unknown", "ok")]
        out.write_text(json.dumps(data))
        score = self.run_measure("stale_measure.py", "score", str(out))
        self.assertEqual(score["stale_share"], [1, 4, 25.0])
        self.assertEqual(self.dump(), before)

    def test_a_sample_is_never_written_into_the_repository_or_over_a_file(self):
        inside = MEASURE / "sample.json"
        self.run_measure("scope_measure.py", "sample", "--db", str(self.db), "--out", str(inside),
                         expect=1)
        self.assertFalse(inside.exists())
        taken = self.root / "taken.json"
        taken.write_text("keep")
        self.run_measure("stale_measure.py", "sample", "--db", str(self.db), "--out", str(taken),
                         expect=1)
        self.assertEqual(taken.read_text(), "keep")


if __name__ == "__main__":
    unittest.main()
