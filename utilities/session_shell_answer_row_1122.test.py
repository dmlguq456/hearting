"""11-22 ("그 질문 사항은 왜 답변줄이 안뜨지?"): a registered question the panel shows keeps its choices and its answer
row while the shared answer-wait observation is missing or incomplete.

The panel took a question it already showed to have left its session's waits whenever the shared observation did not
list it, also when there was no observation to list it (the copy past its display time, the producer's failure record):
an open registered question then read `closed` (`닫힘`) with neither its choices nor its answer row. Now only a complete
observation that leaves it out closes it; without one it stands as its own request says, and an answer sent before the
next observation is refused with one line saying why, the typed answer kept. The question is registered through the
real `register_message` in a private state root (fixtures/message_questions.py) and observed by the producer's own pass;
no window, process or model is used.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
from collections import Counter
import json
import subprocess
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]
import human_wait_state as waits  # noqa: E402
import session_shell as shell  # noqa: E402

SID = "native-question-session"
CHOICES = ["first choice", "second choice", "third choice"]
TEXT = "\n".join("synthetic question line %d" % n for n in range(1, 15))

EDITOR = r"""
const assert=require('node:assert/strict'),create=require(process.argv[1]);
const rows=JSON.parse(process.argv[2]),out=[];
const b=create({changed(){},action(){},answer:async()=>({state:'submitted'})});
for(const data of rows){
  b.update(data.questions,data.help,data.block);b.enter();
  out.push(b.detail({budget:24,columns:122}).map(r=>r.map(p=>p.text).join('')));b.leave();
}
console.log(JSON.stringify(out));
"""


class AnswerRowWithoutObservationTest(unittest.TestCase):
    def setUp(self):
        from fixtures.message_questions import MessageQuestionFixture
        self.fixture = MessageQuestionFixture()
        self.f = self.fixture.__enter__()
        self.addCleanup(self.fixture.__exit__, None, None, None)
        self.signal, _ = self.f.ask(sid=SID, text=TEXT, choices=CHOICES, recommended=0)
        self.assertTrue(waits._refresh_cache())          # the producer's own pass lists it

    def board(self, retained=(), now=None):
        view = waits.cached_view(request=False, now=now) or {}
        return shell.session_questions("claude", SID, view=view, retained=retained)

    def project(self, retained=()):
        import session_tidy
        with mock.patch.object(session_tidy, "prompt_display", return_value={"received": []}):
            return shell.panel_projection("claude", SID, columns=59, rows=30, state="working",
                                          retained_questions=list(retained), popup_columns=126)

    def drawn(self, *projections):
        if not self.f.node:
            self.skipTest("the session shell editor needs node")
        result = subprocess.run([self.f.node, "-e", EDITOR, str(ROOT / "utilities/session-shell/block-input.cjs"),
                                 json.dumps([{key: data[key] for key in ("questions", "help", "block")}
                                             for data in projections])],
                                capture_output=True, text=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def assert_answerable_with_choices(self, rows):
        self.assertEqual([row["id"] for row in rows], [self.signal["id"]])
        self.assertIs(rows[0]["answerable"], True, rows[0])
        question = rows[0]["questions"][0]
        self.assertEqual(question["choices"], CHOICES)
        self.assertIs(question["free_text"], True)

    def test_a_shown_question_stands_with_its_choices_while_the_observation_is_missing_or_failed(self):
        shown = self.board()
        self.assert_answerable_with_choices(shown)
        retained = [{"id": row["id"], "revision": row["revision"]} for row in shown]
        # The copy past its display time (`questions` then says the observation is not available yet).
        later = time.time() + waits._DISPLAY_TTL + 20
        self.assertIsNone(waits.cached_view(request=False, now=later))
        self.assert_answerable_with_choices(self.board(retained, now=later))
        # The producer's own failure record: a fresh copy with no waits, not complete.
        self.assertTrue(waits.publish_cache({"items": [], "complete": False, "observed_at": time.time(),
                                             "health": [{"source": "producer", "state": "unknown"}]}))
        self.assert_answerable_with_choices(self.board(retained))
        # Never shown before the observation went: nothing to keep (the next pass lists it).
        self.assertEqual(self.board(), [])
        # A complete observation that leaves it out still closes it here (spec E9 rule 54 (e)).
        self.assertTrue(waits.publish_cache({"items": [], "complete": True, "observed_at": time.time()}))
        closed = self.board(retained)
        self.assertIs(closed[0]["answerable"], False)
        self.assertEqual(closed[0]["reason"], "retained-display-no-longer-current")

    def gap(self):
        """The producer's own failure record: a fresh copy with no waits, not complete."""
        self.assertTrue(waits.publish_cache({"items": [], "complete": False, "observed_at": time.time(),
                                             "health": [{"source": "producer", "state": "unknown"}]}))

    def test_a_question_that_ended_during_the_gap_does_not_stand_as_an_open_one(self):
        shown = self.board()
        retained = [{"id": row["id"], "revision": row["revision"]} for row in shown]
        self.gap()
        self.assert_answerable_with_choices(self.board(retained))
        # Its session withdraws it (`questions close`) beside a second one: the old request is gone,
        # the new one is listed at once (12-08).
        second, _ = self.f.ask(sid=SID, text="a second question", choices=["x", "y"])
        waits.close_message("claude", SID, self.f.seat("claude", SID).key, shown[0]["id"])
        self.assertEqual([row["id"] for row in self.board(retained) if row.get("answerable") is True],
                         [second["id"]])
        # Or the session's own input answers it (a choice's number typed in the session) and closes it.
        self.assertTrue(waits._refresh_cache())
        again = self.board()
        retained = [{"id": row["id"], "revision": row["revision"]} for row in again]
        self.gap()
        self.assert_answerable_with_choices_of(self.board(retained), again[0]["id"])
        seat = self.f.seat("claude", SID)
        import session_tidy
        self.assertTrue(waits.close_signal(seat.key, sequence=session_tidy.read_prompt_seq(seat),
                                           harness="claude", session_id=SID, answer="2"))
        self.assertFalse([row for row in self.board(retained) if row.get("answerable") is True])

    def assert_answerable_with_choices_of(self, rows, question_id):
        self.assertEqual([row["id"] for row in rows], [question_id])
        self.assertIs(rows[0]["answerable"], True, rows[0])

    def test_an_incomplete_observation_that_lists_it_as_stale_does_not_make_it_answerable(self):
        view = waits.cached_view(request=False)
        shown = self.board()
        retained = [{"id": row["id"], "revision": row["revision"]} for row in shown]
        listed = [dict(item, stale=True) for item in view["items"] if item.get("id") == self.signal["id"]]
        self.assertEqual(len(listed), 1)
        self.assertTrue(waits.publish_cache({"items": listed, "complete": False, "observed_at": time.time(),
                                             "health": [{"source": "producer", "state": "unknown"}]}))
        rows = self.board(retained)
        self.assertEqual([(row["id"], row["answerable"]) for row in rows], [(self.signal["id"], False)])
        self.assertEqual(rows[0]["reason"], "retained-display-no-longer-current")

    def test_the_popup_keeps_the_choices_and_the_answer_row_across_the_gap(self):
        first = self.project()
        retained = [{"id": item["id"], "revision": item["revision"]} for item in first["questions"]]
        self.assertTrue(waits.publish_cache({"items": [], "complete": False, "observed_at": time.time(),
                                             "health": [{"source": "producer", "state": "unknown"}]}))
        gap = self.project(retained)
        for rows in self.drawn(first, gap):
            self.assertTrue(any(row.startswith("› ") for row in rows), "\n".join(rows))
            self.assertEqual(sum(1 for row in rows if "choice" in row and row.strip()[:1] in "▶123"), 3, "\n".join(rows))
            self.assertFalse(any("closed" in row for row in rows), "\n".join(rows))

    def test_an_answer_before_the_next_observation_says_why_and_goes_after_it(self):
        retained = self.board()
        binding = {"harness": "claude", "sid": SID}
        request = {"question_id": self.signal["id"], "revision": retained[0]["revision"],
                   "answers": {"message-response": ["second choice", "one space only"]}}
        self.assertTrue(waits.publish_cache({"items": [], "complete": False, "observed_at": time.time(),
                                             "health": [{"source": "producer", "state": "unknown"}]}))
        refused = shell._block_answer(binding, request)
        self.assertEqual(refused, {"ok": False, "reason": "not sent · reading the waits · Enter again or answer below"})
        envelope = waits.read_selected_request({"id": self.signal["id"], "harness": "claude", "session_id": SID})
        self.assertEqual(envelope["state"], "open")
        self.assertTrue(waits._refresh_cache())
        sent = shell._block_answer(binding, request)
        self.assertTrue(sent["ok"], sent)
        self.assertEqual(sent["state"], "submitted")

    def test_a_panel_reads_each_question_file_once_and_shares_request_lineage(self):
        import dispatch_seat_handover as handover
        import peer_obligations
        import peer_request
        import session_tidy

        other, _ = self.f.ask(sid=SID, text="a second question", choices=CHOICES)
        self.assertTrue(waits._refresh_cache())
        mine = {"harness": "claude", "session_id": SID}
        theirs = {"harness": "codex", "session_id": "fixture-recipient"}
        request_ids = []
        for n in range(2):
            request_id = peer_request.reserve(mine, theirs, title=f"Fixture request {n}")
            peer_request.commit_open(request_id, str(n) * 32)
            request_ids.append(request_id)
        handover.publish_lineage_rows()

        question_file = waits._questions_path("claude", SID)
        target_files = {waits._cache_path(), question_file}
        opened = Counter()
        real_open = Path.open

        def count_open(path, *args, **kwargs):
            if path in target_files:
                opened[path] += 1
            return real_open(path, *args, **kwargs)

        with mock.patch.object(Path, "open", count_open), \
             mock.patch.object(handover, "_readable_lineage_signature",
                               wraps=handover._readable_lineage_signature) as lineage, \
             mock.patch.object(handover, "_build_compact_lineage_graph",
                               wraps=handover._build_compact_lineage_graph) as compact, \
             mock.patch.object(peer_obligations, "ObligationStore", wraps=peer_obligations.ObligationStore) as store, \
             mock.patch.object(peer_obligations, "peer_state_root", side_effect=AssertionError("reloaded peer module")):
            projected = self.project()
            self.assertEqual(set(row["id"] for row in projected["questions"]), {self.signal["id"], other["id"]})
            self.assertEqual(set(row["id"] for row in projected["panel"]["requests"]), set(request_ids))
            self.assertEqual(opened, Counter({path: 1 for path in target_files}))
            # (12-30: the published relation rows answer the questions too, so no ledger is read for either)
            compact.assert_called_once()
            lineage.assert_not_called()
            store.assert_called_once_with(self.f.root)

        # An unreadable new generation cannot retain a question's old ownership.
        ledgers = session_tidy.state_root() / "sessions"
        ledgers.mkdir(parents=True, exist_ok=True)
        broken = ledgers / "fixture.jsonl"
        broken.mkdir()
        self.assertEqual(self.project()["questions"], [])
        broken.rmdir()
        self.assertEqual(len(self.project()["questions"]), 2)
        broken.write_text(json.dumps({"event": "succession", "source": "tidy-clear",
                                      "harness": "claude", "from": SID, "sid": "fixture-successor",
                                      "ts": time.time()}) + "\n")
        broken.chmod(0o600)
        # The seat went on and this session ended: the next collection lists the questions as the new one's (12-23).
        ended = self.f.peer.steward_marker_path("claude", SID)
        ended.parent.mkdir(parents=True, exist_ok=True)
        ended.write_text(json.dumps({"harness": "claude", "session_id": SID,
                                     "session_end": {"reason": "exit", "at": time.time()}}))
        self.assertTrue(waits._refresh_cache())
        successor = self.project()
        self.assertEqual(successor["questions"], [])
        self.assertEqual(successor["panel"]["requests"], [])

    def test_next_panel_reads_new_answers_and_recovers_missing_or_partial_files(self):
        first = self.project()["questions"]
        self.assert_answerable_with_choices(first)
        ref = {"id": self.signal["id"], "harness": "claude", "session_id": SID}
        sent = self.f.submit(waits.read_selected_request(ref), text=CHOICES[1])
        self.assertEqual(sent["state"], "submitted", sent)
        receipt = self.project()["questions"][0]
        self.assertEqual((receipt["answerable"], receipt["request_state"], receipt["sent"]),
                         (False, "submitted", [CHOICES[1]]))

        projection = waits._cache_path()
        question_file = waits._questions_path("claude", SID)
        current_projection = json.loads(projection.read_text())
        current_questions = json.loads(question_file.read_text())
        projection.unlink()
        self.assertEqual(self.project()["questions"], [])
        waits._write(projection, current_projection)
        question_file.write_text('{"schema_version":1,')
        self.assertEqual(self.project()["questions"], [])
        waits._write(question_file, current_questions)
        self.assertEqual(self.project()["questions"][0]["request_state"], "submitted")

    def test_submission_during_a_panel_read_checks_a_question_closed_since_that_read(self):
        question_id = self.signal["id"]
        retained = self.project()["questions"][0]
        request = {"question_id": question_id, "revision": retained["revision"],
                   "answers": {"message-response": [CHOICES[0]]}}
        read = waits.PanelQuestionReads.read
        refused = []

        def close_after_read(reader, loader, path):
            value = read(reader, loader, path)
            if path == waits._questions_path("claude", SID) and not refused:
                waits.close_message("claude", SID, self.f.seat("claude", SID).key, question_id)
                refused.append(shell._block_answer({"harness": "claude", "sid": SID}, request))
            return value

        with mock.patch.object(waits.PanelQuestionReads, "read", close_after_read):
            self.assert_answerable_with_choices(self.project()["questions"])
        self.assertEqual([result["ok"] for result in refused], [False])
        self.assertIsNone(self.f.record(self.signal))
        self.assertEqual(self.project()["questions"], [])


if __name__ == "__main__":
    unittest.main()
