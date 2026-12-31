"""The QUESTIONS board as the person reads it: one count, who/what/route/when, no silent hiding."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../../run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import unittest
import sys
import json
import os
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tools.fleet.explorer import live
from tools.fleet.explorer.frame import draw
from tools.fleet.explorer.live import _question_records, build_view_model
from tools.fleet.explorer.state import NavState, reduce
from tools.fleet.explorer.view_model import ExplorerViewModel

NOW = 1_762_000_000.0
HOUR = 3600
PRIVATE = "PRIVATE-QUESTION-BODY-SENTINEL"


def _sessions():
    rows = [{"tag": "b6", "harness": "claude", "repo": "hearting", "pane": "w1:p3",
             "model": ["opus", "fam_opus"], "effort": "xhigh"},
            {"tag": "34", "harness": "codex", "repo": "hearting", "pane": "w2:p1",
             "model": None, "effort": None}]
    index = {"b6": {"sid": "sid-b6", "session": {"harness": "claude"}, "ids": ["sid-b6"]},
             "34": {"sid": "sid-34", "session": {"harness": "codex"}, "ids": ["sid-34", "sid-old"]}}
    return rows, index


_ROUTES = [{"id": "rt-454aff269a3d2452", "title": "v4 jobslog readers", "state": "working",
            "repo": "hearting"}]


def _items():
    return [
        {"id": "S2:rt-454aff269a3d2452:frame-review:1", "source": "S2", "kind": "human gate",
         "route_id": "rt-454aff269a3d2452", "node": "frame-review", "since": NOW - 26 * 60,
         "stale": "current", "harness": "claude", "session_id": "sid-b6", "owner_state": "live",
         "question": PRIVATE},
        {"id": "S3:att-successor", "source": "S3", "kind": "blocked owner",
         "route_id": "rt-18cee3b07abdc802", "since": NOW - 5 * HOUR, "stale": "current",
         "harness": "codex", "session_id": "sid-34", "owner_state": "successor",
         "registered_harness": "codex", "registered_session_id": "sid-old"},
        {"id": "S2:rt-old:run-authorization:1", "source": "S2", "kind": "human gate",
         "route_id": "rt-928af3a564f61fdc", "node": "run-authorization",
         "since": NOW - 27 * 24 * HOUR, "stale": "older", "fold": "older",
         "harness": "claude", "session_id": "sid-gone", "owner_state": "unknown",
         "cwd": "/synthetic/hearting"},
        {"id": "S3:att-ownerless", "source": "S3", "kind": "blocked owner",
         "route_id": "rt-9a5f6d169b619df1", "since": NOW - 2 * 24 * HOUR, "stale": "older",
         "fold": "ownerless", "harness": "codex", "session_id": "01a186b9-aaaa-bbbb",
         "owner_state": "none", "cwd": "/synthetic/hearting"},
    ]


def _board():
    rows, index = _sessions()
    waits = {"items": _items(), "complete": True, "total": 2, "older": 2, "ownerless": 1,
             "health": []}
    questions, summary = _question_records({"answer_waits": waits}, rows, index, NOW,
                                           routes=_ROUTES, resolver=lambda _cwd: "hearting")
    vm = ExplorerViewModel.from_mapping({"questions": questions, "routes": _ROUTES,
                                         "sessions": [], "system": {"answer_waits": summary}})
    return questions, summary, vm


def _text(vm, state, cols=168):
    return draw(vm, state, cols, 60, beat=1).text_rows()


class OneCount(unittest.TestCase):
    def test_overview_status_line_counts_the_same_current_waits_as_the_questions_tab(self):
        snapshot = {
            "sessions": [{"harness": "claude", "session_id": "sid-a", "session_tag": "a1",
                          "cwd": "/synthetic/repo", "liveness": "idle"}],
            "project_of": lambda _cwd: "repo",
            "answer_waits": {"items": [
                {"id": f"S2:current-{n}", "source": "S2", "kind": "human gate", "since": 900,
                 "stale": "current", "harness": "claude", "session_id": "sid-a"} for n in range(3)
            ] + [
                {"id": f"S3:older-{n}", "source": "S3", "kind": "blocked owner", "since": 10,
                 "stale": "older", "harness": "claude", "session_id": "sid-a"} for n in range(6)
            ], "total": 3, "older": 6, "complete": True, "health": []},
            "resources": [], "jobs": [],
        }
        vm = build_view_model(snapshot, now=1000)
        self.assertEqual(len(vm.questions), 9)
        overview = _text(vm, NavState(), 140)
        self.assertIn("◑ to answer 3", overview[-1])
        self.assertNotIn("9 question", "\n".join(overview))
        board = _text(vm, NavState(view="QUESTIONS", title="QUESTIONS"), 140)
        self.assertIn("│ ◑ to answer 3 ─", "\n".join(board))
        self.assertIn("older waits 6", "\n".join(board))
        self.assertIn("◑ to answer 3 · older waits 6", board[-1])

    def test_an_unobserved_board_is_never_counted_as_zero_on_the_first_screen(self):
        vm = build_view_model({"sessions": [], "resources": [], "jobs": [],
                               "answer_waits": {"items": [], "total": 0, "older": 0,
                                                "complete": False,
                                                "health": [{"source": "cache", "state": "failed"}]}})
        self.assertIn("◑ to answer ?", _text(vm, NavState(), 140)[-1])


class SentAnswer(unittest.TestCase):
    def test_a_sent_answer_is_a_dim_row_in_no_count_and_raises_no_session(self):
        # Rule 5 (11-14): the person's answer is on its way (``answer: sent``): Fleet and the shell
        # say the same — listed as sent while it travels, waiting on no one, counted nowhere.
        snapshot = {
            "sessions": [{"harness": "claude", "session_id": "sid-a", "session_tag": "a1",
                          "cwd": "/synthetic/repo", "liveness": "idle"}],
            "project_of": lambda _cwd: "repo",
            "answer_waits": {"items": [
                {"id": "S4:sent", "source": "S4", "kind": "message", "since": 900,
                 "stale": "current", "harness": "claude", "session_id": "sid-a", "answer": "sent"},
            ], "total": 0, "older": 0, "complete": True, "health": []},
            "resources": [], "jobs": [],
        }
        vm = build_view_model(snapshot, now=1000)
        self.assertEqual([(q["id"], q["sent"]) for q in vm.questions], [("S4:sent", True)])
        self.assertTrue(all(not row.get("ask") for row in vm.sessions))
        board = _text(vm, NavState(view="QUESTIONS", title="QUESTIONS"), 140)
        joined = "\n".join(board)
        self.assertIn("│ ◑ to answer 0 ─", joined)
        row = next(line for line in board if "[a1]" in line)
        self.assertIn("✓", row)
        self.assertIn("answer sent · ", row)
        self.assertNotIn("◑ [a1]", row)
        self.assertIn("◑ to answer 0", _text(vm, NavState(), 140)[-1])
        # Beside a question still open, only that one counts and raises its session.
        snapshot["answer_waits"]["items"].append(
            {"id": "S4:open", "source": "S4", "kind": "message", "since": 950,
             "stale": "current", "harness": "claude", "session_id": "sid-a"})
        snapshot["answer_waits"]["total"] = 1
        vm = build_view_model(snapshot, now=1000)
        self.assertEqual(sorted((q["id"], q["sent"]) for q in vm.questions),
                         [("S4:open", False), ("S4:sent", True)])
        self.assertEqual([row.get("ask") for row in vm.sessions], ["answer needed"])
        self.assertIn("│ ◑ to answer 1 ─", "\n".join(_text(vm, NavState(view="QUESTIONS", title="QUESTIONS"), 140)))


class EachRow(unittest.TestCase):
    def test_row_names_who_answers_what_is_asked_its_route_and_since_when(self):
        questions, _summary, vm = _board()
        self.assertTrue(all("question" not in item and "choices" not in item for item in questions))
        text = "\n".join(_text(vm, NavState(view="QUESTIONS", title="QUESTIONS")))
        self.assertNotIn(PRIVATE, text)
        self.assertIn("[b6]", text)
        # One line per wait: who answers, the session's MODEL words, what is asked, how long.
        row = next(line for line in text.splitlines() if "[b6]" in line)
        self.assertIn("claude opus xhigh │ frame plan review · v4 jobslog readers", row)
        self.assertRegex(row, r"26m\s*│?\s*$")
        self.assertRegex(next(line for line in text.splitlines() if "[34]" in line), r"5h 0m")
        for gone in ("KIND", "WAITING  ", "route:", "since:", "pane:", "answer:"):
            self.assertNotIn(gone, text)

    def test_successor_and_ownerless_waits_say_who_can_answer(self):
        questions, summary, vm = _board()
        by_id = {item["id"]: item for item in questions}
        self.assertEqual(by_id["S3:att-successor"]["registered"], "session sid-old")
        ownerless = by_id["S3:att-ownerless"]
        self.assertEqual((ownerless["marker"], ownerless["project"], ownerless["owner_sid"]),
                         ("◌", "hearting", "01a186b9"))
        self.assertEqual(summary["ownerless"], 1)
        text = "\n".join(_text(vm, NavState(view="QUESTIONS", title="QUESTIONS")))
        self.assertIn("older waits 2 (no session to take it 1)", text)
        self.assertIn("taken over · blocked work needs direction", text)
        self.assertIn("◌ [··]", text)
        self.assertIn("no session to take it · blocked work needs direction", text)

        def unfolded(tag):
            state, _ = reduce(NavState(view="QUESTIONS", title="QUESTIONS"),
                              {"type": "click", "action": ("question.open", tag, None)})
            return "\n".join(_text(vm, state))
        self.assertIn("[34] taken over · originally session sid-old", unfolded("S3:att-successor"))
        self.assertIn("original session ended (01a186b9)", unfolded("S3:att-ownerless"))
        self.assertIn("session sid-gone · not in the Fleet list",
                      unfolded("S2:rt-old:run-authorization:1"))


    def test_a_successor_in_another_seat_names_the_original_seat(self):
        rows, index = _sessions()
        item = dict(_items()[1], registered_session_id="sid-b6")
        questions, _ = _question_records({"answer_waits": {"items": [item], "complete": True,
                                                           "total": 1, "older": 0, "health": []}},
                                         rows, index, NOW)
        self.assertEqual((questions[0]["session_tag"], questions[0]["registered"]), ("34", "[b6]"))


class OlderWaits(unittest.TestCase):
    def test_older_waits_are_listed_marked_and_folded_only_by_the_person(self):
        _questions, _summary, vm = _board()
        state = NavState(view="QUESTIONS", title="QUESTIONS")
        frame = draw(vm, state, 168, 60, beat=1)
        rows = frame.text_rows()
        heading = next(y for y, row in enumerate(rows) if "│ 2 OLDER WAITS" in row)
        self.assertIn("hide", rows[heading])
        self.assertTrue(any(hit.y == heading and hit.action == ("question.older.toggle",)
                            for hit in frame.hits))
        older = next(y for y, row in enumerate(rows) if "run-authorization gate check" in row)
        self.assertGreater(older, heading)
        age_x = rows[older].index("27d 0h")
        self.assertEqual(frame.cells[older][age_x][1], "g_idle")      # lvl_y: the yellow age
        folded, _ = reduce(state, {"type": "click", "action": ("question.older.toggle",)})
        text = "\n".join(_text(vm, folded))
        self.assertNotIn("run-authorization", text)
        self.assertIn("│ 2 OLDER WAITS (no session to take it 1)  show", text)


class NoResponseRoutes(unittest.TestCase):
    def _routes(self, liveness):
        view = {"nodes": [{"id": "execute", "state": "reconciling", "unit": "dev/backend",
                           "harness": "codex"}],
                "execution_topology": "staged", "capability": "autopilot-code",
                "cwd": "/synthetic/repo", "slug": "owner"}
        if liveness:
            view["liveness"] = liveness
        slot = {"view": view, "record": {"result": None, "slug": "owner"}, "jobs": [],
                "sessions": []}
        with patch.object(live, "_collect_routes", return_value={"rt-quiet": slot}):
            routes, _nodes = live._route_records({"resources": []}, [], {},
                                                 lambda _cwd: "repo", 1000)
        return routes

    def test_route_reader_verdict_unknown_reads_no_response_and_is_not_open(self):
        self.assertEqual(self._routes(None)[0]["state"], "working")
        routes = self._routes("unknown")
        self.assertEqual(routes[0]["state"], "stale")
        self.assertEqual(routes[0]["worker"][2][0][0], "no work running")
        vm = ExplorerViewModel.from_mapping({"routes": routes, "sessions": [], "repos": [],
                                             "system": {}})
        table = _text(vm, NavState(view="ROUTES", title="ROUTES"), 140)
        self.assertIn("no response", "\n".join(table))
        self.assertIn("0 open · no response 1 · 0 stopped", table[-1])
        overview = _text(vm, NavState(), 140)
        self.assertIn("route 0 │ no response 1", overview[-1])


class DrawnAnswerRules(unittest.TestCase):
    def setup_question(self, harness="codex", **extra):
        ref = {"id": "S4:synthetic", "harness": harness, "session_id": "synthetic-session",
               "request_id": "synthetic-request", "question_id": "q"}
        question = {"id": "q", "question": "합성 질문", "recommended": 1, "is_other": True,
                    "choices": [{"value": f"v{n}", "label": f"항목 {n}"} for n in (1, 2, 3)], **extra}
        envelope = {"kind": "question", "state": "open", "harness": harness, "questions": [question],
                    "support": {"supported": True}, "native_ref": {"transport": "hearting-message-answer"}}
        row = {"id": ref["id"], "tag": ref["id"], "ref": ref, "kind": "question", "h": harness,
               "session_tag": "a1", "source": "S4", "wait": "1m"}
        vm = ExplorerViewModel(questions=(row,), system={"answer_waits": {"total": 1, "complete": True}})
        state = NavState(view="QUESTIONS", title="QUESTIONS", folds=(("qsel:QUESTIONS", ref["id"]),),
                         question_overlay={"ref": ref, "detail": envelope, "draft": None, "state": "open",
                                           "editing": False, "pending": False})
        return state, vm

    def sequence(self, keys, *, reducer=reduce, harness="codex", **extra):
        state, vm = self.setup_question(harness, **extra)
        for key in keys:
            if key == "click-write":
                event = {"type": "click", "action": ("question.edit", "q")}
            elif key == "click-3":
                event = {"type": "click", "action": ("question.choice", "q", "v3")}
            else:
                event = {"type": "key", "key": key, "tabs": ["QUESTIONS", "OVERVIEW"]}
            state, _ = reducer(state, event)
        rows = draw(vm, state, 100, 35).text_rows()
        marks = [n for n in (1, 2, 3) if any(f"▶ {n}  항목 {n}" in line for line in rows)]
        before = state
        state, effects = reducer(state, {"type": "key", "key": "enter",
                                          "question_refs": [row["ref"] for row in vm.questions]})
        payload = next((effect[2]["answers"]["q"] for effect in effects if effect[0] == "questions.submit"), None)
        return marks, payload, state, before, rows

    def test_marks_match_submissions_for_all_harnesses(self):
        cases = [([], [], None), (["2"], [2], ["v2"]), (["text:가나"], [], ["가나"]),
                 (["3", "text:가나"], [3], ["v3", "가나"]),
                 (["down"], [], None),
                 (["3", "3", "text:가나"], [], ["가나"]),
                 (["text:가나", "up", "1"], [1], ["v1", "가나"]),
                 (["click-write", "text:1가"], [], ["1가"]),
                 (["text:가", "backspace"], [], None),
                 (["3", "tab", "tab"], [3], ["v3"]),
                 (["2", "text:가나"], [2], ["v2", "가나"]),
                 (["click-write"], [], None),
                 (["click-3", "text:가나"], [3], ["v3", "가나"]),
                 (["3", "click-write", "text:1가"], [3], ["v3", "1가"])]
        for harness in ("claude", "codex", "opencode"):
            for keys, mark, payload in cases:
                with self.subTest(harness=harness, keys=keys):
                    actual, sent, state, before, rows = self.sequence(keys, harness=harness)
                    self.assertEqual((actual, sent), (mark, payload), "\n".join(rows))
                    if payload and len(payload) == 2:
                        self.assertTrue(any("가" in line and "> " in line for line in rows))
                    print("FLEET_RULE=" + json.dumps({"harness": harness, "keys": keys, "mark": actual,
                                                      "sent": sent}, ensure_ascii=False), flush=True)

    def multi_form(self, harness, ids, choice_counts=None):
        from dataclasses import replace
        state, vm = self.setup_question(harness)
        overlay = state.question_overlay
        detail = overlay["detail"]
        spec = detail["questions"][0]
        questions = []
        for qid in ids:
            count = (choice_counts or {}).get(qid, 3)
            questions.append(dict(spec, id=qid, recommended=0 if count == 1 else spec["recommended"],
                                  choices=[{"value": f"{qid}-{n}", "label": f"{qid} 선택 {n}"}
                                           for n in range(1, count + 1)]))
        detail = dict(detail, questions=questions)
        return replace(state, question_overlay=dict(overlay, detail=detail)), vm, overlay["ref"]

    def test_same_number_answers_the_next_question_and_clears_only_the_one_it_picks_for(self):
        forms = (("claude", ("a", "b")), ("codex", ("a", "b")), ("opencode", ("a", "b")),
                 ("claude", ("_understanding", "q1", "q2")))
        for harness, ids in forms:
            counts = {"_understanding": 1} if ids[0] == "_understanding" else None
            state0, vm, ref = self.multi_form(harness, ids, counts)

            def run(keys):
                state = state0
                effects = ()
                for key in keys:
                    state, effects = reduce(state, {"type": "key", "key": key, "question_refs": [ref]})
                draft = state.question_overlay.get("draft") or {}
                return state, effects, (draft.get("answers") if isinstance(draft, dict) else None)

            def sent(effects):
                return next((effect[2]["answers"] for effect in effects if effect[0] == "questions.submit"), None)

            with self.subTest(harness=harness, ids=ids, keys="same number twice"):
                for digit in ("1", "2"):
                    if ids[0] == "_understanding" and digit == "2":
                        continue
                    state, _, answers = run([digit, digit])
                    first, second = ids[0], ids[1]
                    self.assertEqual(answers[first], [f"{first}-{1 if first == '_understanding' else digit}"])
                    self.assertEqual(answers[second], [f"{second}-{digit}"])
                    if len(ids) == 2:
                        _, effects, _ = run([digit, digit, "enter"])
                        self.assertEqual(sent(effects), {first: [f"{first}-{digit}"],
                                                         second: [f"{second}-{digit}"]})
            with self.subTest(harness=harness, ids=ids, keys="different numbers"):
                _, _, answers = run(["1", "2"])
                self.assertEqual(answers[ids[1]], [f"{ids[1]}-2"])
                if len(ids) == 2:
                    _, effects, _ = run(["1", "2", "enter"])
                    self.assertEqual(sent(effects), {"a": ["a-1"], "b": ["b-2"]})
            if len(ids) == 3:
                with self.subTest(harness=harness, ids=ids, keys="all answered then same number"):
                    state, _, answers = run(["1", "1", "1"])
                    self.assertEqual({k: v for k, v in answers.items() if v},
                                     {"_understanding": ["_understanding-1"], "q1": ["q1-1"], "q2": ["q2-1"]})
                    state, effects, answers = run(["1", "1", "1", "1"])
                    self.assertEqual(answers["_understanding"], [])
                    self.assertEqual({k: v for k, v in answers.items() if v},
                                     {"q1": ["q1-1"], "q2": ["q2-1"]})
                    rows = draw(vm, state, 100, 40).text_rows()
                    self.assertFalse(any("_understanding 선택 1" in row and "▶" in row for row in rows))
            else:
                with self.subTest(harness=harness, ids=ids, keys="all answered then same number"):
                    state, _, answers = run(["1", "1", "1"])
                    self.assertEqual(answers["a"], [])
                    self.assertEqual(answers["b"], ["b-1"])

    def test_single_question_same_number_still_clears(self):
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                actual, sent, _, _, _ = self.sequence(["3", "3"], harness=harness)
                self.assertEqual((actual, sent), ([], None))

    def test_folded_question_uses_list_keys_and_blocks_hidden_edits(self):
        from tools.fleet import render
        state, vm = self.setup_question()
        ref = vm.questions[0]["ref"]

        def key(state, name):
            return reduce(state, {"type": "key", "key": name, "question_refs": [ref]})

        for preceding in ((), ("2", "text:가")):
            with self.subTest(preceding=preceding):
                previous = state
                for name in preceding:
                    previous, _ = key(previous, name)
                folded, _ = reduce(previous, {"type": "click", "action": ("question.open", ref["id"], ref)})
                self.assertEqual(folded.opened_for("qopen:QUESTIONS"), "-")
                self.assertFalse(folded.question_overlay["editing"])
                self.assertFalse(any("항목" in row for row in _text(vm, folded)))
                with patch.object(render, "_EXPLORER_STATE", folded):
                    self.assertFalse(render._explorer_question_writable())
                for name in ("x", "text:나", "3"):
                    unchanged, effects = key(folded, name)
                    self.assertEqual(effects, ())
                    self.assertEqual(unchanged.question_overlay, folded.question_overlay)
                opened, effects = key(folded, "enter")
                self.assertEqual(opened.opened_for("qopen:QUESTIONS"), ref["id"])
                self.assertEqual(effects, (("questions.read", ref),))
                opened, effects = key(folded, "down")
                self.assertEqual(effects, (("questions.read", ref),))
                self.assertEqual(key(opened, "enter")[1], ())

    def test_list_arrows_move_between_questions_without_picking_choices(self):
        from dataclasses import replace
        state, vm = self.setup_question()
        first = vm.questions[0]["ref"]
        second = {**first, "id": "S4:second", "session_id": "second", "request_id": "second"}
        refs = [first, second]
        state = replace(state, folds=(("qsel:QUESTIONS", second["id"]),),
                        question_overlay=dict(state.question_overlay, ref=second))
        detail = state.question_overlay["detail"]
        for name, expected in zip(("up", "up", "up", "up", "down"),
                                  (first, second, first, second, first)):
            state, effects = reduce(state, {"type": "key", "key": name, "question_refs": refs})
            self.assertEqual(effects, (("questions.read", expected),))
            self.assertEqual(state.opened_for("qsel:QUESTIONS"), expected["id"])
            self.assertFalse(state.question_overlay["editing"])
            self.assertIsNone(state.question_overlay["draft"])
            state = replace(state, question_overlay=dict(state.question_overlay, state="open", detail=detail))

    def test_required_bundles_send_only_after_every_required_answer(self):
        from dataclasses import replace
        for harness, transport, ids in (
            ("claude", "hearting-human-gate", ("_understanding", "q1", "q2", "q3", "q4")),
            ("codex", "hearting-message-answer", ("a", "b")),
        ):
            with self.subTest(transport=transport):
                state, vm = self.setup_question(harness)
                overlay = state.question_overlay
                detail = overlay["detail"]
                spec = detail["questions"][0]
                detail = dict(detail, native_ref={"transport": transport},
                              questions=[dict(spec, id=qid) for qid in ids])
                state = replace(state, question_overlay=dict(overlay, detail=detail))
                enter = {"type": "key", "key": "enter", "question_refs": [overlay["ref"]]}
                self.assertFalse(any("▶ 2  항목" in row for row in draw(vm, state, 100, 24).text_rows()))
                self.assertEqual(reduce(state, enter)[1], (("questions.read", overlay["ref"]),))
                picked, _ = reduce(state, {"type": "key", "key": "2"})
                self.assertEqual(reduce(picked, enter)[1], ())
                answered = state
                for qid in ids:
                    answered, _ = reduce(answered, {"type": "click", "action": ("question.choice", qid, "v2")})
                cleared, _ = reduce(answered, {"type": "key", "key": "2"})
                self.assertEqual(reduce(cleared, enter)[1], ())
                for index, qid in enumerate(ids):
                    state, _ = reduce(state, {"type": "click", "action": ("question.choice", qid, "v2")})
                    _, effects = reduce(state, enter)
                    if index < len(ids) - 1:
                        self.assertEqual(effects, ())
                    else:
                        self.assertEqual(effects[0][0], "questions.submit")
                        self.assertEqual(effects[0][2], {"answers": {qid: ["v2"] for qid in ids}})

    def test_text_equal_to_choice_is_unmarked_after_rereading_the_draft(self):
        from dataclasses import replace
        from tools.fleet.explorer.state import question_draft_from_backend
        state, vm = self.setup_question()
        state, effects = reduce(state, {"type": "key", "key": "text:v2"})
        detail = state.question_overlay["detail"]
        draft = question_draft_from_backend(detail, effects[0][2])
        overlay = dict(state.question_overlay, draft=draft, choice_marks={}, editing=False)
        state = replace(state, question_overlay=overlay)
        rows = _text(vm, state)
        self.assertTrue(any("> v2" in row for row in rows))
        self.assertFalse(any("▶ 2  항목" in row for row in rows))
        _, effects = reduce(state, {"type": "key", "key": "enter"})
        self.assertEqual(effects[0][2], {"answers": {"q": ["v2"]}})

    def test_answer_limit_is_localized_and_clears_on_the_next_key(self):
        for lang, notice in (("en", "answer is full · 4,096 bytes"),
                             ("ko", "답 입력 한도 · 4,096바이트")):
            with self.subTest(language=lang), patch.dict(os.environ, FLEET_NOW_LANG=lang):
                state, vm = self.setup_question(choices=[])
                value = "가" * 1365 + "a"
                state, effects = reduce(state, {"type": "key", "key": "text:" + value})
                self.assertEqual(effects[0][0], "questions.draft")
                self.assertFalse(any(notice in row for row in _text(vm, state)))
                state, effects = reduce(state, {"type": "key", "key": "text:한"})
                self.assertEqual(effects, ())
                self.assertTrue(any(notice in row for row in _text(vm, state)))
                self.assertEqual(state.question_overlay["draft"]["answers"]["q"], [value])
                state, _ = reduce(state, {"type": "key", "key": "backspace"})
                self.assertFalse(any(notice in row for row in _text(vm, state)))

    def test_local_mark_stays_authoritative_over_an_older_draft_receipt(self):
        from dataclasses import replace
        state, vm = self.setup_question()
        state, _ = reduce(state, {"type": "key", "key": "3"})
        overlay = dict(state.question_overlay)
        overlay["draft"] = {"answers": {"q": ["v2", "가나"]}}
        state = replace(state, question_overlay=overlay)
        rows = draw(vm, state, 100, 35).text_rows()
        self.assertTrue(any("▶ 3  항목 3" in row for row in rows))
        _, effects = reduce(state, {"type": "key", "key": "enter"})
        self.assertEqual(effects[0][2]["answers"]["q"], ["v3", "가나"])
        self.assertEqual(self.sequence(["text: " ])[:2], ([], None))

    def test_new_rules_reject_the_previous_reducer(self):
        import subprocess
        import types
        root = Path(__file__).resolve().parents[3]
        source = subprocess.check_output(["git", "show", "59839e05f:tools/fleet/explorer/state.py"],
                                         text=True, cwd=root, timeout=10)
        name = "tools.fleet.explorer._previous_question_state"
        previous = types.ModuleType(name)
        previous.__package__ = "tools.fleet.explorer"
        sys.modules[name] = previous
        self.addCleanup(sys.modules.pop, name, None)
        exec(compile(source, str(root / "tools/fleet/explorer/state.py"), "exec"), previous.__dict__)
        previous.NavState = NavState
        for keys, expected in [([], ([], None)), (["down"], ([], None)), (["click-write"], ([], None))]:
            with self.subTest(keys=keys):
                current = self.sequence(keys)
                old = self.sequence(keys, reducer=previous.reduce)
                self.assertEqual(current[:2], expected)
                self.assertNotEqual(old[:2], expected)

    def test_fallback_no_choices_decision_and_choice_only(self):
        self.assertEqual(self.sequence([], recommended=None)[:2], ([], None))
        self.assertEqual(self.sequence(["text:가"], recommended=2)[:2], ([], ["가"]))
        self.assertEqual(self.sequence(["text:가나"], choices=[])[:2], ([], ["가나"]))
        state, vm = self.setup_question(is_other=False)
        rows = draw(vm, state, 100, 35).text_rows()
        self.assertFalse(any("▶ 2  항목" in row for row in rows))
        self.assertTrue(any("○ 2  항목" in row for row in rows))
        unchanged, effects = reduce(state, {"type": "key", "key": "t"})
        self.assertEqual((unchanged, effects), (state, ()))
        overlay = dict(state.question_overlay)
        overlay["detail"] = {**overlay["detail"], "kind": "approval", "questions": []}
        from dataclasses import replace
        decision = replace(state, question_overlay=overlay)
        unchanged, effects = reduce(decision, {"type": "key", "key": "enter"})
        self.assertFalse(any(effect[0] == "questions.submit" for effect in effects))


class MessageQuestions(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "utilities"))
        from fixtures.message_questions import MessageQuestionFixture
        self.fixture = MessageQuestionFixture()
        self.f = self.fixture.__enter__()
        self.addCleanup(self.fixture.__exit__, None, None, None)

    def board(self, signal):
        import human_wait_state as waits
        import time
        self.assertTrue(waits.publish_cache({"observed_at": time.time(), "complete": True, "items": [{
            "id": signal["id"], "source": "S4", "kind": "message", "since": signal["since"],
            "owner": {"harness": signal["harness"], "session_id": signal["session_id"]},
            "attribution": "exact"}]}))
        vm = build_view_model({"sessions": [], "jobs": [], "resources": [],
                               "answer_waits": waits.cached_fleet_view(request=False)})
        return vm, vm.questions[0]

    def effect(self, state, effect, vm):
        from tools.fleet import render
        from tools.fleet.explorer.runtime import ExplorerRuntime
        result = ExplorerRuntime.execute_question_action(effect)
        with patch.object(render, "_EXPLORER_STATE", state), patch.object(render, "_EXPLORER_MODEL", vm), \
             patch.object(render, "_EXPLORER_QUESTION_REFRESH_AT", 0), \
             patch.object(render, "_explorer_queue_question_effect"):
            render._explorer_accept_question_result({"effect": effect, "result": result})
            return render._EXPLORER_STATE, result

    def action(self, state, action, vm):
        state, effects = reduce(state, {"type": "click", "action": action})
        for effect in effects:
            state, _ = self.effect(state, effect, vm)
        return state, effects

    def test_a_closed_windows_question_says_where_to_answer_and_sends_nothing(self):
        import human_gate_observation as observation
        said = "its window is closed · answer in any open window"
        for closes in ("before it is opened here", "while it is open here"):
            with self.subTest(closes=closes):
                signal, _ = self.f.ask(text="PRIVATE QUESTION " + closes, choices=["A", "B"], recommended=1)
                vm, row = self.board(signal)
                state = NavState(view="QUESTIONS")
                select = ("question.select", row["id"], row["ref"])
                if closes.startswith("while"):
                    state, _ = self.action(state, select, vm)
                    state, _ = self.action(state, ("question.choice", "message-response", "B"), vm)
                    self.assertNotIn(said, "\n".join(_text(vm, state)))
                with patch.object(observation, "_session_liveness_probe", return_value=lambda *_ask, **_how: "ended"):
                    state, _ = self.action(state, ("question.submit",) if closes.startswith("while") else select, vm)
                drawn = "\n".join(_text(vm, state))
                self.assertIn(said, drawn)
                self.assertNotIn(" submit ", drawn)
                self.assertIsNone(self.f.record(signal))

    def test_message_inline_editor_reaches_each_original_native_consumer_once(self):
        import human_wait_state as waits
        import tidy_decisions
        for harness in ("claude", "codex", "opencode"):
            with self.subTest(harness=harness):
                signal, _ = self.f.ask(harness, text="PRIVATE QUESTION " + harness,
                                       choices=["A", "B"], recommended=1)
                vm, row = self.board(signal)
                state, _ = self.action(NavState(view="QUESTIONS"),
                    ("question.select", row["id"], row["ref"]), vm)
                self.assertEqual(state.question_overlay["state"], "open", state.question_overlay)
                self.assertIn("recommended", "\n".join(_text(vm, state)))
                state, effects = self.action(state, ("question.choice", "message-response", "B"), vm)
                self.assertEqual(effects[0][0], "questions.draft")
                state, effects = self.action(state, ("question.submit",), vm)
                self.assertEqual(effects[0][0], "questions.submit")
                self.assertEqual(state.question_overlay["state"], "submitted", state.question_overlay)
                self.assertIn("Queued", state.question_overlay["status"])
                self.assertEqual(waits._read(waits._signal_path(signal))["lifecycle"], "open")
                calls, ref, pending = self.f.courier(signal)
                self.assertEqual(len(calls), 1)
                self.assertEqual(pending["state"], "queued")
                wire = pending["text"]
                repeated, same_ref, _ = self.f.courier(signal)
                self.assertEqual((repeated, same_ref), ([], ref))
                self.assertTrue(wire.count("Question answer") == 1)
                self.f.consume(signal, wire, sid="wrong-native-session")
                self.assertEqual(waits._read(waits._signal_path(signal))["lifecycle"], "open")
                self.f.consume(signal, wire)
                done = waits._read(waits._signal_path(signal))
                self.assertEqual((done["lifecycle"], done["completion"]["actor"]), ("answered", "fleet"))
                completion = done["completion"]
                self.f.consume(signal, wire)
                self.assertEqual(waits._read(waits._signal_path(signal))["completion"], completion)
                self.assertEqual(self.f.peer._read_pending(ref)["state"], "received")
                self.assertEqual(self.f.record(signal)["state"], "acked")
                records = [item for item in self.f.peer._iter_records() if item.get("transfer_ref") == ref
                           and item.get("delivery", {}).get("status") == "received"]
                self.assertEqual(len(records), 1)
                self.assertNotIn("PRIVATE QUESTION", json.dumps(records))
        self.assertEqual(len(tidy_decisions.list_pending()), 3)

    def test_a_late_save_receipt_cannot_restore_a_cleared_choice(self):
        signal, _ = self.f.ask(choices=["original-value", "other"])
        vm, row = self.board(signal)
        state, _ = self.action(NavState(view="QUESTIONS"), ("question.select", row["id"], row["ref"]), vm)
        state, effects = reduce(state, {"type": "key", "key": "1"})
        state, _ = reduce(state, {"type": "key", "key": "1"})
        state, _ = self.effect(state, effects[0], vm)
        self.assertEqual(state.question_overlay["draft"]["answers"]["message-response"], [])
        _, effects = reduce(state, {"type": "key", "key": "enter", "question_refs": [row["ref"]]})
        self.assertEqual(effects, (("questions.read", row["ref"]),))

    def test_choice_and_typed_note_survive_the_board_and_courier(self):
        for harness in ("claude", "codex", "opencode"):
            signal, _ = self.f.ask(harness, "combined-"+harness, choices=["original-value", "other"])
            vm, row = self.board(signal)
            state, _ = self.action(NavState(view="QUESTIONS"), ("question.select", row["id"], row["ref"]), vm)
            state, _ = self.action(state, ("question.choice", "message-response", "original-value"), vm)
            state, effects = reduce(state, {"type": "key", "key": "text:A separate note"})
            for effect in effects:
                state, _ = self.effect(state, effect, vm)
            self.assertEqual(state.question_overlay["draft"]["answers"]["message-response"], ["original-value", "A separate note"])
            state, _ = self.action(state, ("question.submit",), vm)
            self.assertEqual(state.question_overlay["state"], "submitted")
            calls, _, pending = self.f.courier(signal)
            self.assertEqual(len(calls), 1)
            self.assertIn('["original-value", "A separate note"]', pending["text"])
            self.f.consume(signal, pending["text"])

    def test_editor_preserves_raw_free_text_secret_and_changed_request_draft(self):
        import human_wait_state as waits
        import tidy_decisions
        from tools.fleet.explorer.state import serialize
        signal, _ = self.f.ask("opencode", secret=True)
        vm, row = self.board(signal)
        state, _ = self.action(NavState(view="QUESTIONS"), ("question.select", row["id"], row["ref"]), vm)
        state, _ = self.action(state, ("question.edit", "message-response"), vm)
        answer = "PRIVATE-SECRET-ANSWER 한국어 🙂"
        state, effects = reduce(state, {"type": "key", "key": "text:" + answer})
        for effect in effects:
            state, _result = self.effect(state, effect, vm)
        self.assertNotIn(answer, "\n".join(_text(vm, state)))
        self.assertNotIn(answer, json.dumps(serialize(state)))
        self.assertNotIn("PRIVATE-SECRET-ANSWER", repr(vm.source_records))
        state, _ = self.action(state, ("question.submit",), vm)
        self.assertEqual(state.question_overlay["state"], "submitted")
        calls, _ref, pending = self.f.courier(signal)
        self.assertEqual(len(calls), 1)
        wire, recipient = pending["text"], pending["to"]
        # This window never showed it reads the one-line form: it gets a pointer, and the agent's
        # copy of the raw answer is the transfer's private payload (11-26).
        self.assertNotIn(answer, wire)
        self.assertIn(answer, self.f.peer.read_peer_payload(_ref)["body"])
        self.f.peer.receive_peer_message(wire, recipient)
        self.assertEqual(tidy_decisions.list_pending(), [])
        self.assertNotIn(answer, json.dumps(list(self.f.peer._iter_records())))
        self.assertNotIn(answer, waits._fleet_cache_path().read_text())

        old, envelope = self.f.ask("claude", text="old")
        vm, row = self.board(old)
        state, _ = self.action(NavState(view="QUESTIONS"), ("question.select", row["id"], row["ref"]), vm)
        state, _ = self.action(state, ("question.edit", "message-response"), vm)
        state, effects = reduce(state, {"type": "key", "key": "text:keep this draft"})
        for effect in effects:
            state, _ = self.effect(state, effect, vm)
        newer, _ = self.f.ask("claude", text="another question")
        # 3a: another question of the session is added beside it; this request and its draft stay.
        from tools.fleet import render
        from tools.fleet.explorer.state import _question_action_ref
        ref = _question_action_ref(state.question_overlay)
        current = waits.read_selected_request(envelope)
        self.assertEqual((current["state"], current["support"]["supported"]), ("open", True))
        self.assertIn("keep this draft", waits._selected_entry(envelope)["draft"])
        # Withdrawn by its asker, the rendered row cannot send.
        waits.close_message("claude", old["session_id"], old["seat_key"], old["id"])
        closed_vm, _ = self.board(newer)
        with patch.object(render, "_EXPLORER_STATE", state), patch.object(render, "_EXPLORER_MODEL", closed_vm):
            self.assertFalse(render._explorer_question_ref_current(ref))
        result = waits.submit_selected_response(ref, {"answers": {"message-response": ["late"]}})
        self.assertFalse(result["support"]["supported"])
        self.assertIsNone(self.f.record(old))


if __name__ == "__main__":
    unittest.main()
