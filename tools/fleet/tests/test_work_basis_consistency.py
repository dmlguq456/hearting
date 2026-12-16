"""The work basis reads the same way everywhere: one committed store state, one kept-input judgement for the
panel, ``status --memory`` and the resume assembly, earlier bodies in write order, a damaged history line
costing only itself. Each test names the review finding it fixes: R1-R6 of the panel's second review, and the
implementation reviews of that fix (history generations, a WAL shorter than its header, damage after a whole
entry).

Synthetic store, registry and prompts only. Only behaviour the reviewed head already had is used, so this
module run against that head fails on each finding."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import hashlib
import importlib.util
import json
import shutil
import sqlite3
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from test_work_basis import Fixture, FIRST, LAST, THIRD, ROUTE, mem, work_basis, WB  # noqa: E402

ROOT = HERE.parents[2]
_spec = importlib.util.spec_from_file_location("work_basis_consistency_supervisor",
                                               ROOT / "utilities" / "workflow-supervisor.py")
wso = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = wso
_spec.loader.exec_module(wso)

FIXTURES = HERE / "fixtures" / "work_basis"
LABELS = ["unit:qa/code-review", "field:code"]
UNREADABLE = "기억을 읽지 못해"
LONG = ("표를 만들 때에는 날짜 열을 마지막 열에 두고, 각 행의 고유값과 수량은 처음 받은 그대로 유지하며, "
        "합계 행은 맨 아래에 두고 단위는 머리글과 각주 양쪽에 적어 둔다. ") * 9 + "마지막낱말"

# A writer in its own process holds one connection open and answers one command per line, so a hook in this
# process can make it commit or checkpoint at an exact moment without this process holding the store open.
_WRITER = r'''
import json, sqlite3, sys
con = sqlite3.connect(sys.argv[1], isolation_level=None, timeout=10)
print("ready", flush=True)
for line in sys.stdin:
    command = json.loads(line)
    if command["op"] == "close":
        con.close()
        print(json.dumps({"rows": []}), flush=True)
        break
    try:
        print(json.dumps({"rows": con.execute(command["sql"], command.get("args", [])).fetchall()}), flush=True)
    except Exception as exc:
        print(json.dumps({"error": repr(exc)}), flush=True)
'''


class Writer:
    def __init__(self, db):
        self.proc = subprocess.Popen([sys.executable, "-c", _WRITER, str(db)], stdin=subprocess.PIPE,
                                     stdout=subprocess.PIPE, text=True)
        assert self.proc.stdout.readline().strip() == "ready"
        self.open = True

    def _ask(self, command):
        self.proc.stdin.write(json.dumps(command) + "\n")
        self.proc.stdin.flush()
        answer = json.loads(self.proc.stdout.readline())
        if "error" in answer:
            raise AssertionError(answer["error"])
        return answer["rows"]

    def sql(self, statement, *args):
        return self._ask({"op": "sql", "sql": statement, "args": list(args)})

    def checkpoint(self):
        return self.sql("PRAGMA wal_checkpoint(TRUNCATE)")

    def close(self):
        if self.open:
            self.open = False
            self._ask({"op": "close"})
            self.proc.stdin.close()
            self.proc.stdout.close()
            self.proc.wait(timeout=30)


def resumed_turn(block):
    return f"Dispatch metadata:\n- x\n\n{block}\n\nRequest for this turn:\ngo\n"


def add_record(fixture, body, source, topic="field:code"):
    """A project preference written through the real CLI, keyed by ``source``."""
    return fixture.mem_run("add", "durable", "preference", body, "--scope", "project", "--topic", topic,
                           "--source", source).rsplit("→ ", 1)[1].split()[0]


def migration_clones():
    return sorted(Path(tempfile.gettempdir()).glob("hearting-migration-ro-*"))


class Base(Fixture):
    def writer(self):
        writer = Writer(self.store / "memory.db")
        self.addCleanup(writer.close)
        self.__dict__.setdefault("writers", []).append(writer)
        return writer

    def close_writers(self):
        for writer in self.__dict__.pop("writers", []):
            writer.close()

    def drawn(self, data):
        """The page one ``collect`` answer draws, so a hooked read is the one compared."""
        return "\n".join("".join(text for text, _key in row).rstrip() for row in work_basis.rows(data, 200))

    def copy_hook(self, after):
        """Wrap the store's file copy; ``after(n)`` runs right after the n-th copy of the database file."""
        copyfile, db, seen = shutil.copyfile, self.store / "memory.db", {"copies": 0}

        def hooked(src, dst, *args, **kwargs):
            answer = copyfile(src, dst, *args, **kwargs)
            if Path(src) == db:
                seen["copies"] += 1
                after(seen["copies"])
            return answer
        return mock.patch.object(mem.shutil, "copyfile", hooked)

    def state_of(self, rid):
        data = self.collect()
        return dict(data["records"]).get(rid, {}).get("state"), data["readable"]


class CommittedStateTest(Base):
    def test_a_checkpoint_between_the_copies_never_brings_back_an_older_state(self):
        """R1 (dev 🔴1): a checkpoint between the database and WAL copies returned a committed expiry as active."""
        for nth in (1, 2):
            with self.subTest(nth=nth):
                if nth > 1:
                    self.setUp()        # a fresh store for each place of the checkpoint
                rid = self.prefer(FIRST)
                self.attempt("att-a", self.prompt_text("att-a"))
                writer = self.writer()
                writer.checkpoint()
                writer.sql("UPDATE records SET expires='2000-01-01' WHERE id=?", rid)   # only in the WAL
                wal = self.store / "memory.db-wal"
                fired = []

                def after(copies, nth=nth, writer=writer, fired=fired, wal=wal):
                    if copies == nth and not fired:
                        fired.append(wal.stat().st_size)
                        self.assertEqual(writer.checkpoint(), [[0, 0, 0]])
                with self.copy_hook(after):
                    overlapped = self.state_of(rid)
                self.assertEqual(len(fired), 1)
                self.assertGreater(fired[0], 0)
                self.assertEqual(overlapped, ("expired", True))
                self.assertEqual(self.state_of(rid), ("expired", True))
                self.assertEqual(migration_clones(), [])

    def test_a_wal_removed_during_the_copy_is_read_again(self):
        """R1 (dev 🔴1): the last writer closing between the copies removed the WAL the read was about to copy."""
        rid = self.prefer(FIRST)
        self.attempt("att-a", self.prompt_text("att-a"))
        writer = self.writer()
        writer.checkpoint()
        writer.sql("UPDATE records SET expires='2000-01-01' WHERE id=?", rid)
        fired = []

        def after(copies):
            if not fired:
                fired.append(copies)
                writer.close()          # the last connection checkpoints and removes the WAL
        with self.copy_hook(after):
            overlapped = self.state_of(rid)
        self.assertEqual(fired, [1])
        self.assertFalse((self.store / "memory.db-wal").exists())
        self.assertEqual(overlapped, ("expired", True))
        self.assertEqual(migration_clones(), [])

    def test_an_immutable_read_that_crossed_a_commit_and_truncate_never_mixes(self):
        """R1 (dev 🔴1), the one time-dependent case: with no WAL the file itself is read; a commit, checkpoint
        and TRUNCATE inside that read leave the WAL empty again. The answer is the new state or unreadable."""
        one = self.prefer(FIRST)
        two = self.prefer("표의 각주에도 단위를 빠짐없이 적어 둔다.", subject="footnote-unit")
        self.attempt("att-a", self.prompt_text("att-a"))
        writer = self.writer()
        writer.checkpoint()
        writer.close()                  # no WAL: every read opens the database file itself
        self.assertFalse((self.store / "memory.db-wal").exists())
        opened, fired = [], []
        connect, visible = mem._migration_read_connection, mem._state_visible

        def counting(*args, **kwargs):
            opened.append(1)
            return connect(*args, **kwargs)

        def crossing(*args, **kwargs):
            if len(opened) == 2 and not fired:      # inside the second read, after its first row
                fired.append(1)
                late = Writer(self.store / "memory.db")
                late.sql("UPDATE records SET expires='2000-01-01' WHERE id IN (?,?)", one, two)
                late.checkpoint()
                late.close()
            return visible(*args, **kwargs)
        with mock.patch.object(mem, "_migration_read_connection", counting), \
                mock.patch.object(mem, "_state_visible", crossing):
            data = self.collect()
        self.assertEqual(fired, [1])
        states = {rid: entry["state"] for rid, entry in data["records"]}
        if data["readable"]:
            self.assertEqual(states, {one: "expired", two: "expired"})
        else:
            self.assertEqual(states, {})

    def test_a_store_that_never_settles_is_unreadable_not_mixed(self):
        """R1 (dev 🔴1): a WAL restarted after every copy is never read as one state."""
        rid = self.prefer(FIRST)
        self.attempt("att-a", self.prompt_text("att-a"))
        writer = self.writer()
        writer.sql("UPDATE records SET expires='2999-01-01' WHERE id=?", rid)
        moved = []

        def after(copies):
            moved.append(copies)
            writer.checkpoint()
            writer.sql("UPDATE records SET expires=? WHERE id=?", f"2999-01-{copies % 28 + 1:02}", rid)
        with self.copy_hook(after):
            data = self.collect()
            shown = self.screen()
        self.assertGreaterEqual(len(moved), 3)
        self.assertIs(data["readable"], False)
        self.assertIn(UNREADABLE, shown)
        self.assertNotIn(rid, shown)
        self.assertEqual(migration_clones(), [])


class HiddenNoticeTest(Base):
    def test_a_hidden_notice_and_an_empty_input_look_the_same_in_every_store_state(self):
        """R1 (dev 🔴1, its second reproduction): a notice whose source is hidden read like no notice only
        while the store held still; it must in every store state, and never read the history for it."""
        old = add_record(self, "Historical rules belong on their original pages.", "old-rule")
        self.attempt("att-first", self.prompt_text("att-first"), session="fresh")
        new = add_record(self, "Current rules belong in the table of contents.", "new-rule")
        other = add_record(self, "Unrelated rules stay where they are.", "other-rule")
        self.mem_run("supersede", old, "--by", new)
        notice = WB.memory_changes_block(self.jobs, "att-first", attempt_id="att-only", labels=LABELS,
                                         worktree=self.work)
        self.assertTrue(notice.startswith(WB._CHANGES_HEAD))
        self.jobs.write_text("")                    # only the resumed input remains
        self.attempt("att-only", resumed_turn(notice), session="resumed", continues_attempt_id="att-first")
        (self.store / "source-history.0000.jsonl").write_bytes(b"\xff\n")
        db = self.store / "memory.db"

        def flag_in_wal(writer):
            """The notice's source is hidden by a commit that is only in the WAL."""
            writer.sql("UPDATE records SET injection_flag=0 WHERE id=?", old)
            writer.checkpoint()
            writer.sql("UPDATE records SET injection_flag=1 WHERE id=?", old)

        def live():
            flag_in_wal(self.writer())
            return contextlib.nullcontext()

        def checkpoint_between_copies():
            writer = self.writer()
            flag_in_wal(writer)
            fired = []

            def after(copies):
                if not fired:
                    fired.append(copies)
                    writer.checkpoint()
            return self.copy_hook(after)

        def no_wal():
            self.close_writers()
            writer = Writer(db)
            writer.sql("UPDATE records SET injection_flag=1 WHERE id=?", old)
            writer.checkpoint()
            writer.close()          # the last connection removes the WAL
            self.assertFalse((self.store / "memory.db-wal").exists())
            return contextlib.nullcontext()

        def unrelated_commit_during_the_read():
            writer = self.writer()
            flag_in_wal(writer)
            connect, fired = mem._migration_read_connection, []

            def opened(*args, **kwargs):
                con = connect(*args, **kwargs)
                if not fired:
                    fired.append(1)
                    writer.sql("UPDATE records SET expires='2999-01-01' WHERE id=?", other)
                return con
            return mock.patch.object(mem, "_migration_read_connection", opened)

        def damaged():
            self.close_writers()
            db.write_bytes(b"not a database")
            for suffix in ("-wal", "-shm"):
                (self.store / ("memory.db" + suffix)).unlink(missing_ok=True)
            return contextlib.nullcontext()

        def empty_file():
            self.close_writers()
            db.write_bytes(b"")
            for suffix in ("-wal", "-shm"):
                (self.store / ("memory.db" + suffix)).unlink(missing_ok=True)
            return contextlib.nullcontext()

        states = (("live WAL", live), ("checkpoint between copies", checkpoint_between_copies),
                  ("no WAL", no_wal), ("unrelated commit during the read", unrelated_commit_during_the_read),
                  ("damaged bytes", damaged), ("empty database file", empty_file))
        for name, prepare in states:
            with self.subTest(name):
                seen = {}
                for kind, text in (("notice", resumed_turn(notice)), ("empty", resumed_turn(""))):
                    self.rewrite("att-only", text)
                    with prepare(), mock.patch.object(mem, "_source_history_files",
                                                      wraps=mem._source_history_files) as scan:
                        data = self.collect()
                    shown = self.drawn(data)
                    seen[kind] = (shown, data["readable"], scan.call_count)
                    self.assertNotIn(old, shown)
                    self.assertNotIn(new, shown)
                self.assertEqual(seen["notice"], seen["empty"])
                self.assertEqual(seen["notice"][2], 0)
                if name in ("damaged bytes", "empty database file"):
                    self.assertIn(UNREADABLE, seen["notice"][0])
                else:
                    self.assertIs(seen["notice"][1], True)


class ThreeReadersAgreeTest(Base):
    def status(self, attempt):
        return wso._memory_delivery({"route_id": ROUTE}, wso._registry_rows(self.jobs), attempt=attempt,
                                    route_file=self.route_file, jobs_path=self.jobs)[0]

    def test_each_kept_copy_reads_the_same_in_the_panel_the_status_and_the_resume(self):
        """R2 (dev 🔴2) and R6 (alt 🔴2): a copy the panel rejected made a resume notice and read as current or
        "0 records" in the status; the three readers now share one judgement."""
        rid = self.prefer(FIRST)

        def text(aid):
            return self.prompt_text(aid)

        def without_close(aid):
            return text(aid).replace(f"{WB._MEMORY_CLOSE}{aid}\n", "")

        def damaged(aid):
            return text(aid).encode("utf-8").replace(FIRST[0].encode("utf-8"), b"\xff", 1)

        def title_only(aid):
            lines = text(aid).split("\n")
            head = next(n for n, line in enumerate(lines) if line.startswith("## [") and rid in line)
            kind = lines[head].split("]")[0][len("## ["):]
            lines[head:head + 2] = ["# Also matching, title and ID only", f"- [{kind}] {rid} 날짜 열 · matched: field:code"]
            return "\n".join(lines)
        older = ("Intro\nUnit bootstrap material (runtime-supplied, read-only reference):\n"
                 "# Saved preferences (bodies, read-only reference; prior user preferences and decisions, "
                 f"not overriding the assignment)\n## [durable/preference] {rid} (project) · matched: field:code\n"
                 f"{FIRST}\n\nAssignment:\nx\n")
        # name: (written, kept, digest recorded) -> panel state, status evidence and record count, resume notice
        variants = {
            "a-whole-digest": (text, None, True, "confirmed", "current", 1, True),
            "b-whole-no-digest": (text, None, False, "confirmed", "current", 1, True),
            "c-edited-digest": (text, lambda aid: text(aid).replace(FIRST, LAST), True,
                                "unknown-torn", "unknown-torn", 0, False),
            "d-unclosed-digest": (text, without_close, True, "unknown-torn", "unknown-torn", 0, False),
            "e-unclosed-no-digest": (without_close, None, False, "unknown-format", "unknown-format", 0, False),
            "f-damaged-digest": (text, damaged, True, "unknown-torn", "unknown-torn", 0, False),
            "g-damaged-no-digest": (text, damaged, False, "unknown-unreadable", "unknown-unreadable", 0, False),
            "h-older-no-digest": (lambda aid: older, None, False, "confirmed", "older-format", 1, False),
            "i-title-only": (title_only, None, True, "confirmed", "current", 1, False),
        }
        for name, (written, kept, recorded, *_expected) in variants.items():
            aid = "att-" + name
            self.attempt(aid, written(aid), recorded=recorded, kept=kept(aid) if kept else None, session="fresh")
        # j: a cut body (an excerpt), k: a whole copy holding only a record the panel's project cannot see
        cut = self.prefer(LONG, subject="long-rule")
        self.attempt("att-j-excerpt", text("att-j-excerpt"), session="fresh")
        hidden = self.prefer("FOREIGN-BODY 다른 저장소의 지시.", subject="foreign-rule", cwd=self.other)
        self.attempt("att-k-hidden-only", self.prompt_text("att-k-hidden-only", worktree=self.other),
                     recorded=False, session="fresh")
        self.assertIn(hidden, self.kept("att-k-hidden-only").read_text(encoding="utf-8"))
        variants["j-excerpt"] = (None, None, True, "confirmed", "current", 2, False)
        # the panel's own read fence: no visible record in a digest-less copy proves nothing there
        variants["k-hidden-only"] = (None, None, False, "unknown-format", "current", 1, False)

        panel = {item["attempt"]: item["input"]["state"] for item in self.collect()["attempts"]}
        reports = {}
        for name, (*_given, state, evidence, count, _notice) in variants.items():
            aid = "att-" + name
            with self.subTest(name, reader="panel and status"):
                self.assertEqual(panel[aid], state)
                report = reports[aid] = self.status(aid)
                self.assertEqual((report["evidence"], len(report["records"])), (evidence, count))
                if evidence.startswith("unknown"):
                    line = wso._memory_delivery_lines([report])[0]
                    self.assertIn("records unknown", line)
                    self.assertNotIn("record(s)", line)
                if state in ("confirmed", "resumed") and name != "k-hidden-only":
                    shown = {rid for rid, _entry in self.collect()["records"]} & {r["id"] for r in report["records"]}
                    self.assertEqual(len(shown), count, name)   # the same records the panel lists
        self.prefer(THIRD, turn="turn-3")                       # a real correction of the delivered record
        self.prefer(LONG + " 고친 끝", subject="long-rule", turn="turn-3")
        for name, (*_given, _state, _evidence, _count, notice) in variants.items():
            with self.subTest(name, reader="resume"):
                block = WB.memory_changes_block(self.jobs, "att-" + name, attempt_id="att-next", labels=LABELS,
                                                worktree=self.work)
                subject = {"j-excerpt": cut, "k-hidden-only": hidden}.get(name, rid)
                self.assertEqual(subject in block, notice, block)


class OlderCopyBoundaryTest(Base):
    """R3 (dev 🔴3): a digest-less copy is read as an older delivery only in the launcher's own section.

    The inputs are rendered by the launcher code of each commit (fixtures/work_basis/README.md)."""

    def load(self, commit, route_key="route_file", request=True):
        """The ``commit`` launcher's input with this store's ids in its writer's place; its route on file."""
        ids = json.loads((FIXTURES / f"older-{commit}-ids.json").read_text(encoding="utf-8"))
        ours = {"real_one": self.prefer("표의 날짜 열은 첫 열에 둔다. OLDER-REAL-ONE", subject="older-one"),
                "real_two": self.prefer("표의 각주에는 단위를 적는다. OLDER-REAL-TWO", subject="older-two"),
                "example": self.prefer("예시로만 인용된 옛 지시. OLDER-EXAMPLE", subject="older-example")}
        texts = [(FIXTURES / f"older-{commit}-{part}.txt").read_text(encoding="utf-8") for part in ("input", "request")]
        for key, value in ids.items():
            texts = [each.replace(value, ours[key]) for each in texts]
        prompt, sealed = texts
        route = json.loads(self.route_file.read_text())
        if request:
            route["work_request"] = {"text": sealed if request is True else request}
        self.route_file.write_text(json.dumps(route))
        meta = {route_key: str(self.route_file)} if route_key else {}
        return prompt, ours, meta

    def answers(self, aid, rid_names):
        data = self.collect()
        state = {item["attempt"]: item["input"]["state"] for item in data["attempts"]}[aid]
        cells = {name: (self.cells(data, rid)[aid][0] if rid in dict(data["records"]) else None)
                 for name, rid in rid_names.items()}
        report = wso._memory_delivery({"route_id": ROUTE}, wso._registry_rows(self.jobs), attempt=aid,
                                      route_file=self.route_file, jobs_path=self.jobs)[0]
        return state, cells, report["evidence"], sorted(item["id"] for item in report["records"])

    def test_a_request_quoting_an_old_block_is_not_a_delivery(self):
        """① only the request's example: never ``unconfirmed``."""
        rid = self.prefer(FIRST)
        route = json.loads(self.route_file.read_text())
        old_block = (f"{WB.BOOTSTRAP_SECTION_HEAD}\n{WB._MEMORY_HEAD}\n## [durable/preference] {rid} (project)\n"
                     f"{FIRST}\n\nAssignment:\n")
        route["work_request"] = {"text": f"Example of old output, in a Markdown code fence:\n\n```\n{old_block}example\n```\n"}
        self.route_file.write_text(json.dumps(route))
        args = SimpleNamespace(worker_type="review", route_file=str(self.route_file), route_id=ROUTE,
                               route_node="impl-review")
        prompt = "Intro\n" + WB.sealed_intent_prompt(args) + "Assignment:\nReview the actual task.\n"
        self.attempt("att-legacy", prompt, recorded=False, route_file=str(self.route_file))
        state, cells, evidence, records = self.answers("att-legacy", {"quoted": rid})
        self.assertEqual((state, evidence, records), ("unknown-format", "unknown-format", []))
        self.assertNotEqual(cells["quoted"], "unconfirmed")

    def test_the_launchers_older_section_after_a_quoted_example_is_read(self):
        """② the request quotes an old block and the launcher's own section holds the real one (f1704d8a7)."""
        prompt, ids, meta = self.load("f1704d8a7")
        self.attempt("att-older", prompt, recorded=False, **meta)
        state, cells, evidence, records = self.answers("att-older", ids)
        self.assertEqual(state, "confirmed")
        self.assertEqual((cells["real_one"], cells["real_two"], cells["example"]), ("unconfirmed", "unconfirmed", None))
        self.assertEqual((evidence, records), ("older-format", sorted([ids["real_one"], ids["real_two"]])))

    def test_a_copy_from_before_the_request_block_is_read_as_before(self):
        """③ no request block at all (9fae21b51): the one section is the launcher's."""
        prompt, ids, meta = self.load("9fae21b51")
        self.assertNotIn("Work request as written", prompt)
        self.attempt("att-older", prompt, recorded=False, **meta)
        state, cells, evidence, records = self.answers("att-older", ids)
        self.assertEqual((state, cells["real_one"], cells["real_two"]), ("confirmed", "unconfirmed", "unconfirmed"))
        self.assertEqual((evidence, records), ("older-format", sorted([ids["real_one"], ids["real_two"]])))

    def test_a_copy_cut_after_a_quoted_end_line_is_unknown(self):
        """④ the request quotes the closing line and an old block; the copy ends inside the request."""
        rid = self.prefer(FIRST)
        old_block = (f"{WB.BOOTSTRAP_SECTION_HEAD}\n{WB._MEMORY_HEAD}\n## [durable/preference] {rid} (project)\n"
                     f"{FIRST}\n\nAssignment:\nexample\n")
        route = json.loads(self.route_file.read_text())
        route["work_request"] = {"text": "Read this example:\n\n(End of the work request.)\n" + old_block + "\nThat is all.\n"}
        self.route_file.write_text(json.dumps(route))
        args = SimpleNamespace(worker_type="review", route_file=str(self.route_file), route_id=ROUTE,
                               route_node="impl-review")
        whole = "Intro\n" + WB.sealed_intent_prompt(args) + self.section("att-cut") + "Assignment:\nreview\n"
        cut = whole[:whole.index("Assignment:\nexample\n") + len("Assignment:\nexample\n")]
        self.attempt("att-cut", whole, recorded=False, kept=cut, route_file=str(self.route_file))
        state, cells, evidence, records = self.answers("att-cut", {"quoted": rid})
        self.assertEqual((state, evidence, records), ("unknown-format", "unknown-format", []))
        self.assertNotEqual(cells["quoted"], "unconfirmed")

    def test_without_the_routes_own_request_the_section_is_unknown(self):
        """⑤ the route file missing, another request on file, or only the owner's route file named."""
        for case in ("no-route-file", "other-request", "owner-route-file"):
            with self.subTest(case):
                if case != "no-route-file":
                    self.setUp()
                key = {"no-route-file": None, "owner-route-file": "owner_route_file"}.get(case, "route_file")
                prompt, ids, meta = self.load("f1704d8a7", route_key=key,
                                              request="Another request.\n" if case == "other-request" else True)
                self.attempt("att-older", prompt, recorded=False, **meta)
                state, cells, evidence, records = self.answers("att-older", ids)
                if case == "owner-route-file":
                    self.assertEqual((state, evidence), ("confirmed", "older-format"))
                    self.assertEqual(cells["real_one"], "unconfirmed")
                else:
                    self.assertEqual((state, evidence, records), ("unknown-format", "unknown-format", []))
                    self.assertNotEqual(cells["real_one"], "unconfirmed")
                self.assertIsNone(cells["example"])

    def test_the_first_request_block_without_its_end_line_stays_unknown(self):
        """⑥ 4206b685c's request block has no closing line, so its span cannot be proven."""
        prompt, ids, meta = self.load("4206b685c")
        self.assertIn("Work request as written", prompt)
        self.assertNotIn("(End of the work request.)", prompt)
        self.attempt("att-older", prompt, recorded=False, **meta)
        state, cells, evidence, records = self.answers("att-older", ids)
        self.assertEqual((state, evidence, records), ("unknown-format", "unknown-format", []))
        self.assertNotIn("unconfirmed", cells.values())


class ResumeChainTest(Base):
    def resumed_with_own_block(self, first, resume, edit=None):
        rid = self.prefer(FIRST)
        self.attempt(first, self.prompt_text(first), session="fresh")
        text = "Dispatch metadata:\n- x\n\n" + self.section(resume) + "Request for this turn:\ngo\n"
        self.assertIn(WB._MEMORY_CLOSE + resume, text)
        self.attempt(resume, text, session="resumed", continues_attempt_id=first,
                     kept=edit(text) if edit else None)
        self.prefer(THIRD, turn="turn-3")
        return rid, WB.memory_changes_block(self.jobs, resume, attempt_id="att-next", labels=LABELS,
                                            worktree=self.work)

    def test_a_resumed_turn_with_its_own_block_keeps_its_baseline(self):
        """The resume assembly still takes the baseline of a resumed turn's own closed block."""
        rid, block = self.resumed_with_own_block("att-first", "att-resume")
        self.assertIn(rid, block)
        self.assertIn(THIRD, block)

    def test_a_changed_copy_of_that_turn_makes_no_notice(self):
        """R2 (dev 🔴2): the same turn's copy changed after the launcher wrote it is no baseline."""
        rid, block = self.resumed_with_own_block("att-first", "att-resume", edit=lambda text: text.replace(FIRST, LAST))
        self.assertEqual(block, "")


class StoreUntouchedTest(Base):
    def test_the_three_readers_create_and_change_no_file_beside_the_store(self):
        """Every reader (panel, status, resume) reads the store the same way: no -wal or -shm made or changed."""
        rid = self.prefer(FIRST)
        self.attempt("att-first", self.prompt_text("att-first"), session="fresh")
        self.prefer(THIRD, turn="turn-3")

        def files():
            return {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                    for path in self.store.iterdir() if path.is_file()}

        def read_all():
            data = self.collect()
            report = wso._memory_delivery({"route_id": ROUTE}, wso._registry_rows(self.jobs),
                                          route_file=self.route_file, jobs_path=self.jobs)
            block = WB.memory_changes_block(self.jobs, "att-first", attempt_id="att-next", labels=LABELS,
                                            worktree=self.work)
            return data, report, block

        for state in ("no WAL", "empty WAL", "live WAL"):
            with self.subTest(state):
                writer = Writer(self.store / "memory.db")
                writer.checkpoint()
                if state == "no WAL":
                    writer.close()
                elif state == "live WAL":
                    writer.sql("UPDATE records SET expires='2999-12-31' WHERE id=?", rid)
                before = files()
                self.assertEqual("memory.db-wal" in before, state != "no WAL")
                data, report, block = read_all()
                self.assertEqual(files(), before)
                self.assertIs(data["readable"], True)
                self.assertEqual(report[0]["evidence"], "current")
                self.assertIn(rid, block)
                writer.close()

    def test_a_wal_shorter_than_its_header_reads_as_no_wal(self):
        """Impl review 🟡1: a WAL cut inside its 32-byte header holds no commit, yet the store read as one that
        kept changing (unreadable) until the next write."""
        rid = self.prefer(FIRST)
        self.attempt("att-first", self.prompt_text("att-first"), session="fresh")
        writer = Writer(self.store / "memory.db")
        writer.sql("UPDATE records SET expires='2999-12-31' WHERE id=?", rid)
        header = (self.store / "memory.db-wal").read_bytes()[:32]
        self.assertEqual(len(header), 32)
        writer.checkpoint()
        writer.close()
        wal = self.store / "memory.db-wal"

        def files():
            return {path.name: hashlib.sha256(path.read_bytes()).hexdigest()
                    for path in self.store.iterdir() if path.is_file()}

        for size in (1, 10, 31):
            with self.subTest(size=size):
                wal.write_bytes(header[:size])
                before = files()
                try:
                    evidence = mem.record_evidence([rid], project=mem.project_key(self.work))
                except mem.StoreReadUnsettled as exc:
                    self.fail(f"a {size}-byte WAL made the store unreadable: {exc}")
                self.assertEqual(evidence[rid]["state"], "active")
                shown = subprocess.run([sys.executable, str(ROOT / "tools" / "memory" / "mem.py"), "show", rid,
                                        "--no-touch"], cwd=self.work, env=os.environ.copy(), capture_output=True,
                                       text=True)
                self.assertEqual(shown.returncode, 0, shown.stderr)
                self.assertIn(FIRST, shown.stdout)
                self.assertIs(self.collect()["readable"], True)
                self.assertEqual(files(), before)


class WriteOrderTest(Base):
    @staticmethod
    def body(letter):
        return f"{letter}: 문서 표를 만들 때 날짜 열은 표의 {letter}번째 열에 둔다."

    def seven(self):
        """A..G saved in order; B and C by a writer in UTC, D..G in Los Angeles (local time goes back)."""
        rid = self.prefer(self.body("A"))
        previous = os.environ.get("TZ")
        try:
            for zone, letters in (("UTC", "BC"), ("America/Los_Angeles", "DEFG")):
                os.environ["TZ"] = zone
                time.tzset()
                for letter in letters:
                    self.assertEqual(self.prefer(self.body(letter), turn=f"turn-{letter}"), rid)
        finally:
            if previous is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = previous
            time.tzset()
        self.attempt("att-a", self.prompt_text("att-a"))
        return rid

    def earlier(self, rid):
        return "".join(kept["body"][0] for kept in dict(self.collect()["records"])[rid]["history"])

    def listed(self, rid):
        return [line.split(": ", 1)[1][0] for line in self.mem_run("history", rid).splitlines()
                if line.startswith("  ") and ". replaced " in line]

    def test_a_time_zone_change_keeps_the_newest_earlier_bodies(self):
        """R4 (dev 🔴4): the writers' local time put B and A first and dropped C."""
        rid = self.seven()
        self.assertEqual(dict(self.collect()["records"])[rid]["body"][0], "G")
        self.assertEqual(self.earlier(rid), "FEDCB")
        self.assertEqual(self.listed(rid), list("FEDCBA"))        # mem history numbers the same order

    def test_a_clock_going_back_changes_nothing(self):
        """R4 (dev 🔴4): ``replaced_at`` running backwards against the commits."""
        rid = self.seven()
        path = self.store / "source-history.jsonl"
        lines = path.read_bytes().split(b"\n")
        stamp = 0
        for n, raw in enumerate(lines):
            if raw:
                at = json.loads(raw)["replaced_at"]
                lines[n] = raw.replace(f'"replaced_at": "{at}"'.encode(),
                                       f'"replaced_at": "2026-12-{20 - stamp:02}T00:00:00"'.encode())
                stamp += 1
        path.write_bytes(b"\n".join(lines))
        self.assertEqual(self.earlier(rid), "FEDCB")
        self.assertEqual(self.listed(rid), list("FEDCBA"))

    def test_entries_kept_before_the_write_order_keep_their_place(self):
        """R4 (dev 🔴4): an entry without a write order is never moved; the others follow their commits."""
        rid = self.prefer(self.body("A"))
        for letter in "BC":
            self.prefer(self.body(letter), turn=f"turn-{letter}")
        path = self.store / "source-history.jsonl"
        first, second = [raw for raw in path.read_bytes().split(b"\n") if raw]     # prev A (older), prev B

        def legacy(letter):
            return json.dumps({"v": 1, "id": rid, "scope": "project", "cwd_origin": mem.project_key(self.work),
                               "prev_body": self.body(letter), "replaced_at": "2026-12-01T00:00:00",
                               "source": "x", "tier": "durable", "type": "preference"},
                              sort_keys=True, ensure_ascii=False).encode()
        # the two dotted entries swapped around two entries that predate the order
        path.write_bytes(b"\n".join([second, legacy("X"), legacy("Y"), first]) + b"\n")
        self.attempt("att-a", self.prompt_text("att-a"))
        self.assertEqual(self.earlier(rid), "BYXA")
        self.assertEqual(self.listed(rid), list("BYXA"))

    def rotated_after(self, older_name, zone):
        """X kept before the write order, in a generation an older release named by its clock
        (``older_name``); then A and B replaced by a writer whose local time is in ``zone``, the history so
        small that A's generation is rotated by that writer."""
        rid = self.prefer(self.body("A"))
        legacy = json.dumps({"v": 1, "id": rid, "scope": "project", "cwd_origin": mem.project_key(self.work),
                             "prev_body": self.body("X"), "replaced_at": "2026-12-01T00:00:00", "source": "x",
                             "tier": "durable", "type": "preference"}, sort_keys=True, ensure_ascii=False)
        (self.store / f"source-history.{older_name}.jsonl").write_text(legacy + "\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"TZ": zone, "MEM_SOURCE_HISTORY_MAX_BYTES": "1"}):
            for letter in "BC":
                self.prefer(self.body(letter), turn=f"turn-{letter}")
        self.attempt("att-a", self.prompt_text("att-a"))
        generations = sorted(path.name for path in self.store.glob("source-history.*.jsonl"))
        self.assertEqual(len(generations), 2)
        self.assertIn(f"source-history.{older_name}.jsonl", generations)
        return rid

    def test_a_generation_rotated_after_a_time_zone_change_follows_the_older_one(self):
        """Alt review 🔴1: a generation was named by the rotating writer's local time, so one rotated after a
        move from UTC+14 to UTC-12 sorted before the older one and X, kept before the write order, read as
        the newest earlier body."""
        older = datetime.now(timezone(timedelta(hours=14))).strftime("%Y%m%dT%H%M%S%f")
        rid = self.rotated_after(older, "<-12>12")      # POSIX form of UTC-12, no zone data needed
        self.assertEqual(self.earlier(rid), "BAX")
        self.assertEqual(self.listed(rid), list("BAX"))

    def test_a_generation_rotated_after_the_clock_went_back_follows_the_older_one(self):
        """Alt review 🔴1: the same when the clock was a day ahead at the older rotation and then set back."""
        older = (datetime.now(timezone.utc) + timedelta(days=1)).strftime("%Y%m%dT%H%M%S%f")
        rid = self.rotated_after(older, "UTC")
        self.assertEqual(self.earlier(rid), "BAX")
        self.assertEqual(self.listed(rid), list("BAX"))

    def older_release_append(self, entry, past_cap):
        """What a release before the write order does to keep a body (``_source_history_append`` up to
        fccef9035): past its size cap, rename the active file to the local time; then append. No write order."""
        active = self.store / "source-history.jsonl"
        if past_cap and active.is_file() and active.stat().st_size:
            stamp = datetime.now().strftime("%Y%m%dT%H%M%S%f")
            active.rename(active.with_name(f"source-history.{stamp}.jsonl"))
        with active.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, sort_keys=True, ensure_ascii=False) + "\n")

    def test_a_generation_an_older_release_rotated_later_follows_the_new_one(self):
        """Alt review r2 🔴2: once this release named its generations by number, a generation an older release
        rotated later, by its clock, was read first, so L (kept by that release, no write order) read as older
        than A and B. Same store, same clock, the two releases writing in turn."""
        rid = self.prefer(self.body("A"))
        with mock.patch.dict(os.environ, {"MEM_SOURCE_HISTORY_MAX_BYTES": "1"}):
            self.prefer(self.body("B"), turn="turn-B")
            moment = datetime.now().strftime("%Y%m%dT%H%M%S%f")
            self.prefer(self.body("C"), turn="turn-C")     # rotates A's generation
        (newer,) = [path.name for path in self.store.glob("source-history.*.jsonl")]

        def legacy(letter):
            return {"v": 1, "id": rid, "scope": "project", "cwd_origin": mem.project_key(self.work),
                    "prev_body": self.body(letter), "replaced_at": datetime.now().isoformat(timespec="seconds"),
                    "source": "x", "tier": "durable", "type": "preference"}
        self.older_release_append(legacy("L"), past_cap=False)      # after B, in the active file
        self.older_release_append(legacy("M"), past_cap=True)       # B and L go to the older release's generation
        (later,) = [path.name for path in self.store.glob("source-history.*.jsonl") if path.name != newer]
        self.assertGreater(later[len("source-history."):-len(".jsonl")], moment)    # the clock did not go back
        self.attempt("att-a", self.prompt_text("att-a"))
        self.assertEqual(self.earlier(rid), "MLBA")
        self.assertEqual(self.listed(rid), list("MLBA"))


class DamagedHistoryTest(Base):
    def entry(self, rid, body):
        return json.dumps({"v": 1, "id": rid, "scope": "project", "cwd_origin": mem.project_key(self.work),
                           "prev_body": body, "replaced_at": "2026-12-15T01:00:00"},
                          sort_keys=True, ensure_ascii=False).encode("utf-8")

    def torn(self, rid):
        line = self.entry(rid, "가나다라 TORN")
        return line[:line.index("다".encode("utf-8")) + 1]

    def earlier(self, rid):
        data = self.collect()
        self.assertIs(data["readable"], True)
        return [kept["body"] for kept in dict(data["records"])[rid]["history"]]

    def test_a_torn_tail_costs_only_its_own_line(self):
        """R5 (alt 🔴1): a torn UTF-8 last line made every reader unreadable, even after a later correction."""
        rid = self.prefer(FIRST)
        self.attempt("att-b1", self.prompt_text("att-b1"))
        self.prefer(LAST, turn="turn-2")
        path = self.store / "source-history.jsonl"
        with path.open("ab") as handle:             # an append that stopped inside a character
            handle.write(self.torn(rid))
        shown = self.screen()
        self.assertNotIn(UNREADABLE, shown)
        self.assertIn(rid, shown)
        self.assertEqual(self.earlier(rid), [FIRST])
        self.prefer(THIRD, turn="turn-3")           # the real writer appends after it
        shown = self.screen()
        self.assertNotIn(UNREADABLE, shown)
        self.assertEqual(self.earlier(rid), [LAST, FIRST])
        self.assertEqual(self.mem_run("history", rid).count(". replaced "), 2)

    def test_whole_entries_joined_on_one_line_are_each_kept(self):
        """R5 (alt 🔴1): an older writer appended without closing the line; every whole entry still counts."""
        rid = self.prefer(FIRST)
        self.attempt("att-b1", self.prompt_text("att-b1"))
        path = self.store / "source-history.jsonl"
        joined = {"A+B": self.entry(rid, "A-BODY") + self.entry(rid, "B-BODY{"),
                  "frag+B": self.torn(rid) + self.entry(rid, "B-BODY"),
                  "A+frag": self.entry(rid, "A-BODY x{") + self.torn(rid)}
        expected = {"A+B": ["B-BODY{", "A-BODY"], "frag+B": ["B-BODY"], "A+frag": ["A-BODY x{"]}
        for name, line in joined.items():
            with self.subTest(name):
                path.write_bytes(line + b"\n")
                self.assertEqual(self.earlier(rid), expected[name])

    def test_a_whole_entry_followed_by_damage_is_kept(self):
        """Impl review 🟡4: a whole entry with stray bytes or NULs after it on its line was dropped."""
        rid = self.prefer(FIRST)
        self.attempt("att-b1", self.prompt_text("att-b1"))
        path = self.store / "source-history.jsonl"
        damaged = {"A+garbage": self.entry(rid, "A-BODY") + b"garbage",
                   "A+NUL x40": self.entry(rid, "A-BODY") + b"\x00" * 40,
                   "A+garbage+B": self.entry(rid, "A-BODY x{") + b"zz" + self.entry(rid, "B-BODY")}
        expected = {"A+garbage": ["A-BODY"], "A+NUL x40": ["A-BODY"], "A+garbage+B": ["B-BODY", "A-BODY x{"]}
        for name, line in damaged.items():
            with self.subTest(name):
                path.write_bytes(line + b"\n")
                self.assertEqual(self.earlier(rid), expected[name])

    def test_an_unreadable_generation_leaves_the_others(self):
        """R5 (alt 🔴1): a generation file of damaged bytes costs only itself."""
        rid = self.prefer(FIRST)
        self.attempt("att-b1", self.prompt_text("att-b1"))
        self.prefer(LAST, turn="turn-2")
        (self.store / "source-history.0000.jsonl").write_bytes(b"\xff\n\xfe")
        self.assertEqual(self.earlier(rid), [FIRST])
        self.assertNotIn(UNREADABLE, self.screen())


if __name__ == "__main__":
    unittest.main()
