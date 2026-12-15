#!/usr/bin/env python3
"""A unit route's next turn (`correct --route`): the kept text, the chain, when a turn may start, the session.

The three-harness run with a fake model is `harness_behavior_cases_unit_continue.py`; these cases pin the
decisions it cannot reach one by one (each branch of the start condition, the session reasons, the file a
transplant places, the home window).
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import hashlib
import json
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import unit_continue as UC  # noqa: E402

ROUTE = {"route_id": "rt-abc", "route_hash": "h"}
NODE = "unit"
FIRST = "att-" + "1" * 32


def meta(attempt=FIRST, turn=None, **extra):
    value = {"attempt_id": attempt, "route_id": "rt-abc", "route_node": NODE, "harness": "claude",
             "worker_type": "review", "capability": "unit", "workflow_completion": "runtime-v1"}
    if turn:
        value["turn"] = str(turn)
    value.update(extra)
    return value


class TextStoreTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.jobs = Path(self.dir.name) / "jobs.log"
        self.jobs.write_text("")

    def tearDown(self):
        self.dir.cleanup()

    def test_the_same_text_twice_is_one_request(self):
        first = UC.submit(self.jobs, "rt-abc", "look again")
        again = UC.submit(self.jobs, "rt-abc", "look again")
        self.assertFalse(first["duplicate"])
        self.assertTrue(again["duplicate"])
        self.assertEqual(first["entry"]["id"], again["entry"]["id"])
        self.assertEqual(len(UC.entries(self.jobs, "rt-abc")), 1)

    def test_one_id_never_carries_two_texts(self):
        UC.submit(self.jobs, "rt-abc", "one", "req-1")
        with self.assertRaisesRegex(UC.ContinueError, "correction-id-content-conflict"):
            UC.submit(self.jobs, "rt-abc", "two", "req-1")

    def test_empty_oversized_and_malformed_are_refused(self):
        for text, request_id, reason in (("  ", None, "empty"), ("x" * (UC.TEXT_BYTES + 1), None, "oversized"),
                                         ("ok", "bad id!", "correction-id-invalid")):
            with self.assertRaises(UC.ContinueError, msg=reason):
                UC.submit(self.jobs, "rt-abc", text, request_id)

    def test_the_sender_and_unit_are_noted_on_a_new_entry_and_a_duplicate_keeps_its_first(self):
        first = UC.submit(self.jobs, "rt-abc", "ask", source_session="sess-1", unit="unit:qa/test")["entry"]
        self.assertEqual((first["source_session"], first["unit"]), ("sess-1", "unit:qa/test"))
        again = UC.submit(self.jobs, "rt-abc", "ask", source_session="sess-2", unit="unit:qa/other")
        self.assertTrue(again["duplicate"])
        self.assertEqual((again["entry"]["source_session"], again["entry"]["unit"]), ("sess-1", "unit:qa/test"))
        bare = UC.submit(self.jobs, "rt-abc", "plain")["entry"]
        self.assertNotIn("source_session", bare)
        self.assertNotIn("unit", bare)

    def test_routes_keep_separate_texts(self):
        UC.submit(self.jobs, "rt-abc", "a")
        self.assertEqual(UC.entries(self.jobs, "rt-other"), [])


class ChainTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.jobs = Path(self.dir.name) / "jobs.log"
        self.jobs.write_text("")

    def tearDown(self):
        self.dir.cleanup()

    def test_the_turn_id_depends_on_the_request(self):
        one, two = (UC.attempt_id_for("rt-abc", NODE, i) for i in ("a", "b"))
        self.assertNotEqual(one, two)
        self.assertEqual(one, UC.attempt_id_for("rt-abc", NODE, "a"))
        self.assertTrue(one.startswith("att-") and len(one) == 36)

    def test_next_turn_is_the_oldest_request_without_a_row(self):
        kept = UC.submit(self.jobs, "rt-abc", "first ask")["entry"]
        UC.submit(self.jobs, "rt-abc", "second ask")
        rows = {FIRST: ("done", meta())}
        turn = UC.next_turn(self.jobs, ROUTE, NODE, rows)
        self.assertEqual((turn.turn, turn.text, turn.prev_attempt_id), (2, "first ask", FIRST))
        rows[turn.attempt_id] = ("done", meta(turn.attempt_id, 2, continues_attempt_id=FIRST))
        later = UC.next_turn(self.jobs, ROUTE, NODE, rows)
        self.assertEqual((later.turn, later.text, later.prev_attempt_id), (3, "second ask", turn.attempt_id))
        self.assertEqual(kept["id"], turn.request_id)

    def test_nothing_to_start_without_a_first_turn_or_a_request(self):
        self.assertIsNone(UC.next_turn(self.jobs, ROUTE, NODE, {FIRST: ("done", meta())}))
        UC.submit(self.jobs, "rt-abc", "ask")
        self.assertIsNone(UC.next_turn(self.jobs, ROUTE, NODE, {}))

    def test_chain_orders_by_turn_and_skips_other_routes_and_owners(self):
        rows = {"b": ("done", meta("b", 2)), FIRST: ("done", meta()),
                "x": ("done", meta("x", route_id="rt-other")), "o": ("done", meta("o", worker_type="owner"))}
        self.assertEqual([a for a, _s, _m in UC.chain(rows, "rt-abc", NODE)], [FIRST, "b"])


class ReadyToContinueTest(unittest.TestCase):
    """The one judgment `_slot` and `_advance` share, branch by branch."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.jobs = self.root / "jobs.log"
        self.jobs.write_text("")
        self.path = self.root / "rt-abc.json"
        self.path.write_text("{}")
        UC.submit(self.jobs, "rt-abc", "ask again")

    def tearDown(self):
        self.dir.cleanup()

    def ready(self, rows, *, closed=None, completion="complete"):
        with mock.patch("dispatch_notice_state.closed_outcome", return_value=closed), \
                mock.patch("dispatch_terminal_commit.owner_completion_state",
                           return_value=types.SimpleNamespace(state=completion)):
            return UC.ready_to_continue(self.jobs, ROUTE, self.path, NODE, rows)

    def set_aside(self, count=1):
        for index in range(count):
            (self.root / f"rt-abc.superseded-2026111{index}T000000Z.outcome.json").write_text("{}")

    def test_closed_and_settled_starts_the_turn(self):
        self.assertIsNotNone(self.ready({FIRST: ("done", meta())}, closed={"route_id": "rt-abc"}))

    def test_ended_but_not_closed_waits(self):
        self.assertIsNone(self.ready({FIRST: ("done", meta())}))

    def test_a_running_turn_waits_even_when_the_route_looks_closed(self):
        self.assertIsNone(self.ready({FIRST: ("running", meta())}, closed={"route_id": "rt-abc"}))

    def test_closed_with_completion_still_pending_waits(self):
        self.assertIsNone(self.ready({FIRST: ("done", meta())}, closed={"route_id": "rt-abc"}, completion="pending"))

    def test_an_unused_route_the_runtime_closed_is_not_reopened(self):
        self.assertIsNone(self.ready({FIRST: ("done", meta())}, closed={"autoclose": True}))

    def test_reopened_with_no_new_attempt_starts_the_turn(self):
        self.set_aside(1)
        self.assertIsNotNone(self.ready({FIRST: ("done", meta())}))

    def test_a_second_closure_set_aside_for_a_second_turn(self):
        self.set_aside(1)
        turn = UC.next_turn(self.jobs, ROUTE, NODE, {FIRST: ("done", meta())})
        rows = {FIRST: ("done", meta()), turn.attempt_id: ("done", meta(turn.attempt_id, 2))}
        UC.submit(self.jobs, "rt-abc", "a third ask")
        self.assertIsNone(self.ready(rows))               # one set aside, two turns: not reopened yet
        self.set_aside(2)
        self.assertIsNotNone(self.ready(rows))

    def test_once_the_turn_has_a_row_nothing_more_starts(self):
        self.set_aside(1)
        turn = UC.next_turn(self.jobs, ROUTE, NODE, {FIRST: ("done", meta())})
        rows = {FIRST: ("done", meta()), turn.attempt_id: ("running", meta(turn.attempt_id, 2))}
        self.assertIsNone(self.ready(rows))

    def test_without_a_kept_request_nothing_starts(self):
        (self.root / "x").mkdir()
        other = {"route_id": "rt-none", "route_hash": "h"}
        with mock.patch("dispatch_notice_state.closed_outcome", return_value={"route_id": "rt-none"}):
            self.assertIsNone(UC.ready_to_continue(self.jobs, other, self.path, NODE, {
                FIRST: ("done", meta(route_id="rt-none"))}))


class SessionPlanTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(self.dir.name)
        self.home = self.root / "home"
        self.session = "5fa3ebc9-8aa3-4cf7-a1a4-f9a54721b128"

    def tearDown(self):
        self.dir.cleanup()

    def plan(self, previous, harness="claude", **kw):
        row = types.SimpleNamespace(metadata=previous)
        with mock.patch("dispatch_completion_join.exact_attempt_row", return_value=row):
            return UC.session_plan(self.root / "jobs.log", FIRST, harness, **kw)

    def claude_file(self):
        path = self.home / "projects" / "-work-tree" / f"{self.session}.jsonl"
        path.parent.mkdir(parents=True)
        path.write_text('{"sessionId": "x"}\n')
        return path

    def test_a_claude_turn_with_its_file_resumes(self):
        self.claude_file()
        plan = self.plan(meta(session_id=self.session, runtime_home=str(self.home)))
        self.assertEqual((plan.kind, plan.session_id, plan.row_value), ("resumed", self.session, "resumed"))
        self.assertEqual(plan.relative, f"projects/-work-tree/{self.session}.jsonl")

    def test_log_identity_prefers_the_supervisors_session_and_skips_links(self):
        log = self.root / "owner.jsonl"
        log.write_text('{"session_id":"child"}\n'
                       '{"type":"dispatch.supervisor.session","session_id":"owner"}\n')
        previous = meta(worker_type="owner", log_file=str(log))
        self.assertEqual(UC.session_id_of(previous), "owner")
        self.assertEqual(UC.session_id_of({**previous, "session_id": "registered"}), "registered")
        link = self.root / "alias.jsonl"
        link.symlink_to(log)
        self.assertEqual(UC.session_id_of({**previous, "log_file": str(link)}), "")

    def test_a_removed_home_is_session_missing(self):
        plan = self.plan(meta(session_id=self.session, runtime_home=str(self.home)))
        self.assertEqual((plan.kind, plan.row_value), ("fresh", "fresh:session-missing"))

    def test_another_harness_is_harness_changed(self):
        plan = self.plan(meta(session_id=self.session, runtime_home=str(self.home)), harness="codex")
        self.assertEqual(plan.row_value, "fresh:harness-changed")

    def test_a_codex_thread_is_read_from_the_log_and_found_by_its_rollout_file(self):
        thread = "019a-thread"
        rollout = self.home / "sessions" / "2026" / "11" / "19" / f"rollout-2026-11-19T01-02-03-{thread}.jsonl"
        rollout.parent.mkdir(parents=True)
        rollout.write_text("{}\n")
        log = self.root / "log.jsonl"
        log.write_text(json.dumps({"type": "turn.completed", "thread_id": thread}) + "\n")
        plan = self.plan(meta(harness="codex", runtime_home=str(self.home), log_file=str(log)), harness="codex")
        self.assertEqual((plan.kind, plan.session_id), ("resumed", thread))

    def test_opencode_needs_the_session_to_exist_in_its_store(self):
        log = self.root / "log.jsonl"
        log.write_text('{"sessionID": "ses_abc"}\n')
        previous = meta(harness="opencode", log_file=str(log), runtime_home="shared-service")
        with mock.patch("opencode_runtime.is_v2", return_value=True):
            self.assertEqual(self.plan(previous, "opencode", exists=lambda s: True).row_value, "resumed")
            self.assertEqual(self.plan(previous, "opencode", exists=lambda s: False).row_value,
                             "fresh:session-missing")
        with mock.patch("opencode_runtime.is_v2", return_value=False):
            self.assertEqual(self.plan(previous, "opencode", exists=lambda s: True).row_value,
                             "fresh:store-unsupported")

    def test_opencode_session_export_never_inherits_the_callers_session_shell(self):
        record = self.root / "received.json"
        opencode = self.root / "opencode"
        opencode.write_text(
            f"#!{sys.executable}\n"
            "import json, os, sys\n"
            f"if sys.argv[1:] != ['session', 'export', {self.session!r}]:\n"
            "    sys.exit(1)\n"
            f"with open({str(record)!r}, 'w', encoding='utf-8') as out:\n"
            "    json.dump(dict(os.environ), out)\n"
            "print('{}')\n",
            encoding="utf-8",
        )
        opencode.chmod(0o755)
        kept = {
            "HOME": str(self.home),
            "XDG_CONFIG_HOME": str(self.root / "config"),
            "XDG_DATA_HOME": str(self.root / "data"),
            "XDG_STATE_HOME": str(self.root / "state"),
            "XDG_CACHE_HOME": str(self.root / "cache"),
            "OPENCODE_CONFIG_DIR": str(self.root / "opencode-config"),
            "FIXTURE_CARRIED": "kept-by-session-export",
        }
        caller = {
            **kept,
            "PATH": str(self.root),
            "HEARTING_SHELL_SOCKET": str(self.root / "control.sock"),
            "HEARTING_SHELL_TOKEN": "fixture-token",
            "HEARTING_SHELL_DIRECTORY": str(self.root / "window"),
            "HEARTING_SHELL_NATIVE_MODEL": "fixture-window-model",
        }
        with mock.patch.dict(os.environ, caller, clear=True):
            self.assertTrue(UC.opencode_session_exists(self.session))
            self.assertFalse(UC.opencode_session_exists("ses_missing"))
            self.assertEqual(dict(os.environ), caller)
        received = json.loads(record.read_text(encoding="utf-8"))
        self.assertEqual(sorted(key for key in received if key.startswith("HEARTING_SHELL_")), [])
        self.assertEqual({key: received.get(key) for key in kept}, kept)

    def test_an_unreadable_previous_row_is_session_missing(self):
        with mock.patch("dispatch_completion_join.exact_attempt_row", side_effect=ValueError("gone")):
            self.assertEqual(UC.session_plan(self.root / "jobs.log", FIRST, "claude").row_value,
                             "fresh:session-missing")


class TransplantTest(unittest.TestCase):
    def test_only_the_one_session_file_and_its_folder_move(self):
        with tempfile.TemporaryDirectory() as tmp:
            old, new = Path(tmp) / "old", Path(tmp) / "new"
            session = "abc"
            file = old / "projects" / "-w" / f"{session}.jsonl"
            file.parent.mkdir(parents=True)
            file.write_text('{"a": 1}\n')
            (file.parent / "other.jsonl").write_text("{}\n")
            (file.parent / session).mkdir()
            (file.parent / session / "tool-results.txt").write_text("x")
            plan = UC.SessionPlan("resumed", "", session, str(file), f"projects/-w/{session}.jsonl")
            UC.transplant(plan, new)
            moved = sorted(str(p.relative_to(new)) for p in new.rglob("*") if p.is_file())
            self.assertEqual(moved, [f"projects/-w/{session}.jsonl", f"projects/-w/{session}/tool-results.txt"])
            self.assertTrue(file.exists())                      # the source stays where it was

    def test_a_fresh_plan_moves_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            UC.transplant(UC.SessionPlan("fresh", "session-missing", "", ""), tmp)
            UC.transplant(None, tmp)
            self.assertEqual(list(Path(tmp).iterdir()), [])


class TurnPromptTest(unittest.TestCase):
    args = types.SimpleNamespace(turn=2, continuation_text="please recheck", continues_attempt_id=FIRST)

    def test_a_woken_session_gets_this_turns_facts_and_text_without_the_brief(self):
        with mock.patch.object(UC, "previous_result", return_value="Verdict: changes requested"):
            text = UC.turn_prompt(self.args, UC.SessionPlan("resumed", "", "s", "f", "r"),
                                  "Dispatch metadata:\n- artifact_output_dir: /new\n", "THE BRIEF", "jobs")
        self.assertIn("artifact_output_dir: /new", text)
        self.assertIn("please recheck", text)
        self.assertIn("Verdict: changes requested", text)
        self.assertNotIn("THE BRIEF", text)
        self.assertIn("keep the earlier report as it is", text)

    def test_a_fresh_session_gets_the_brief_and_the_previous_result(self):
        with mock.patch.object(UC, "previous_result", return_value="Verdict: changes requested"):
            text = UC.turn_prompt(self.args, UC.SessionPlan("fresh", "session-missing", "", ""), "", "THE BRIEF", "jobs")
        self.assertIn("THE BRIEF", text)
        self.assertIn("session-missing", text)
        self.assertIn("Verdict: changes requested", text)
        self.assertIn("leave the earlier report as it is", text)

    def test_capacity_retry_finishes_the_interrupted_turns_report(self):
        for plan, context in (
            (UC.SessionPlan("resumed", "", "s", "f", "r"), "artifact_output_dir: /same"),
            (UC.SessionPlan("fresh", "harness-changed", "", ""), "THE BRIEF"),
        ):
            for turn in (1, 2):
                with self.subTest(session=plan.kind, turn=turn):
                    args = types.SimpleNamespace(**{**vars(self.args), "turn": turn, "automatic_retry_of": FIRST})
                    prior = "Verdict: changes requested" if turn == 2 else ""
                    with mock.patch.object(UC, "previous_result", return_value=prior) as previous:
                        text = UC.turn_prompt(args, plan, "artifact_output_dir: /same", "THE BRIEF", "jobs")
                    previous.assert_called_once_with("jobs", FIRST, after_capacity=True)
                    self.assertIn(context, text)
                    self.assertIn("Finish the interrupted turn's report under artifact_output_dir", text)
                    self.assertIn("If that file already exists, continue from what is there", text)
                    self.assertIn(self.args.continuation_text, text)
                    self.assertNotIn("earlier report as it is", text)
                    self.assertNotIn("This is turn 1", text)
                    if prior:
                        self.assertIn("Previous turn's result (turn 1)", text)
                        self.assertIn(prior, text)

    def test_a_retry_after_a_provider_refusal_is_not_told_it_stopped_at_a_usage_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            jobs = Path(tmp) / "jobs.log"
            jobs.write_text(f"2026-12-01T00:00:00Z\tdone\t1\tparent\ttask\tattempt_id={FIRST},attempt_schema_version=2,"
                            "harness=codex,capability=unit,note=dead-missing-result,provider_failure_kind=cyberPolicy\n")
            args = types.SimpleNamespace(**{**vars(self.args), "automatic_retry_of": FIRST})
            with mock.patch.object(UC, "previous_result", return_value=""):
                text = UC.turn_prompt(args, UC.SessionPlan("fresh", "harness-changed", "", ""), "", "THE BRIEF",
                                      str(jobs))
        self.assertIn("The earlier attempt ended without a result", text)
        self.assertNotIn("usage limit", text)
        refused = UC.interrupted_turn_options({"attempt_id": FIRST, "provider_failure_kind": "cyberPolicy"}, [])
        self.assertNotIn("usage limit", refused["--continuation-text"])
        self.assertIn("usage limit", UC.interrupted_turn_options({"attempt_id": FIRST}, [])["--continuation-text"])


class MemoryChangesPromptTest(unittest.TestCase):
    SECOND = "att-" + "2" * 32
    THIRD = "att-" + "3" * 32
    FOURTH = "att-" + "4" * 32
    RESUMED = UC.SessionPlan("resumed", "", "same-session", "")
    FRESH = UC.SessionPlan("fresh", "session-missing", "", "")
    METADATA = "Dispatch metadata:\n- worktree: fixture\n"

    def setUp(self):
        import worker_bootstrap as wb

        self.wb = wb
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.jobs = self.root / "jobs.log"
        self.logs = self.root / "logs"
        self.logs.mkdir()
        self.worktree = self.root / "work"
        self.worktree.mkdir()
        self.route_file = self.root / "route.json"
        self.route_file.write_text(json.dumps({**ROUTE, "field": "docs"}), encoding="utf-8")
        self.store = self.root / "memory"
        self.enterContext(mock.patch.dict(os.environ, {"MEM_STORE": str(self.store)}))
        mem_dir = str(HERE.parent / "tools" / "memory")
        if mem_dir not in sys.path:
            sys.path.insert(0, mem_dir)
        import mem

        self.mem = mem
        self.enterContext(mock.patch.object(mem, "STORE", self.store))
        self.enterContext(mock.patch.object(mem, "DB", self.store / "memory.db"))
        self.con = mem.get_con()
        self.addCleanup(self.con.close)
        self.project = mem.project_key(self.worktree)

    def record(self, rid="A", body="표 v1", **extra):
        columns = {"id": rid, "tier": "durable", "scope": "project", "type": "preference",
                   "cwd_origin": self.project, "body": body, "headline": f"제목 {rid}",
                   "topics": '["field:docs"]', **extra}
        self.con.execute(f"INSERT INTO records ({','.join(columns)}) VALUES ({','.join('?' for _ in columns)})",
                         tuple(columns.values()))
        self.con.commit()

    def update(self, rid="A", **fields):
        assignments = ",".join(f"{key}=?" for key in fields)
        self.con.execute(f"UPDATE records SET {assignments} WHERE id=?", (*fields.values(), rid))
        self.con.commit()

    def args(self, prev=FIRST, current=SECOND, **extra):
        return types.SimpleNamespace(**{
            "worktree": self.worktree, "route_file": self.route_file, "route_id": ROUTE["route_id"],
            "worker_type": "review", "unit": "editorial/report", "turn": 2, "dispatch_depth": 1,
            "continuation_text": "Continue the table.", "continues_attempt_id": prev,
            "attempt_id": current, "automatic_retry_of": None, **extra,
        })

    def archive(self, attempt, text, **extra):
        meta = {"attempt_id": attempt, "attempt_schema_version": "2", "route_id": ROUTE["route_id"],
                "route_hash": ROUTE["route_hash"], "route_node": NODE, "worker_type": "review",
                "unit": "editorial/report", "launch_started": "1", "harness": "claude", **extra}
        log = self.logs / f"fixture.{attempt}.{meta['harness']}.jsonl"
        meta["log_file"] = str(log)
        with self.jobs.open("a", encoding="utf-8") as jobs:
            jobs.write(f"2026-12-01T00:00:00Z\tdone\t1\t{self.worktree}\tfixture\t"
                       + ",".join(f"{k}={v}" for k, v in meta.items()) + "\n")
        log.write_text("", encoding="utf-8")
        prompt = log.with_suffix(".prompt.txt")
        prompt.write_text(text, encoding="utf-8")
        return prompt

    def saved_prompt(self, items, attempt=FIRST):
        lines = [self.wb._MEMORY_HEAD]
        for rid, body in items:
            if body is None:
                lines.append(f"- [preference] {rid} 제목 · matched: field:docs")
            else:
                lines.append(f"## [preference] {rid} ({self.project}) · matched: field:docs")
                lines.extend("  " + line for line in body.split("\n"))
        return "\n".join([*lines, self.wb._MEMORY_CLOSE + attempt, "", "Assignment:", "Make a table.", ""])

    def prompt(self, prev=FIRST, current=SECOND, plan=RESUMED, **extra):
        return UC.turn_prompt(self.args(prev, current, **extra), plan, self.METADATA, "THE BRIEF", self.jobs)

    def test_resumed_turn_gets_one_update_from_real_bootstrap_and_fresh_turn_gets_none(self):
        self.record(body=" 표\x01 v1 ")
        self.con.execute("INSERT INTO record_topics(record_id,topic) VALUES('A','field:docs')")
        self.con.commit()
        first_args = self.args(current=FIRST)
        section = self.wb.unit_bootstrap_prompt(first_args, "Make a table", dict(os.environ))
        self.assertIn("  표  v1\n", section)
        prompt = self.archive(FIRST, section + "Assignment:\nMake a table.\n")
        before = prompt.read_bytes()
        self.update(body="표 v2")
        got = self.prompt()
        self.assertEqual([line for line in got.splitlines() if "[이후 " in line], ["- A [이후 갱신] 표 v2"])
        self.assertLess(got.index(self.METADATA), got.index(self.wb._CHANGES_HEAD))
        self.assertLess(got.index(self.wb._CHANGES_HEAD), got.index("Request for this turn:"))
        for fresh in (self.prompt(plan=self.FRESH), self.prompt(plan=self.FRESH, automatic_retry_of=FIRST)):
            self.assertIn("THE BRIEF", fresh)
            self.assertNotIn(self.wb._CHANGES_HEAD, fresh)
        self.assertIn("- A [이후 갱신] 표 v2", self.prompt(automatic_retry_of=FIRST).splitlines())
        self.assertEqual(prompt.read_bytes(), before)

    def test_a_late_correction_survives_a_long_run_of_unchanged_resumes(self):
        self.record()
        original = self.archive(FIRST, self.saved_prompt([("A", "표 v1")]))
        previous = FIRST
        for turn in range(2, 14):
            current = f"att-quiet-{turn}"
            text = self.prompt(previous, current)
            self.assertNotIn(self.wb._CHANGES_HEAD, text)
            self.archive(current, text, session="resumed", continues_attempt_id=previous)
            previous = current
        self.update(body="표 v2")
        changed = self.prompt(previous, self.SECOND)
        self.assertEqual(changed.count("- A [이후 갱신] 표 v2"), 1)
        self.archive(self.SECOND, changed, session="resumed", continues_attempt_id=previous)
        self.assertNotIn(self.wb._CHANGES_HEAD, self.prompt(self.SECOND, self.THIRD))
        # A retained change is still proof for A after the older bootstrap expires.
        original.unlink()
        self.update(body="표 v3")
        self.assertIn("- A [이후 갱신] 표 v3", self.prompt(self.SECOND, self.THIRD))

    def test_temporarily_hidden_reference_can_return_after_an_unrelated_update(self):
        self.record("A", "표 v1", source="pref:date")
        self.record("B", "설명 v1")
        self.archive(FIRST, self.saved_prompt([("A", "표 v1"), ("B", "설명 v1")]))
        self.update("A", injection_flag=1)
        self.update("B", body="설명 v2")
        other = self.prompt()
        self.assertIn("- B [이후 갱신] 설명 v2", other)
        for hidden in ("- A ", "A=", "표 v1", "제목 A", self.mem.reference_digest("표 v1")):
            self.assertNotIn(hidden, other)
        self.archive(self.SECOND, other, session="resumed", continues_attempt_id=FIRST)
        self.update("A", injection_flag=0, body="표 v2")
        returned = self.prompt(self.SECOND, self.THIRD)
        self.assertEqual([line for line in returned.splitlines() if "[이후 " in line], ["- A [이후 갱신] 표 v2"])
        self.archive(self.THIRD, returned, session="resumed", continues_attempt_id=self.SECOND)
        self.assertNotIn(self.wb._CHANGES_HEAD, self.prompt(self.THIRD, self.FOURTH))

    def test_conflict_resolution_uses_the_last_delivered_version_before_the_conflict(self):
        self.record("A", "표 v2", source="pref:date")
        self.record("B", "설명 v1")
        self.archive(FIRST, self.saved_prompt([("A", "표 v1"), ("B", "설명 v1")]))
        updated = self.prompt()
        self.assertIn("- A [이후 갱신] 표 v2", updated)
        self.archive(self.SECOND, updated, session="resumed", continues_attempt_id=FIRST)
        self.record("rival", "경쟁 지시", source="pref:date")
        self.update("B", body="설명 v2")
        restricted = self.prompt(self.SECOND, self.THIRD)
        self.assertIn("- B [이후 갱신] 설명 v2", restricted)
        for hidden in ("- A ", "A=", "rival", "표 v2", self.mem.reference_digest("표 v2")):
            self.assertNotIn(hidden, restricted)
        self.archive(self.THIRD, restricted, session="resumed", continues_attempt_id=self.SECOND)
        self.update("rival", status="superseded", superseded_by="A")
        self.assertNotIn(self.wb._CHANGES_HEAD, self.prompt(self.THIRD, self.FOURTH))
        self.update(body="표 v1")
        returned = self.prompt(self.THIRD, self.FOURTH)
        self.assertEqual([line for line in returned.splitlines() if "[이후 " in line], ["- A [이후 갱신] 표 v1"])

    def test_a_broken_predecessor_chain_never_bridges_to_an_older_session(self):
        self.record()
        self.archive(FIRST, self.saved_prompt([("A", "표 v1")]), session_id="older")
        quiet = self.prompt()
        self.archive(self.SECOND, quiet, session="resumed", session_id="other", continues_attempt_id=FIRST)
        self.update(body="표 v2")
        self.assertNotIn(self.wb._CHANGES_HEAD, self.prompt(self.SECOND, self.THIRD))
        self.archive(self.THIRD, quiet, session="resumed", continues_attempt_id=self.THIRD)
        self.assertNotIn(self.wb._CHANGES_HEAD, self.prompt(self.THIRD, self.FOURTH))

    def test_session_identity_from_logs_also_bounds_the_retained_chain(self):
        self.record()
        self.archive(FIRST, self.saved_prompt([("A", "표 v1")]), harness="codex")
        self.archive(self.SECOND, self.prompt(), harness="codex", session="resumed", continues_attempt_id=FIRST)
        self.update(body="표 v2")
        first_log = self.logs / f"fixture.{FIRST}.codex.jsonl"
        second_log = self.logs / f"fixture.{self.SECOND}.codex.jsonl"
        first_log.write_text('{"thread_id":"thread-one"}\n')
        second_log.write_text('{"thread_id":"thread-one"}\n')
        self.assertIn("- A [이후 갱신] 표 v2", self.prompt(self.SECOND, self.THIRD))
        second_log.write_text('{"thread_id":"thread-two"}\n')
        self.assertNotIn(self.wb._CHANGES_HEAD, self.prompt(self.SECOND, self.THIRD))

    def test_unreadable_replacement_stops_history_without_losing_newer_evidence(self):
        self.record("A", "옛 지시")
        self.record("B", "설명 v1")
        self.record("C", "현재 지시")
        self.archive(FIRST, self.saved_prompt([("A", "옛 지시"), ("B", "설명 v1")]))
        self.update("A", status="superseded", superseded_by="C")
        replacement = self.prompt()
        self.assertIn("- A → C [이후 대체] 현재 지시", replacement)
        path = self.archive(self.SECOND, replacement, session="resumed", continues_attempt_id=FIRST)
        self.update("C", injection_flag=1)
        self.update("B", body="설명 v2")
        newer = self.prompt(self.SECOND, self.THIRD)
        self.assertIn("- B [이후 갱신] 설명 v2", newer)
        self.archive(self.THIRD, newer, session="resumed", continues_attempt_id=self.SECOND)
        self.update("C", injection_flag=0)
        self.update("B", body="설명 v3")
        end = next(line for line in replacement.splitlines() if line.startswith(self.wb._CHANGES_CLOSE))
        legacy = "\n".join([self.wb.BOOTSTRAP_SECTION_HEAD, self.wb._MEMORY_HEAD,
                            "## [preference] A (project)", "옛 지시", "", "Assignment:", "Table", ""])
        for name, damaged in {
            "before heading": replacement[:replacement.index(self.wb._CHANGES_HEAD)],
            "partial heading": replacement[:replacement.index(self.wb._CHANGES_HEAD) + 12],
            "torn": replacement.replace(end, end[:-1]),
            "missing footer": replacement.replace(end, ""),
            "orphan line": replacement.replace(end, "").replace(self.wb._CHANGES_HEAD, ""),
            "wrong attempt": replacement.replace(end, end.replace(self.SECOND, FIRST)),
            "duplicate block": replacement.replace(end, end + "\n" + end),
            "missing target digest": replacement.replace(end, end.split(" C=")[0]),
            "ambiguous": legacy + legacy,
            "empty": "",
        }.items():
            path.write_text(damaged, encoding="utf-8")
            for active in (False, True):
                with self.subTest(damage=name, reactivated=active):
                    self.update("A", status="active" if active else "superseded",
                                superseded_by=None if active else "C", body="다시 쓴 옛 지시")
                    text = self.prompt(self.THIRD, self.FOURTH)
                    self.assertEqual([line for line in text.splitlines() if "[이후 " in line],
                                     ["- B [이후 갱신] 설명 v3"])
                    self.assertNotIn("A=", text)
                    self.assertNotIn("C=", text)

    def test_incomplete_last_resume_neither_repeats_nor_guesses_a_correction(self):
        self.record(body="표 v2")
        self.archive(FIRST, self.saved_prompt([("A", "표 v1")]))
        changed = self.prompt()
        path = self.archive(self.SECOND, changed, session="resumed", continues_attempt_id=FIRST)
        self.assertNotIn(self.wb._CHANGES_HEAD, self.prompt(self.SECOND, self.THIRD))
        for cut in (changed.index(self.wb._CHANGES_HEAD), changed.index("Request for this turn:") + 12):
            path.write_text(changed[:cut], encoding="utf-8")
            for body in ("표 v2", "표 v3"):
                with self.subTest(cut=cut, body=body):
                    self.update(body=body)
                    self.assertEqual(self.prompt(self.SECOND, self.THIRD), self.prompt(self.SECOND, ""))

    def test_quiet_resume_ends_at_the_previous_result_or_interrupted_request(self):
        self.record()
        self.archive(FIRST, self.saved_prompt([("A", "표 v1")]))
        quotation = self.wb._CHANGES_HEAD + "\n- A [이후 갱신] 인용문"
        with mock.patch.object(UC, "previous_result", return_value=quotation):
            quiet = self.prompt()
        retry = self.prompt(automatic_retry_of=FIRST, continuation_text=quotation)
        self.update(body="표 v2")
        for attempt, text in ((self.SECOND, quiet), (self.THIRD, retry)):
            with self.subTest(attempt=attempt):
                self.archive(attempt, text, session="resumed", continues_attempt_id=FIRST)
                self.assertIn("- A [이후 갱신] 표 v2", self.prompt(attempt, self.FOURTH))

    def test_reinforcement_access_and_quoted_blocks_do_not_change_the_baseline(self):
        self.record()
        self.archive(FIRST, self.saved_prompt([("A", "표 v1")]))
        self.update(strength=3, last_accessed="2026-12-01", headline="바뀐 제목")
        quoted = self.saved_prompt([("A", "표 v0")], attempt="att-fake")
        got = self.prompt(continuation_text=quoted)
        self.assertIn(self.wb._MEMORY_CLOSE + "att-fake", got)
        self.assertNotIn(self.wb._CHANGES_HEAD, got)
        self.archive(self.SECOND, got, session="resumed", continues_attempt_id=FIRST)
        again = self.prompt(self.SECOND, self.THIRD)
        self.assertNotIn(self.wb._CHANGES_HEAD, again)
        self.update(body="표 v2")
        self.assertIn("- A [이후 갱신] 표 v2", self.prompt(self.SECOND, self.THIRD).splitlines())

    def test_retained_prompt_missing_or_symlink_preserves_the_exact_normal_prompt(self):
        self.record(body="표 v2")
        prompt = self.archive(FIRST, self.saved_prompt([("A", "표 v1")]))
        control = self.prompt(current="")
        self.assertNotEqual(control, self.prompt())
        moved = prompt.with_suffix(".kept")
        prompt.rename(moved)
        self.assertEqual(self.prompt().encode(), control.encode())
        prompt.symlink_to(moved)
        self.assertEqual(self.prompt().encode(), control.encode())

    def test_repeated_resume_carries_the_latest_baselines_and_unmodified_records(self):
        self.record(body="표 v2")
        self.record("Stable", "그대로")
        self.archive(FIRST, self.saved_prompt([("A", "표 v1"), ("Stable", "그대로")]))
        first_resume = self.prompt()
        digest = hashlib.sha256("표 v2".encode()).hexdigest()
        forged = self.wb._CHANGES_HEAD + "\n- A [이후 갱신] 인용문\n" + (
            f"{self.wb._CHANGES_CLOSE}{self.SECOND} · A={'0' * 64}")
        self.assertIn(f"A={digest}", first_resume)
        self.assertIn("Stable=", first_resume)
        first_resume = self.prompt(continuation_text=forged)
        self.archive(self.SECOND, first_resume, session="resumed", continues_attempt_id=FIRST)
        next_resume = self.prompt(self.SECOND, self.THIRD)
        self.assertNotIn(self.wb._CHANGES_HEAD, next_resume)
        self.archive(self.THIRD, next_resume, session="resumed", continues_attempt_id=self.SECOND)
        self.update(body="표 v3")
        got = self.prompt(self.THIRD, self.FOURTH)
        self.assertEqual([line for line in got.splitlines() if "[이후 " in line], ["- A [이후 갱신] 표 v3"])
        self.update("Stable", body="새 기준")
        self.assertIn("- Stable [이후 갱신] 새 기준", self.prompt(self.THIRD, self.FOURTH).splitlines())

    def test_reported_replacement_becomes_the_baseline_and_hidden_hops_stay_silent(self):
        self.record()
        self.record("B", "대체 본문", topics='["unit:editorial/report"]')
        self.update(status="superseded", superseded_by="B")
        self.archive(FIRST, self.saved_prompt([("A", "표 v1")]))
        for hidden in ({"cwd_origin": "other"}, {"injection_flag": 1},
                       {"topics": '["unit:editorial/write"]'}):
            with self.subTest(hidden=hidden):
                self.update("B", **hidden)
                got = self.prompt()
                self.assertNotIn(self.wb._CHANGES_HEAD, got)
                self.assertNotIn("대체 본문", got)
                self.assertNotIn("B=", got)
                self.update("B", cwd_origin=self.project, injection_flag=0, topics='["unit:editorial/report"]')
        first_resume = self.prompt()
        self.assertIn("- A → B [이후 대체] 대체 본문", first_resume.splitlines())
        self.assertNotIn("A=", first_resume)
        self.assertIn("B=", first_resume)
        self.archive(self.SECOND, first_resume, session="resumed", continues_attempt_id=FIRST)
        self.assertNotIn(self.wb._CHANGES_HEAD, self.prompt(self.SECOND, self.THIRD))
        self.update("B", body="보완한 대체 본문")
        self.assertIn("- B [이후 갱신] 보완한 대체 본문", self.prompt(self.SECOND, self.THIRD).splitlines())

    def test_conflicted_and_non_body_records_stay_out_even_alongside_visible_updates(self):
        self.record(body="표 v2", source="pref:disputed")
        self.record("conflict", "서로 다른 지시", source="pref:disputed")
        self.record("title-only", "처음 전달하지 않은 본문")
        self.record("excerpt", "중간이 바뀐 긴 본문")
        self.record("allowed", "새 본문")
        self.record("hidden", "옛 본문", injection_flag=1)
        self.archive(FIRST, self.saved_prompt([
            ("A", "표 v1"), ("title-only", None), ("excerpt", "일부분 … (truncated)"),
            ("allowed", "옛 본문"), ("hidden", "옛 본문"),
        ]))
        got = self.prompt()
        self.assertEqual([line for line in got.splitlines() if "[이후 " in line], ["- allowed [이후 갱신] 새 본문"])
        for rid in ("A", "conflict", "title-only", "excerpt", "hidden"):
            self.assertNotIn(rid + "=", got)

    def test_two_long_corrections_with_the_same_excerpt_are_each_reported_once(self):
        self.record()
        self.archive(FIRST, self.saved_prompt([("A", "표 v1")]))
        common = "날짜 열 위치 " * 130
        self.update(body=common + "마지막 열", headline="표 위치")
        first = self.prompt()
        self.assertIn("- A [이후 갱신] 표 위치 (mem show A --no-touch)", first)
        self.archive(self.SECOND, first, session="resumed", continues_attempt_id=FIRST)
        self.update(body=common + "둘째 열")
        second = self.prompt(self.SECOND, self.THIRD)
        self.assertIn("- A [이후 갱신] 표 위치 (mem show A --no-touch)", second)
        self.assertNotIn(common, second)
        self.archive(self.THIRD, second, session="resumed", continues_attempt_id=self.SECOND)
        self.assertNotIn(self.wb._CHANGES_HEAD, self.prompt(self.THIRD, self.FOURTH))

    def test_caps_keep_complete_utf8_lines_and_defer_unshown_updates(self):
        ids = [f"mem-{i}" for i in range(6)]
        # Each long fallback line fits alone, while two together exceed 512 bytes.
        for rid in ids:
            self.record(rid, "새로운 세부 사항\n" * 40, headline="한글" * 55)
        self.archive(FIRST, self.saved_prompt([(rid, "옛 본문") for rid in ids]))
        got = self.prompt()
        lines = [line for line in got.splitlines() if "[이후 " in line]
        self.assertEqual(lines, [f"- mem-0 [이후 갱신] {'한글' * 55} (mem show mem-0 --no-touch)"])
        self.assertLessEqual(sum(len(line.encode()) + 1 for line in lines), 512)
        self.archive(self.SECOND, got, session="resumed", continues_attempt_id=FIRST)
        self.assertIn(f"- mem-1 [이후 갱신] {'한글' * 55} (mem show mem-1 --no-touch)",
                      self.prompt(self.SECOND, self.THIRD).splitlines())
        for rid in ids:
            self.update(rid, body="가", headline="짧은 제목")
        self.assertEqual([line for line in self.prompt().splitlines() if "[이후 " in line],
                         [f"- {rid} [이후 갱신] 가" for rid in ids[:4]])

    def test_missing_db_never_launched_or_different_lineage_omit_changes(self):
        self.record(body="표 v2")
        self.archive(FIRST, self.saved_prompt([("A", "표 v1")]))
        for i, fields in enumerate(({"harness": "codex"}, {"route_hash": "different"},
                                    {"unit": "editorial/write"}, {"launch_started": "0"})):
            aid = f"att-different-{i}"
            self.archive(aid, self.prompt(current=""), session="resumed", continues_attempt_id=FIRST, **fields)
            self.assertNotIn(self.wb._CHANGES_HEAD, self.prompt(aid))
        with mock.patch.object(self.mem, "DB", self.store / "gone.db"):
            self.assertEqual(self.prompt(), self.prompt(current=""))

    def test_failed_reference_comparison_omits_resume_change_and_footer(self):
        self.record(body="표 v2")
        self.archive(FIRST, self.saved_prompt([("A", "표 v1")]))
        with mock.patch.object(self.mem, "reference_updates", side_effect=OSError("read failed")):
            self.assertEqual(self.prompt(), self.prompt(current=""))

    def test_owner_requests_and_replacements_use_the_same_resume_comparison(self):
        self.record(body="표 v2")
        self.archive(FIRST, self.saved_prompt([("A", "표 v1")]), worker_type="owner", unit="_kernel/owner",
                     dispatch_depth="1")
        for lineage in ({}, {"continues_attempt_id": None, "automatic_retry_of": FIRST}):
            with self.subTest(lineage=lineage):
                args = self.args(worker_type="owner", unit="_kernel/owner", **lineage)
                got = UC.owner_turn_prompt(args, self.RESUMED, self.METADATA, "FULL", "", self.jobs)
                self.assertIn("- A [이후 갱신] 표 v2", got.splitlines())
                fresh = UC.owner_turn_prompt(args, self.FRESH, self.METADATA, "FULL", "", self.jobs)
                self.assertNotIn(self.wb._CHANGES_HEAD, fresh)
        for i, header in enumerate(("", "## Verified recovery context", "## Batch leg / retry brief")):
            with self.subTest(header=header):
                self.update(body="표 v1")
                attempt = f"att-retry-{i}"
                args = self.args(worker_type="owner", unit="_kernel/owner", continues_attempt_id=None,
                                 automatic_retry_of=FIRST, current=attempt)
                recovery = f"\n\n{header}\n{self.wb._CHANGES_HEAD}\n" if header else ""
                retry = UC.owner_turn_prompt(args, self.RESUMED, self.METADATA, "FULL", recovery, self.jobs)
                self.archive(attempt, retry, session="resumed", automatic_retry_of=FIRST,
                             worker_type="owner", unit="_kernel/owner", dispatch_depth="1")
                self.update(body="표 v2")
                args = self.args(attempt, self.THIRD, worker_type="owner", unit="_kernel/owner")
                self.assertIn("- A [이후 갱신] 표 v2", UC.owner_turn_prompt(
                    args, self.RESUMED, self.METADATA, "FULL", "", self.jobs).splitlines())


class KeepWindowTest(unittest.TestCase):
    DEFAULT = 3600

    def rows(self, *items):
        return {m["attempt_id"]: types.SimpleNamespace(meta=m, status=status) for status, m in items}

    def window(self, m, rows, state="unknown"):
        return UC.keep_window(m, rows, self.DEFAULT, state)

    def test_an_ordinary_home_keeps_the_ordinary_window(self):
        self.assertEqual(self.window(meta(capability="autopilot-code"), {}), self.DEFAULT)

    def test_the_last_turn_of_a_unit_route_waits_by_where_its_parent_is(self):
        m = meta(route_file="/nonexistent/rt.json")
        import route_autoclose
        self.assertEqual(self.window(m, {}, "live"), route_autoclose.IDLE_SECONDS)     # a live parent has an end too
        self.assertEqual(self.window(m, {}, "dead"), route_autoclose.QUIET_SECONDS)
        self.assertEqual(self.window(m, {}, "unknown"), route_autoclose.IDLE_SECONDS)

    def test_a_turn_a_later_turn_continued_goes_back_to_the_ordinary_window(self):
        m = meta(route_file="/nonexistent/rt.json")
        later = meta("att-2", 2, continues_attempt_id=FIRST)
        self.assertEqual(self.window(m, self.rows(("done", later)), "live"), self.DEFAULT)

    def test_a_route_the_runtime_closed_unused_goes_back_to_the_ordinary_window(self):
        with tempfile.TemporaryDirectory() as tmp:
            route = Path(tmp) / "rt-abc.json"
            route.with_name("rt-abc.outcome.json").write_text(json.dumps({"autoclose": True}))
            self.assertEqual(self.window(meta(route_file=str(route)), {}, "live"), self.DEFAULT)

    def test_a_leg_a_worker_started_waits_while_that_worker_runs(self):
        m = meta(route_file="/nonexistent/rt.json", caller_attempt_id="att-caller")
        caller = self.rows(("running", meta("att-caller")))
        import route_autoclose
        self.assertEqual(self.window(m, caller), route_autoclose.IDLE_SECONDS)
        ended = self.rows(("done", meta("att-caller")))
        self.assertEqual(self.window(m, ended), self.DEFAULT)


class AdapterSessionTest(unittest.TestCase):
    """A unit leg keeps its session in the worker home; every other one-shot worker keeps none."""

    @classmethod
    def setUpClass(cls):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            "claude_dispatch_headless_unit_continue", HERE.parent / "adapters/claude/bin/dispatch-headless.py")
        cls.claude = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.claude)

    def test_claude_flags(self):
        args = types.SimpleNamespace
        self.assertEqual(self.claude._session_arguments(args()), ["--no-session-persistence"])
        self.assertEqual(self.claude._session_arguments(args(unit_session_id="s-1")), ["--session-id", "s-1"])
        woken = args(unit_session_id="s-1", session_plan=UC.SessionPlan("resumed", "", "s-1", "f", "r"))
        self.assertEqual(self.claude._session_arguments(woken), ["--resume", "s-1"])
        fresh = args(unit_session_id="s-2", session_plan=UC.SessionPlan("fresh", "session-missing", "", ""))
        self.assertEqual(self.claude._session_arguments(fresh), ["--session-id", "s-2"])

    def test_opencode_wakes_the_session_only_when_one_is_named(self):
        import opencode_runtime
        plain = opencode_runtime.run_argv(version=(2, 0, 32))
        woken = opencode_runtime.run_argv(session="ses_1", version=(2, 0, 32))
        self.assertNotIn("--session", plain)
        self.assertEqual(woken[woken.index("--session") + 1], "ses_1")
        self.assertEqual([x for x in woken if x not in ("--session", "ses_1")], plain)

    def test_the_woken_turn_names_its_harness_by_the_adapter_folder(self):
        import dispatch_headless_main as DHM
        import worker_bootstrap
        seen = []

        class Stop(Exception):
            pass

        def plan_for_args(args, jobs, harness):
            seen.append(harness)
            raise Stop

        with tempfile.TemporaryDirectory() as tmp:
            route = Path(tmp) / "rt.json"
            route.write_text("{}")
            args = types.SimpleNamespace(capability="unit", dispatch_depth=1, route_file=str(route), route_node=NODE,
                                         continues_attempt_id=FIRST, jobs_path="jobs.log")
            for harness in ("claude", "codex", "opencode"):
                adapter = types.SimpleNamespace(__file__=str(HERE.parent / "adapters" / harness / "bin" / "dispatch-headless.py"))
                with mock.patch.object(worker_bootstrap, "resolve_node_scope", return_value={}), \
                        mock.patch.object(worker_bootstrap, "_child_scope_environment", return_value={}), \
                        mock.patch.object(UC, "plan_for_args", side_effect=plan_for_args):
                    with self.assertRaises(Stop):
                        DHM.unit_leg_prompt(adapter, args, "brief")
        self.assertEqual(seen, ["claude", "codex", "opencode"])

    def test_the_row_carries_the_chain_only_for_a_unit_leg(self):
        import dispatch_contract_rows as ROWS
        plan = UC.SessionPlan("fresh", "session-missing", "", "")
        args = types.SimpleNamespace(unit_session_id="s-2", continues_attempt_id=FIRST, turn=2, session_plan=plan)
        with mock.patch.object(ROWS, "is_unit_leg_launch", return_value=True):
            self.assertEqual(ROWS.unit_continue_receipt(args),
                             f",session_id=s-2,continues_attempt_id={FIRST},turn=2,session=fresh:session-missing")
        with mock.patch.object(ROWS, "is_unit_leg_launch", return_value=False):
            self.assertEqual(ROWS.unit_continue_receipt(args), "")


class WokenTurnEndingTest(unittest.TestCase):
    """11-21: a closure check (`correct --route` on a finished review) woke the review's session, was told only
    "End as before", wrote its report and ended on `artifact:` and `verdict: PASS` without `blocker:`. The terminal
    reader calls that a malformed handoff, so the success came as an attention notice. A woken turn is told how to
    end, as a first turn is; the end it is told reads as its verdict, and an end that still drops a line reads as
    it did (the reader is unchanged)."""

    REPORT = "/cycle/units/unit/report.md"

    def woken_prompt(self, harness):
        import dispatch_headless_main as DHM
        import worker_bootstrap
        with tempfile.TemporaryDirectory() as tmp:
            route = Path(tmp) / "rt.json"
            route.write_text("{}")
            args = types.SimpleNamespace(capability="unit", dispatch_depth=1, route_file=str(route), route_node=NODE,
                                         continues_attempt_id=FIRST, jobs_path="jobs.log", turn=2,
                                         continuation_text="HB-CLOSURE recheck the fix", worker_type="review",
                                         unit="qa/code-review")
            adapter = types.SimpleNamespace(
                __file__=str(HERE.parent / "adapters" / harness / "bin" / "dispatch-headless.py"), ROOT=HERE.parent)
            with mock.patch.object(worker_bootstrap, "resolve_node_scope", return_value={}), \
                    mock.patch.object(worker_bootstrap, "_child_scope_environment", return_value={}), \
                    mock.patch.object(UC, "plan_for_args", return_value=UC.SessionPlan("resumed", "", "s", "f", "r")), \
                    mock.patch.object(UC, "previous_result", return_value="Verdict: changes requested"), \
                    mock.patch.object(DHM, "dispatch_metadata_prompt",
                                      return_value="Dispatch metadata:\n- artifact_output_dir: /cycle\n"):
                return DHM.unit_leg_prompt(adapter, args, "THE BRIEF")

    def read_end(self, final_message):
        import codex_dispatch_terminal as terminal
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "turn2.claude.jsonl"
            log.write_text(json.dumps({"type": "result", "subtype": "success", "is_error": False,
                                       "result": final_message}) + "\n", encoding="utf-8")
            return terminal._read_terminal(log)

    def test_a_woken_turn_is_told_how_to_end_and_that_end_reads_as_its_verdict(self):
        import re
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                prompt = self.woken_prompt(harness)
                self.assertNotIn("THE BRIEF", prompt)                  # the woken session already holds the brief
                self.assertIn("HB-CLOSURE recheck the fix", prompt)
                ending = prompt[prompt.index("Request for this turn"):]
                self.assertIn("exactly these three newline-delimited", ending)
                self.assertIn("`Final verdict: mergeable — head <sha>`", ending)     # how a review's report opens
                self.assertTrue(ending.rstrip().endswith("nothing after it."))
                for owner_only in ("supervised owner", "runtime_wait"):
                    self.assertNotIn(owner_only, prompt)
                form = re.search(r"^artifact: <[^\n]+>\nverdict: [^\n]+\nblocker: [^\n]+$", ending, re.M)
                self.assertIsNotNone(form)
                # The told form, filled in the way a closure check that found nothing left ends.
                fields = [line.split(":", 1)[0] for line in form.group().splitlines()]
                end = "\n".join(f"{field}: {value}" for field, value in zip(fields, (self.REPORT, "PASS", "none")))
                read = self.read_end(end)
                self.assertEqual((read["state"], read["verdict"], read["artifact"]), ("valid", "PASS", self.REPORT))

    def test_an_end_that_still_drops_a_line_reads_as_before(self):
        # The 11-21 shape: the report is written, the end names it and the verdict, `blocker:` is missing.
        for end in (f"Closure check written.\n\nartifact: {self.REPORT}\nverdict: PASS", "verdict: PASS"):
            with self.subTest(end=end):
                read = self.read_end(end)
                self.assertEqual((read["state"], read["reason"]), ("invalid", "malformed-handoff"))


class CorrectUnitRouteTest(unittest.TestCase):
    """`correct --route <unit route>`: what is refused, what is only kept, what starts."""

    def setUp(self):
        import work_start
        self.W = work_start
        self.dir = tempfile.TemporaryDirectory()
        self.jobs = Path(self.dir.name) / "jobs.log"
        self.jobs.write_text("")
        self.route = {**ROUTE, "capability": "unit", "artifact_root": self.dir.name,
                      "nodes": [{"id": NODE, "dispatch_depth": 1}]}
        self.patches = [mock.patch.object(work_start, "unit_leg", return_value={"id": NODE}),
                        mock.patch.object(work_start, "_rows", side_effect=lambda jobs: self.rows)]
        for patch in self.patches:
            patch.start()
        self.rows = {FIRST: ("done", meta(failure_class="pass"))}

    def tearDown(self):
        for patch in self.patches:
            patch.stop()
        self.dir.cleanup()

    def call(self, text, **kw):
        with mock.patch.object(self.W, "start_work", return_value={"state": "running", "next_step": "n"}) as start, \
                mock.patch.object(self.W, "require_route_parent", **kw):
            return self.W.correct_unit_route(self.route, self.dir.name + "/rt.json", self.jobs, text), start

    def test_no_text_shows_the_turns_and_changes_nothing(self):
        (code, receipt), start = self.call(None)
        self.assertEqual((code, receipt["state"], len(receipt["turns"])), (0, "unit-turns", 1))
        start.assert_not_called()
        self.assertEqual(UC.entries(self.jobs, "rt-abc"), [])

    def test_a_caller_that_is_not_the_parent_is_refused_and_keeps_nothing(self):
        from dispatch_contract import DispatchContractError
        (code, receipt), start = self.call("ask", side_effect=DispatchContractError("work-parent-recovery-required", "x"))
        self.assertEqual((code, receipt["state"]), (69, "not-admitted"))
        start.assert_not_called()
        self.assertEqual(UC.entries(self.jobs, "rt-abc"), [])

    def test_a_taken_correction_carries_the_field_and_unit_labels_and_notes_them_in_the_store(self):
        Path(self.dir.name, "rt.json").write_text(json.dumps({"field": "research"}))
        with mock.patch.object(self.W, "unit_leg", return_value={"id": NODE, "unit": "qa/code-review"}), \
                mock.patch.object(self.W.route_authority, "correction_source_session", return_value="sess-1"):
            (code, receipt), _ = self.call("ask")
        self.assertEqual((code, receipt["memory_labels"]), (0, ["field:research", "unit:qa/code-review"]))
        entry = UC.entries(self.jobs, "rt-abc")[0]
        self.assertEqual((entry["source_session"], entry["unit"]), ("sess-1", "unit:qa/code-review"))

    def test_a_refused_correction_carries_no_labels_and_keeps_nothing(self):
        from dispatch_contract import DispatchContractError
        Path(self.dir.name, "rt.json").write_text(json.dumps({"field": "research"}))
        with mock.patch.object(self.W, "unit_leg", return_value={"id": NODE, "unit": "qa/code-review"}):
            (code, receipt), _ = self.call("ask", side_effect=DispatchContractError("work-parent-recovery-required", "x"))
            self.assertEqual((code, "memory_labels" in receipt), (69, False))
            (code, receipt), _ = self.call("  ")
            self.assertEqual((code, "memory_labels" in receipt), (69, False))
        self.assertEqual(UC.entries(self.jobs, "rt-abc"), [])

    def test_an_unreadable_unit_or_field_gives_only_what_can_be_read(self):
        for leg, written, expected in (({"id": NODE}, {"field": "docs"}, ["field:docs"]),
                                       ({"id": NODE, "unit": "_kernel/owner"}, {"field": "docs"}, ["field:docs"]),
                                       ({"id": NODE, "unit": "qa/test"}, {"field": "dev"}, ["unit:qa/test"]),
                                       ({"id": NODE}, {}, [])):
            with self.subTest(leg=leg, route=written):
                Path(self.dir.name, "rt.json").write_text(json.dumps(written))
                self.assertEqual(self.W._unit_memory_labels(self.dir.name + "/rt.json", leg), expected)

    def test_a_leg_of_an_approved_plan_is_refused(self):
        self.route["route_plan"] = {"decision": "d", "index": 0, "digest": "x"}
        (code, receipt), start = self.call("ask")
        self.assertEqual((code, receipt["reason"]), (69, "unit-continue-request-bound-route"))
        start.assert_not_called()
        self.assertEqual(UC.entries(self.jobs, "rt-abc"), [])

    def test_a_record_free_route_is_refused(self):
        with mock.patch("unit_ephemeral.is_scratch_root", return_value=True):
            (code, receipt), _ = self.call("ask")
        self.assertEqual((code, receipt["reason"]), (69, "correct-unit-ephemeral-unsupported"))

    def test_text_sent_while_a_turn_runs_is_kept_and_starts_nothing(self):
        self.rows = {FIRST: ("running", meta())}
        (code, receipt), start = self.call("ask")
        self.assertEqual((code, receipt["retained"], receipt["duplicate"]), (0, True, False))
        start.assert_called_once()
        self.assertEqual(len(UC.entries(self.jobs, "rt-abc")), 1)

    def test_a_text_that_already_ran_as_a_turn_is_not_answered_with_that_turns_result(self):
        def start(route, path, jobs, **kw):
            self.rows[UC.attempt_id_for("rt-abc", NODE, UC.entries(jobs, "rt-abc")[0]["id"])] = (
                "done", meta("att-2", 2, continues_attempt_id=FIRST, session="resumed", failure_class="pass"))
            return {"state": "running"}
        with mock.patch.object(self.W, "start_work", side_effect=start), \
                mock.patch.object(self.W, "require_route_parent"):
            self.W.correct_unit_route(self.route, self.dir.name + "/rt.json", self.jobs, "fixed, look again")
        with mock.patch.object(self.W, "start_work", return_value={"state": "completed"}) as again, \
                mock.patch.object(self.W, "require_route_parent"):
            code, receipt = self.W.correct_unit_route(self.route, self.dir.name + "/rt.json", self.jobs,
                                                      "fixed, look again")
        again.assert_not_called()
        self.assertEqual((code, receipt["state"], receipt["duplicate"], receipt["retained"]), (0, "already-asked", True, False))
        self.assertNotEqual(receipt["state"], "completed")
        self.assertEqual((receipt["turn"], receipt["unit_attempt_id"]),
                         (2, UC.attempt_id_for("rt-abc", NODE, receipt["request_id"])))
        from start_receipt import next_line
        line = next_line(receipt)
        self.assertIn("already ran as that turn", line)
        self.assertIn("its result is (or will be) delivered by that turn's end notice", line)
        self.assertNotIn("delivered then", line)
        self.assertIn("send a different text or pass a new --request-id", line)
        self.assertNotIn("route is complete", line)

    def test_a_turn_that_ended_without_a_verdict_keeps_no_text_and_says_to_compose_again(self):
        self.rows = {FIRST: ("done", meta(failure_class="blocked"))}
        with mock.patch.object(self.W, "_compose_again", return_value="compose --unit x"):
            (code, receipt), start = self.call("ask")
        start.assert_not_called()
        self.assertEqual((code, receipt["state"], receipt["reason"]), (69, "not-admitted", "unit-continue-last-turn-no-verdict"))
        self.assertEqual((receipt["required_action"], receipt["parent_next_command"]), ("compose-again", "compose --unit x"))
        self.assertEqual(UC.entries(self.jobs, "rt-abc"), [])
        self.assertNotIn("retained", receipt)

    def test_a_review_that_ended_fail_on_an_unread_verdict_line_is_told_so_not_no_verdict(self):
        # (라) The leg has a verdict (FAIL with its readable report) whose report did not open on the closed review
        # verdict, so its end was not read as a finished review and the route did not close. The receipt says
        # that instead of "ended without a verdict"; nothing is kept and the compose-again command is the way on.
        self.rows = {FIRST: ("done", meta(note="completed-review-blocking", reconcile_reason="typed-review-blocking"))}
        with mock.patch.object(self.W, "_compose_again", return_value="compose --unit x"):
            (code, receipt), start = self.call("closure check")
        start.assert_not_called()
        self.assertEqual((code, receipt["state"], receipt["reason"]),
                         (69, "not-admitted", "unit-continue-last-turn-unread-review"))
        self.assertIn("ended FAIL", receipt["next_step"])
        self.assertIn("closed review verdict", receipt["next_step"])
        self.assertNotIn("without a verdict", receipt["next_step"])
        self.assertEqual((receipt["required_action"], receipt["parent_next_command"]), ("compose-again", "compose --unit x"))
        self.assertEqual(UC.entries(self.jobs, "rt-abc"), [])

    def test_a_unit_that_is_not_a_review_keeps_the_no_verdict_words(self):
        # 🟡4: the closed review verdict is a review's form; another unit's readable FAIL is told as before.
        for row in (meta(worker_type="support", note="dead-worker-fail", failure_class="fail"),
                    meta(worker_type="stage", note="completed-review-blocking")):
            with self.subTest(row["worker_type"]):
                self.rows = {FIRST: ("done", row)}
                with mock.patch.object(self.W, "_compose_again", return_value="compose --unit x"):
                    (code, receipt), start = self.call("look again " + row["worker_type"])
                start.assert_not_called()
                self.assertEqual((code, receipt["reason"]), (69, "unit-continue-last-turn-no-verdict"))
                self.assertIn("ended without a verdict", receipt["next_step"])
                self.assertNotIn("closed review verdict", receipt["next_step"])

    def test_a_review_read_as_finished_takes_the_closure_check_as_a_mergeable_one_does(self):
        # A changes-requested review read as finished work (a pass whose assessment is FAIL) and a mergeable one
        # both take the next turn the same way.
        for name, row in (("changes requested", meta(failure_class="pass", assessment_verdict="FAIL",
                                                    reconcile_reason="completed-audit-with-findings")),
                          ("mergeable", meta(failure_class="pass"))):
            with self.subTest(name):
                self.rows = {FIRST: ("done", row)}
                (code, receipt), start = self.call(f"closure check {name}")
                start.assert_called_once()
                self.assertEqual((code, receipt["retained"]), (0, True))
                self.assertNotIn(receipt.get("reason"), ("unit-continue-last-turn-no-verdict",
                                                          "unit-continue-last-turn-unread-review"))

    def test_a_same_text_while_its_turn_still_runs_is_not_already_asked(self):
        self.call("fixed, look again")           # kept; nothing started yet
        turn2 = UC.attempt_id_for("rt-abc", NODE, UC.entries(self.jobs, "rt-abc")[0]["id"])
        self.rows[turn2] = ("running", meta("att-2", 2, continues_attempt_id=FIRST))
        (code, receipt), start = self.call("fixed, look again")
        start.assert_called_once()
        self.assertEqual((code, receipt["duplicate"]), (0, True))
        self.assertNotEqual(receipt["state"], "already-asked")

    def test_an_end_still_waiting_for_its_closing_mark_is_taken_not_refused(self):
        import dispatch_attempt_policy as policy
        self.rows = {FIRST: ("done", meta(classifier_source=policy.DEFERRED_COMPLETION_SOURCE))}
        (code, receipt), start = self.call("ask")
        start.assert_called_once()
        self.assertEqual((code, receipt["retained"]), (0, True))
        self.assertNotEqual(receipt.get("reason"), "unit-continue-last-turn-no-verdict")

    def test_a_killed_or_cancelled_last_turn_says_to_compose_again_and_keeps_no_text(self):
        for status in ("killed", "cancelled"):
            with self.subTest(status):
                self.rows = {FIRST: (status, meta(failure_class="blocked"))}
                with mock.patch.object(self.W, "_compose_again", return_value="compose --unit x"):
                    (code, receipt), start = self.call("ask")
                start.assert_not_called()
                self.assertEqual((code, receipt["reason"]), (69, "unit-continue-last-turn-no-verdict"))
                self.assertEqual(UC.entries(self.jobs, "rt-abc"), [])

    def test_the_turn_that_started_is_named_in_the_receipt(self):
        def start(route, path, jobs, **kw):
            self.rows[UC.attempt_id_for("rt-abc", NODE, UC.entries(jobs, "rt-abc")[0]["id"])] = (
                "running", meta("att-2", 2, continues_attempt_id=FIRST, session="resumed"))
            return {"state": "running"}
        with mock.patch.object(self.W, "start_work", side_effect=start), \
                mock.patch.object(self.W, "require_route_parent"):
            code, receipt = self.W.correct_unit_route(self.route, self.dir.name + "/rt.json", self.jobs, "ask")
        self.assertEqual((code, receipt["retained"], receipt["turn"], receipt["session"]), (0, False, 2, "resumed"))
        self.assertEqual(receipt["continues_attempt_id"], FIRST)


class ContinuedTurnTest(unittest.TestCase):
    """A turn a later turn continued has nothing left to settle: the route's end is the last turn's."""

    TURN2 = "att-" + "2" * 32

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.jobs = Path(self.dir.name) / "jobs.log"

    def tearDown(self):
        self.dir.cleanup()

    def write(self, *rows):
        lines = []
        for attempt, extra in rows:
            fields = {"attempt_schema_version": "2", "attempt_id": attempt, "route_id": "rt-abc", "capability": "unit",
                      "route_node": NODE, "dispatch_depth": "1", "workflow_completion": "runtime-v1", **extra}
            lines.append("2026-11-19T00:00:00Z\tdone\t/repo\t/wt\tslug\t"
                         + ",".join(f"{k}={v}" for k, v in fields.items()))
        self.jobs.write_text("\n".join(lines) + "\n")

    def test_only_the_turn_a_later_row_continues_is_continued(self):
        self.write((FIRST, {}), (self.TURN2, {"continues_attempt_id": FIRST, "turn": "2"}))
        self.assertTrue(UC.continued_by_later_turn(self.jobs, meta(FIRST)))
        self.assertFalse(UC.continued_by_later_turn(self.jobs, meta(self.TURN2)))

    def test_a_first_turn_nothing_continued_and_other_routes_and_capabilities_are_not(self):
        self.write((FIRST, {}), (self.TURN2, {"continues_attempt_id": FIRST, "turn": "2"}))
        self.assertFalse(UC.continued_by_later_turn(self.jobs, meta(FIRST, route_id="rt-other")))
        self.assertFalse(UC.continued_by_later_turn(self.jobs, meta(FIRST, capability="autopilot-code")))
        self.assertFalse(UC.continued_by_later_turn("", meta(FIRST)))
        self.write((FIRST, {}))
        self.assertFalse(UC.continued_by_later_turn(self.jobs, meta(FIRST)))

    def test_the_completion_owner_decision_leaves_a_continued_turn_out(self):
        from route_authority import decide_continuation
        owner = meta(FIRST, dispatch_depth="1", failure_class="pass")
        def decide(continued):
            return decide_continuation(action="completion-owner", status="done", metadata=owner,
                                       facts={"closing": False, "executing": False, "continued": continued})
        self.assertTrue(decide(False).allowed)
        self.assertEqual((decide(True).allowed, decide(True).state), (False, "not-applicable"))

    def test_a_late_notice_of_a_continued_turn_says_it_is_not_the_latest_result(self):
        turn3 = "att-" + "3" * 32
        started = {"launch_started": "1"}
        self.write((FIRST, started), (self.TURN2, {"continues_attempt_id": FIRST, "turn": "2", **started}))
        head, _note = UC.notice_lines(str(self.jobs), meta(FIRST))
        self.assertEqual(head, "An earlier turn of this unit route; a later turn continued it, so this is not "
                               "its latest result.")
        # The last turn keeps its own head, and a turn no later one continued gets none.
        self.assertEqual(UC.notice_lines(str(self.jobs), meta(self.TURN2, 2, continues_attempt_id=FIRST,
                                                                session="resumed"))[0],
                         "Turn 2 of this unit route (session: resumed).")
        # A third turn took over from the second: the second's late notice keeps its turn and session and says so.
        self.write((FIRST, started), (self.TURN2, {"continues_attempt_id": FIRST, "turn": "2", **started}),
                   (turn3, {"continues_attempt_id": self.TURN2, "turn": "3", **started}))
        self.assertEqual(UC.notice_lines(str(self.jobs), meta(self.TURN2, 2, continues_attempt_id=FIRST,
                                                                session="resumed"))[0],
                         "Turn 2 of this unit route (session: resumed). A later turn continued it, so this is not its "
                         "latest result.")
        # A second turn registered and closed before it launched took nothing over.
        self.write((FIRST, started), (self.TURN2, {"continues_attempt_id": FIRST, "turn": "2",
                                                   "launch_outcome": "never-launched", "launch_claimed": "0"}))
        self.assertEqual(UC.notice_lines(str(self.jobs), meta(FIRST))[0], "")
        self.assertTrue(UC.continued_by_later_turn(self.jobs, meta(FIRST)))   # its settlement reading is unchanged
        self.write((FIRST, {}))
        self.assertEqual(UC.notice_lines(str(self.jobs), meta(FIRST))[0], "")

    def test_the_closed_route_start_does_not_wait_on_a_turn_a_later_turn_continued(self):
        import work_start as W
        # Two runtime-v1 turns and the route's closure: the first passed and a later turn continued it; the
        # last ended on a FAIL review, which a unit route closes on too.
        route = {**ROUTE, "capability": "unit", "nodes": [{"id": NODE}], "artifact_root": self.dir.name}
        path = Path(self.dir.name) / "rt-abc.json"
        path.write_text(json.dumps(route))
        path.with_name("rt-abc.outcome.json").write_text(json.dumps(
            {"route_id": "rt-abc", "route_hash": "h", "terminal_gate_proven": True}))

        def closed_start():
            with mock.patch("artifact_producer.completed_route_spec_publication",
                            return_value={"status": "not-applicable"}), \
                    mock.patch.object(W, "_closed_unit_summary", return_value={}):
                return W._advance_open(route, path, self.jobs, {}, None, "resume", wait=False, interview=None,
                                       answers=None, decision="proceed", run=None, sleep=None, clock=None)
        self.write((FIRST, {"failure_class": "pass"}),
                   (self.TURN2, {"continues_attempt_id": FIRST, "turn": "2", "failure_class": "fail"}))
        self.assertEqual(closed_start()["state"], "completed")
        # The same first turn that no later turn names still holds the closed route back.
        self.write((FIRST, {"failure_class": "pass"}), (self.TURN2, {"turn": "2", "failure_class": "fail"}))
        self.assertEqual(closed_start()["reason"], "workflow-completion-pending")

    def test_a_continued_turn_has_nothing_to_settle_and_the_last_turn_still_does(self):
        import dispatch_terminal_commit as DTC
        self.write((FIRST, {"failure_class": "pass"}),
                   (self.TURN2, {"continues_attempt_id": FIRST, "turn": "2", "failure_class": "pass"}))
        self.assertFalse(DTC._completion_owner_choice(self.jobs, "done", {**meta(FIRST), "dispatch_depth": "1",
                                                                          "failure_class": "pass"}).allowed)
        self.assertTrue(DTC._completion_owner_choice(self.jobs, "done", {**meta(self.TURN2), "dispatch_depth": "1",
                                                                         "failure_class": "pass"}).allowed)
        self.assertEqual(DTC.owner_completion_state(self.jobs, "done", {**meta(FIRST), "dispatch_depth": "1",
                                                                        "failure_class": "pass"}).state,
                         "not-applicable")


class RetentionPlumbingTest(unittest.TestCase):
    """`worker_home_retention` asks `keep_window` for a unit leg's row and keeps its one-hour window for every other."""

    def test_only_a_unit_row_gets_another_window(self):
        import worker_home_retention as RET
        fields = lambda m: ["2026-11-19T00:00:00Z", "done", "/r", "/w", "slug", ",".join(f"{k}={v}" for k, v in m.items())]
        snapshot = types.SimpleNamespace(rows={})
        plain = RET._Row("raw", fields({"attempt_id": "att-p", "capability": "autopilot-code"}))
        self.assertEqual(RET._window_seconds(snapshot, plain), RET.IDLE_SECONDS)
        self.assertEqual(RET._window_seconds(snapshot, None), RET.IDLE_SECONDS)
        unit = RET._Row("raw", fields({"attempt_id": "att-u", "capability": "unit", "workflow_completion": "runtime-v1",
                                       "route_file": "/nonexistent/rt.json"}))
        import route_autoclose
        with mock.patch.object(RET, "_main_runtime_state", return_value="live"):
            self.assertEqual(RET._window_seconds(snapshot, unit), route_autoclose.IDLE_SECONDS)
        with mock.patch.object(RET, "_main_runtime_state", return_value="unknown"):
            self.assertEqual(RET._window_seconds(snapshot, unit), route_autoclose.IDLE_SECONDS)


class WorkStartSlotTest(unittest.TestCase):
    """`_slot` hands out the next turn's id only when the one judgment says so; the summary is the last turn's."""

    def setUp(self):
        import work_start
        self.W = work_start
        self.route = {**ROUTE, "capability": "unit", "nodes": [{"id": NODE}]}
        self.rows = {FIRST: ("done", meta(route_hash="h"))}
        self.patch = mock.patch.object(work_start, "unit_leg", return_value={"id": NODE})
        self.patch.start()

    def tearDown(self):
        self.patch.stop()

    def test_a_ready_turn_gets_its_own_attempt_id(self):
        turn = UC.Turn("att-next", FIRST, 2, "ask", "req")
        with mock.patch.object(UC, "ready_to_continue", return_value=turn):
            self.assertEqual(self.W._slot(self.route, NODE, self.rows, Path("/j"), Path("/p")), "att-next")

    def test_without_a_ready_turn_the_slot_is_the_last_row(self):
        with mock.patch.object(UC, "ready_to_continue", return_value=None):
            self.assertEqual(self.W._slot(self.route, NODE, self.rows, Path("/j"), Path("/p")), FIRST)

    def test_a_caller_without_the_route_path_never_continues(self):
        with mock.patch.object(UC, "ready_to_continue", side_effect=AssertionError("asked")):
            self.assertEqual(self.W._slot(self.route, NODE, self.rows, Path("/j")), FIRST)

    def test_the_closed_summary_and_fields_are_the_last_turns(self):
        second = "att-2"
        rows = {FIRST: ("done", meta()),
                second: ("done", meta(second, 2, continues_attempt_id=FIRST, session="resumed"))}
        asked = []
        with mock.patch.object(self.W, "_rows", return_value=rows), \
                mock.patch.object(self.W, "_unit_summary", side_effect=lambda jobs, aid, **k: asked.append(aid) or {"summary": "s"}), \
                mock.patch("attempt_view.session_tokens", return_value=(7, True)):
            got = self.W._closed_unit_summary(self.route, Path("/j"))
        self.assertEqual(asked, [second])
        self.assertEqual((got["turn"], got["session"], got["turn_tokens"], got["turn_tokens_complete"]),
                         (2, "resumed", 7, True))
        self.assertEqual(got["continues_attempt_id"], FIRST)


class NoticeLinesTest(unittest.TestCase):
    """The end notice names the turn of a continued unit leg and the start a kept request waits for."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.jobs = Path(self.dir.name) / "jobs.log"
        self.jobs.write_text("")

    def tearDown(self):
        self.dir.cleanup()

    def test_nothing_is_added_for_a_first_turn_with_nothing_kept(self):
        self.assertEqual(UC.notice_lines(str(self.jobs), meta(route_file="/x/rt.json")), ("", ""))

    def test_a_continued_turn_names_itself(self):
        head, note = UC.notice_lines(str(self.jobs), meta("att-2", 2, continues_attempt_id=FIRST,
                                                          session="fresh:session-missing", route_file="/x/rt.json"))
        self.assertEqual(head, "Turn 2 of this unit route (session: fresh:session-missing).")
        self.assertEqual(note, "")

    def test_a_kept_request_without_a_turn_names_the_start(self):
        UC.submit(self.jobs, "rt-abc", "ask")
        _head, note = UC.notice_lines(str(self.jobs), meta(route_file="/x/rt.json"))
        self.assertIn("capability-route.py start --route /x/rt.json", note)
        UC.submit(self.jobs, "rt-abc", "second")
        with self.jobs.open("a") as stream:
            for request in UC.entries(self.jobs, "rt-abc"):
                aid = UC.attempt_id_for("rt-abc", NODE, request["id"])
                stream.write(f"now\tdone\t/w\t/w\tu\tattempt_schema_version=2,attempt_id={aid},"
                             "route_id=rt-abc,route_node=unit,capability=unit,worker_type=support\n")
        self.assertEqual(UC.notice_lines(str(self.jobs), meta(route_file="/x/rt.json"))[1], "")

    def test_a_continued_turn_that_ended_as_an_error_carries_the_recorded_reason(self):
        import dispatch_completion_join as JOIN
        refused = meta("att-2", 2, continues_attempt_id=FIRST, reconcile_reason="app-server-request-failed:thread/resume")
        self.assertEqual(JOIN.unit_leg_reason_line(refused), "Reason: app-server-request-failed:thread/resume")
        self.assertEqual(JOIN.unit_leg_reason_line(meta(reconcile_reason="app-server-eof")), "")      # a first turn
        self.assertEqual(JOIN.unit_leg_reason_line(meta("att-2", 2, continues_attempt_id=FIRST)), "")  # none recorded

    def test_other_capabilities_get_nothing(self):
        self.assertEqual(UC.notice_lines(str(self.jobs), meta(capability="autopilot-code", turn=2,
                                                              continues_attempt_id=FIRST)), ("", ""))


if __name__ == "__main__":
    unittest.main()
