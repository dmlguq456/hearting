#!/usr/bin/env python3
"""A question a window only wrote in its reply is on the panel after the turn (12-29).

The person: "창이 글로만 묻는 경우를 없애야지..". The turn end already read the last reply, and only a line
starting with `[답변 필요]` counted there, with no way to answer it from the panel. These cases run the real
turn-end observer (`session_tidy_idle.main`) of each harness with a canned light-model answer: what it
raises, what it leaves alone, who takes a raised question back, and that a broken or late model changes
nothing at the turn's end.
"""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import contextlib
import fcntl
import io
import json
from pathlib import Path
import shlex
import sqlite3
import subprocess
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]
import human_gate_observation as observation  # noqa: E402
import human_wait_state as waits  # noqa: E402
import session_tidy as tidy  # noqa: E402
import session_tidy_idle as idle  # noqa: E402
import tidy_transcripts  # noqa: E402
from fixtures.message_questions import MessageQuestionFixture  # noqa: E402
from fleet import refresh_title  # noqa: E402

SID = "reply-question-session"
HARNESSES = ("claude", "codex", "opencode")
CHOICES = """연못 쪽 시험이 끝났습니다. 세 번 모두 통과했습니다.

- 다리 폭은 그대로입니다.

**정해 주실 것:** 새 울타리를 어느 모양으로 할까요? 저는 낮은 돌담을 권합니다.
시안: file:///Users/demo/agent_delivery/fence-demo/index.html
1. **낮은 돌담(권장)**: 돌이 이미 있어 하루면 됩니다.
2. **나무 울타리**: 나무를 새로 사야 합니다.

지금 도는 작업은 없습니다."""
CHOICES_ANSWER = {"items": [{"kind": "decide", "lines": [5], "choices": ["낮은 돌담", "나무 울타리"],
                             "recommended": "낮은 돌담"}]}
DELETE = "검토가 남긴 임시 폴더 넷이 pond 저장소에 있습니다. 지워도 되면 말씀해 주세요."
DELETE_ANSWER = {"items": [{"kind": "decide", "lines": [1], "choices": [], "recommended": None}]}
PEER = '<agent-message from="a88f76886f70b8322">\n[74] 설치했습니다.\n</agent-message>'
NOTICE = "<task-notification>\n<task-id>bx1</task-id>\n<status>completed</status>\n</task-notification>"


class Base(unittest.TestCase):
    def setUp(self):
        self.f = MessageQuestionFixture().__enter__()
        self.addCleanup(self.f.__exit__, None, None, None)
        self.database = self.f.root / "opencode.db"
        self.seen = []
        self.liveness = "live"
        for patch in (
                mock.patch.object(observation, "_session_liveness_probe", lambda: (lambda h, s: self.liveness)),
                mock.patch.object(tidy, "resolve_seat",
                                  side_effect=lambda harness, *a, **k: self.f.seat(harness, SID)),
                mock.patch.object(tidy_transcripts, "opencode_db_path", side_effect=lambda: self.database)):
            patch.start()
            self.addCleanup(patch.stop)
        self.assertTrue(waits.publish_cache(observation.read_answer_waits(jobs_paths=())))

    def payload(self, harness, reply, **more):
        if harness != "opencode":
            return {"session_id": SID, "cwd": str(self.f.root), "last_assistant_message": reply,
                    **({"hook_event_name": "Stop"} if harness == "claude" else {}), **more}
        parent = more.pop("parent", None)
        self.database.unlink(missing_ok=True)
        con = sqlite3.connect(self.database)
        with contextlib.closing(con), con:
            con.execute("CREATE TABLE session (id TEXT, parent_id TEXT)")
            con.execute("CREATE TABLE session_message (id TEXT, session_id TEXT, type TEXT, time_created INT, data TEXT)")
            con.execute("INSERT INTO session VALUES (?, ?)", (SID, parent))
            con.execute("INSERT INTO session_message VALUES ('m1', ?, 'assistant', 1, ?)", (SID, json.dumps(
                {"finish": "stop", "time": {"completed": 1}, "content": [{"type": "text", "text": reply}]})))
        return {"event": "session.idle", "session_id": SID, "cwd": str(self.f.root), **more}

    def end_turn(self, harness, reply, answer=None, *, during=None, **more):
        """The real detached observer of one ended turn; ``answer`` is what the light model says."""
        def model(prompt, **kwargs):
            self.seen.append(prompt)
            if during:
                during()
            if isinstance(answer, Exception):
                raise answer
            return answer if isinstance(answer, str) else json.dumps(answer or {"items": []}, ensure_ascii=False)
        out = io.StringIO()
        with mock.patch.object(refresh_title, "run_worker", side_effect=model), \
                mock.patch.object(sys, "stdin", io.StringIO(json.dumps(self.payload(harness, reply, **more)))), \
                contextlib.redirect_stdout(out):
            self.assertEqual(idle.main(["--harness", harness]), 0)
        return out.getvalue()

    def prompt(self, harness, text):
        return tidy.run_hook(harness, "prompt", SID, cwd=str(self.f.root), prompt_text=text, render_context=False)

    def rows(self, harness, state="open"):
        rows, read = waits.message_questions(harness, SID)
        self.assertEqual(read, "ok")
        return sorted((row for row in rows.values() if state is None or row["lifecycle"] == state),
                      key=lambda row: row["since"])

    def own(self, harness, text, **kwargs):
        """A question the window registers itself, on its current prompt."""
        return self.f.ask(harness, SID, text, **kwargs)[0]


class RaisedTest(Base):
    def test_a_reply_that_only_asks_is_one_answerable_question_in_its_own_words(self):
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                self.prompt(harness, "울타리 시험해 줘")
                self.end_turn(harness, CHOICES, CHOICES_ANSWER)
                rows = self.rows(harness)
                self.assertEqual(len(rows), 1)
                question = rows[0]["detail"]["questions"][0]
                self.assertEqual(question["choices"], ["낮은 돌담", "나무 울타리"])
                self.assertEqual(question["recommended"], 0)
                self.assertEqual(question["choice_descriptions"],
                                 {"낮은 돌담": "돌이 이미 있어 하루면 됩니다.", "나무 울타리": "나무를 새로 사야 합니다."})
                self.assertEqual(question["question"].splitlines(), CHOICES.splitlines()[4:6])
                self.assertIn("file:///Users/demo/agent_delivery/fence-demo/index.html", question["question"])
                shown = waits.read_selected_request({"id": rows[0]["id"], "harness": harness, "session_id": SID})
                self.assertEqual(shown["state"], "open")
                self.assertTrue(shown["actions"])
                self.assertIn(rows[0]["id"], waits.cached_view(request=False)["by_session"][(harness, SID)])

    def test_a_reply_without_choices_is_a_question_answered_in_words(self):
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                self.end_turn(harness, DELETE, DELETE_ANSWER)
                question = self.rows(harness)[0]["detail"]["questions"][0]
                self.assertEqual((question["question"], question["choices"], question["recommended"]), (DELETE, [], None))

    def test_a_marked_reply_becomes_answerable_too(self):
        reply = "[답변 필요] 연못을 먼저 치울까요?"
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                self.end_turn(harness, reply, DELETE_ANSWER)
                self.assertEqual([row["question"] for row in self.rows(harness)], [reply])
                self.assertEqual([row.get("mode") for row in waits.read_signals() if row["harness"] == harness], ["message"])

    def test_an_answer_from_the_panel_reaches_the_window_with_the_words_it_answers(self):
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                self.end_turn(harness, CHOICES, CHOICES_ANSWER)
                row = self.rows(harness)[0]
                shown = waits.read_selected_request({"id": row["id"], "harness": harness, "session_id": SID})
                self.assertEqual(self.f.submit(shown, "나무 울타리", action="reply-" + harness)["state"], "submitted")
                calls, _ref, _row = self.f.courier(row)
                self.assertEqual(len(calls), 1)
                self.assertIn("나무 울타리", self.f.bodies[0])
                self.assertIn("Question your reply asked the person: **정해 주실 것:** 새 울타리를", self.f.bodies[0])

    def observed_apart(self, observers=1, starts=()):
        """The real light-model path from separate processes, at once; how often the model ran.
        ``starts``: (class, seconds ago) of the starts the shared governor has on record already."""
        calls, governor = self.f.root / "calls", self.f.root / "governor"
        calls.write_text("")
        governor.mkdir(exist_ok=True)
        (governor / "state.json").write_text(json.dumps({"schema_version": 2, "start_records": [
            {"at": time.time() - ago, "class": name, "label": "", "pid": 1} for name, ago in starts]}))
        answer = shlex.join([sys.executable, "-c", "import time; open(%r, 'a').write('x'); time.sleep(0.5); print(%r)"
                             % (str(calls), json.dumps(DELETE_ANSWER))])
        env = {**os.environ, "PATH": os.path.dirname(sys.executable) + ":/usr/bin:/bin", "FLEET_TITLE_COMMAND": answer,
               "FLEET_TITLE_STATE_DIR": str(self.f.root / "titles"), "AGENT_MODEL_GOVERNOR_ROOT": str(governor),
               "HOME": str(self.f.root)}
        if not hasattr(self, "lock"):
            self.lock = self.f.stack.enter_context((waits.state_root() / ".projection.lock").open("a"))
            fcntl.flock(self.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)       # the child starts no producer of its own
        body = json.dumps(self.payload("claude", DELETE))
        running = [subprocess.Popen([sys.executable, str(ROOT / "utilities/session_tidy_idle.py"), "--harness", "claude"],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                    env=env, cwd=str(self.f.root)) for _ in range(observers)]
        for child in running:
            child.stdin.write(body)
            child.stdin.close()
            child.stdin = None
        for child in running:
            _out, said = child.communicate(timeout=60)
            self.assertEqual(child.returncode, 0, said)
        return len(calls.read_text())

    def test_the_real_light_model_path_raises_it_from_a_separate_process(self):
        self.assertEqual(self.observed_apart(), 1)
        self.assertEqual([row["question"] for row in self.rows("claude")], [DELETE])

    def test_a_host_whose_titles_used_all_their_starts_still_raises_it(self):
        self.assertEqual(self.observed_apart(starts=[("title", 5)] * 24), 1)
        self.assertEqual([row["question"] for row in self.rows("claude")], [DELETE])

    def test_a_turns_end_reported_twice_is_read_once(self):
        self.assertEqual(self.observed_apart(observers=2), 1)
        self.assertEqual([row["question"] for row in self.rows("claude")], [DELETE])

    def test_it_is_up_before_the_booking_reads_every_route(self):
        import session_tidy_clear
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                seen = []

                def book(*_args, **_kwargs):
                    seen.append([row["question"] for row in self.rows(harness)])
                    return "booking=scheduled"
                with mock.patch.object(session_tidy_clear, "observe_idle_event", side_effect=book):
                    self.assertEqual(self.end_turn(harness, DELETE, DELETE_ANSWER, turn_id="t1"), "booking=scheduled\n")
                self.assertEqual(seen, [[DELETE]])

    def test_with_no_room_it_is_read_once_there_is_some(self):
        self.assertEqual(self.observed_apart(starts=[("question", 597)] * 12), 1)
        self.assertEqual([row["question"] for row in self.rows("claude")], [DELETE])

    def test_with_no_room_it_is_tried_once_more_and_only_while_the_window_rests(self):
        def refused(prompt, *, provider_box, **kwargs):
            self.seen.append(prompt)
            provider_box["refusal"] = {"retryable": True, "retry_after_seconds": 40}
            return ""
        for harness in HARNESSES:
            for moved_on, tries in ((False, 2), (True, 1)):
                with self.subTest(harness=harness, moved_on=moved_on):
                    self.seen.clear()
                    waited = mock.Mock(side_effect=lambda _s: moved_on and self.prompt(harness, NOTICE))
                    with mock.patch.object(refresh_title, "run_worker", side_effect=refused), \
                            mock.patch.object(idle.time, "monotonic", return_value=100.0), \
                            mock.patch.object(idle.time, "sleep", waited), \
                            mock.patch.object(sys, "stdin", io.StringIO(json.dumps(self.payload(harness, DELETE)))):
                        self.assertEqual(idle.main(["--harness", harness]), 0)
                    self.assertEqual((len(self.seen), waited.call_args_list), (tries, [mock.call(40)]))
                    self.assertEqual(self.rows(harness, None), [])


# 12-30: every question raised in a real window in its first fifteen hours had one of these shapes, and none was
# one to answer. (reply, the lines and choices the light model pointed at)
TOLD = (
    ("돌담을 셋 그릴지는 [ab]에 물어 두었습니다. 지금 정해 주실 것은 앞서 여쭌 다리 색(12번) 하나입니다.", [1], []),
    ("둘 다 끝냈습니다.\n\n- 시안은 [ab]가 건네 드리고, 답을 주시기 전에는 만들지 않습니다.\n\n"
     "**정해 주실 것:** 울타리 시안 넷, 새 문 시안(「이대로」 한마디면 됩니다), 앞뒤 그림입니다.", [3, 5], ["이대로"]),
    ("앞으로 마무리 글에는 고르실 것을 다시 적지 않겠습니다. 시안의 답을 기다립니다.", [1], []),
    ("**새 모양**\n1. 쓰지 않는 사본은 폴더만 없앱니다.\n2. 켜기 전에 「어느 폴더를 없애는지」 목록을 한 번 보여 드립니다. "
     "그것만 확인해 주시면 됩니다.", [2, 3], []),
    ("네, 그렇게 하겠습니다.\n\n| 지움 | 헌 울타리 |\n| 안 지움 | 다리 |\n\n1. **지우기:** 목록을 견줘 보여 드립니다. "
     "확인해 주시면 비웁니다.", [1, 3, 4, 6], []),
    ("**이상한 표시:** 지금은 없습니다. 보신 문구를 한 구절만 알려 주시면 찾아서 넘기겠습니다.", [1], []),
    ("앞서 여쭌 울타리는 돌담과 나무 가운데 무엇으로 할까요?", [1], ["돌담", "나무"]),
    ("**정해 주실 것 (패널에 있습니다):** 다리를 어디까지 이을지입니다. 그대로 좋으시면 1번을 골라 주시면 됩니다.", [1], []),
)
# Asked without a question mark, and still asked.
CARRIED = (
    ("임시 사본 하나가 남았습니다. 지워도 되는지 말씀해 주시면 지우겠습니다.", [1], []),
    ("띄울지 말씀해 주시면 진행하고, 말씀이 없으면 백로그에 둡니다.", [1], []),
    ("**정해 주실 것 둘**\n1. 연못을 지금 치울지입니다.", [1, 2], []),
    ("다리는 자리를 골라 주시면 이어서 만듭니다. 왼쪽 둑과 오른쪽 둑 가운데 하나입니다.", [1], ["왼쪽 둑", "오른쪽 둑"]),
    ("앞의 둘은 정하실 것이 없습니다. 셋째 울타리는 지울까요?", [1], []),
    ("울타리를 지울까요? 이것 말고 정하실 것은 없습니다.", [1], []),
)


def decide(lines, choices):
    return {"items": [{"kind": "decide", "lines": lines, "choices": choices, "recommended": None}]}


class ToldTest(Base):
    def test_words_that_only_tell_of_an_answer_raise_nothing_whatever_the_model_says(self):
        for harness in HARNESSES:
            for reply, lines, choices in TOLD:
                with self.subTest(harness=harness, reply=reply[-40:]):
                    self.end_turn(harness, reply, decide(lines, choices))
                    self.assertEqual(self.rows(harness, None), [])

    def test_a_question_a_sentence_carries_is_raised(self):
        for harness in HARNESSES:
            for reply, lines, choices in CARRIED:
                with self.subTest(harness=harness, reply=reply[:30]):
                    self.prompt(harness, "다음")
                    self.end_turn(harness, reply, decide(lines, choices))
                    self.assertEqual([row["detail"]["questions"][0]["choices"] for row in self.rows(harness)], [choices])

    def test_a_reply_whose_last_word_is_that_nothing_is_left_never_reaches_the_model(self):
        for harness in HARNESSES:
            for last in ("지금 답하실 것은 없습니다.", "정하실 것은 없습니다.", "지금 고르실 것은 따로 없습니다."):
                with self.subTest(harness=harness, last=last):
                    self.end_turn(harness, "목록을 보여 드립니다. 확인해 주시면 비웁니다. 색은 나중에 골라 주세요.\n\n" + last, DELETE_ANSWER)
                    self.assertEqual(self.rows(harness, None), [])
        self.assertEqual(self.seen, [])

    def test_a_question_another_window_has_open_is_shown_to_the_model(self):
        """A window closes its report with what its supervisor's window has already asked."""
        self.f.ask("claude", "supervising-window", "SUPERVISOR-FENCE 시안 넷을 이대로 할까요?", choices=("이대로", "3번 빼고"))
        view = observation.read_answer_waits(jobs_paths=())
        self.assertTrue(waits.publish_cache(view))
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                self.end_turn(harness, "시안 넷은 「3번 빼고」처럼 답해 주세요.", {"items": [{"kind": "open"}]})
                listed = self.seen[-1].split("=== OPEN QUESTIONS (DATA) ===\n")[-1].split("=== END OPEN")[0]
                self.assertIn("SUPERVISOR-FENCE", listed)
        # What the board folds away is no longer before the person.
        for item in view["items"]:
            item["fold"] = "older"
        self.assertTrue(waits.publish_cache(view))
        self.end_turn("claude", "시안 넷은 「3번 빼고」처럼 답해 주세요.", {"items": [{"kind": "open"}]})
        self.assertNotIn("SUPERVISOR-FENCE", self.seen[-1])

    def test_a_piece_of_a_table_is_left_out_of_the_question(self):
        reply = "| 지움 | 헌 울타리 |\n|---|---|\n| 안 지움 | 다리 |\n\n이대로 지울까요?"
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                self.end_turn(harness, reply, decide([1, 2, 3, 5], []))
                self.assertEqual([row["question"] for row in self.rows(harness)], ["이대로 지울까요?"])


class LeftAloneTest(Base):
    def test_nothing_that_hands_nothing_over_reaches_the_model(self):
        for reply in ("다 끝났습니다. 지금 정해 주실 것은 없습니다.",
                      "설치했습니다. 필요하시면 말씀해 주세요.",
                      "이 줄이 아니면 말씀해 주세요. 그대로 두겠습니다.",
                      "[74]가 「울타리를 바꿀까요?」라고 물었습니다. 기록만 했습니다.",
                      "예시입니다.\n```\n계속할까요?\n```\n"):
            for harness in HARNESSES:
                with self.subTest(harness=harness, reply=reply):
                    self.end_turn(harness, reply, DELETE_ANSWER)
                    self.assertEqual(self.rows(harness, None), [])
        self.assertEqual(self.seen, [])

    def test_a_turn_that_registered_its_question_is_left_alone(self):
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                self.prompt(harness, "울타리 시험해 줘")
                mine = self.own(harness, "새 울타리를 어느 모양으로 할까요?", choices=("낮은 돌담", "나무 울타리"))
                self.end_turn(harness, CHOICES, CHOICES_ANSWER)
                self.assertEqual([row["id"] for row in self.rows(harness)], [mine["id"]])
        self.assertEqual(self.seen, [])

    def test_a_question_already_open_is_shown_to_the_model_and_not_raised_again(self):
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                self.prompt(harness, "울타리 시험해 줘")
                mine = self.own(harness, "PRIVATE-FENCE 새 울타리를 고를까요?", choices=("돌담-A", "나무-B"))
                self.prompt(harness, NOTICE)
                self.end_turn(harness, CHOICES, {"items": [{"kind": "open"}]})
                listed = self.seen[-1].split("=== OPEN QUESTIONS (DATA) ===\n")[-1].split("=== END OPEN")[0]
                self.assertIn("PRIVATE-FENCE 새 울타리를 고를까요? / 돌담-A / 나무-B", listed)
                self.assertEqual([row["id"] for row in self.rows(harness)], [mine["id"]])

    def test_a_worker_and_a_native_subagent_raise_nothing(self):
        rollout = self.f.root / "rollout.jsonl"
        rollout.write_text(json.dumps({"type": "session_meta", "payload": {
            "id": SID, "source": {"subagent": {"thread_spawn": {"parent_thread_id": "p"}}}}}) + "\n")
        child = {"claude": {"agent_id": "a1"}, "codex": {"transcript_path": str(rollout)}, "opencode": {"parent": "p"}}
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                self.end_turn(harness, DELETE, DELETE_ANSWER, **child[harness])
                with mock.patch.dict(os.environ, {"AGENT_SESSION_ROLE": "worker"}):
                    self.end_turn(harness, DELETE, DELETE_ANSWER)
                self.assertEqual(self.rows(harness, None), [])
        self.assertEqual(self.seen, [])

    def test_a_missing_or_misshapen_model_answer_raises_nothing_and_ends_the_turn_as_before(self):
        for harness in HARNESSES:
            before = self.end_turn(harness, "다 끝났습니다.")
            for answer in ("", "모르겠습니다", "[]", '{"items": 3}', RuntimeError("no provider"),
                           {"items": [{"kind": "decide"}]},
                           {"items": [{"kind": "decide", "lines": [99], "choices": []}]},
                           {"items": [{"kind": "decide", "lines": [1], "choices": []}]},          # no asking line there
                           {"items": [{"kind": "decide", "lines": [5], "choices": ["철망"]}]},    # words of its own
                           {"items": [{"kind": "decide", "lines": [5], "choices": "낮은 돌담"}]}):
                with self.subTest(harness=harness, answer=answer):
                    self.assertEqual(self.end_turn(harness, CHOICES, answer), before)
                    self.assertEqual(self.rows(harness, None), [])

    def test_nothing_is_raised_once_the_next_turn_has_begun(self):
        for harness in HARNESSES:
            for text in ("다른 것부터 해 줘", PEER, NOTICE):
                with self.subTest(harness=harness, text=text[:12]):
                    self.end_turn(harness, DELETE, DELETE_ANSWER, during=lambda: self.prompt(harness, text))
                    self.assertEqual(self.rows(harness, None), [])


    def test_a_session_that_has_ended_meanwhile_gets_no_question(self):
        self.liveness = "ended"
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                self.end_turn(harness, DELETE, DELETE_ANSWER)
                self.assertEqual(self.rows(harness, None), [])


class TakenBackTest(Base):
    def test_the_person_speaking_in_the_window_takes_it_back(self):
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                self.end_turn(harness, DELETE, DELETE_ANSWER)
                self.assertEqual(len(self.rows(harness)), 1)
                self.prompt(harness, "그건 두고 연못부터 봐 줘")
                self.assertEqual(self.rows(harness), [])
                ended = self.rows(harness, None)[0]
                self.assertEqual((ended["lifecycle"], ended["closed"]["actor"]), ("cancelled", "direct"))
                self.assertNotIn(ended["id"], [row["id"] for row in waits.cached_view(request=False)["items"]])

    def test_a_choice_typed_in_the_window_answers_it(self):
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                self.end_turn(harness, CHOICES, CHOICES_ANSWER)
                self.prompt(harness, "2번")
                ended = self.rows(harness, None)[0]
                self.assertEqual((ended["lifecycle"], ended["completion"]["answer"]), ("answered", "나무 울타리"))

    def test_another_session_or_a_runtime_notice_leaves_it(self):
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                self.end_turn(harness, DELETE, DELETE_ANSWER)
                self.prompt(harness, PEER)
                self.prompt(harness, NOTICE)
                self.assertEqual([row["question"] for row in self.rows(harness)], [DELETE])

    def test_the_window_registering_the_same_matter_leaves_only_its_own(self):
        for harness in HARNESSES:
            for text in ("[pond] 검토가 pond 저장소에 남긴 임시 폴더 넷을 지울까요?\n\n모두 합쳐 1GB입니다.", DELETE):
                with self.subTest(harness=harness, text=text[:12]):
                    self.prompt(harness, "다음")
                    self.end_turn(harness, DELETE, DELETE_ANSWER)
                    raised = self.rows(harness)[0]
                    self.prompt(harness, NOTICE)
                    mine = self.own(harness, text)
                    self.assertNotEqual(mine["id"], raised["id"])
                    self.assertEqual([row["id"] for row in self.rows(harness)], [mine["id"]])
                    waits.close_message(harness, SID, mine["seat_key"], mine["id"])

    def test_the_window_registering_another_matter_leaves_both(self):
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                self.end_turn(harness, DELETE, DELETE_ANSWER)
                self.prompt(harness, NOTICE)
                self.own(harness, "다음 배포를 금요일 저녁에 할까요?", choices=("금요일 저녁", "월요일 아침"))
                self.assertEqual(len(self.rows(harness)), 2)

    def test_with_two_open_questions_typed_words_answer_neither(self):
        """The raised one counts as open: it goes, for the person has spoken, and the window's own stays."""
        choices = ("금요일 저녁", "월요일 아침")
        for harness in HARNESSES:
            for typed, own, reply, answer in (
                    ("2", (), CHOICES, CHOICES_ANSWER),                 # "how many use it?" beside a numbered choice
                    ("응, 지워", (), DELETE, DELETE_ANSWER),            # two questions that take any words
                    ("2", choices, CHOICES, CHOICES_ANSWER),
                    ("나무 울타리", choices, CHOICES, CHOICES_ANSWER),  # the raised one's own words
                    ("월요일 아침", choices, DELETE, DELETE_ANSWER)):   # its own choice's words
                with self.subTest(harness=harness, typed=typed, own=bool(own)):
                    self.prompt(harness, NOTICE)
                    mine = self.own(harness, "몇 명이 쓰나요? " + typed + reply[:4], choices=own)
                    self.prompt(harness, NOTICE)
                    self.end_turn(harness, reply, answer)
                    raised = next(row for row in self.rows(harness) if row["id"] != mine["id"])
                    self.prompt(harness, typed)
                    self.assertEqual([row["id"] for row in self.rows(harness)], [mine["id"]])
                    ended = next(row for row in self.rows(harness, None) if row["id"] == raised["id"])
                    self.assertEqual((ended["lifecycle"], ended["closed"]["actor"]), ("cancelled", "direct"))
                    waits.close_message(harness, SID, mine["seat_key"], mine["id"])


class LightModelPathTest(unittest.TestCase):
    def test_options_reach_the_provider_command_and_the_title_keeps_its_own(self):
        seen = []

        def command(adapter, prompt, **kwargs):
            seen.append(kwargs)
            return (["true"], None, None)
        with mock.patch.object(refresh_title, "selected_providers", return_value=("claude",)), \
                mock.patch.object(refresh_title, "provider_command", side_effect=command), \
                mock.patch.object(refresh_title, "_executable_available", return_value=True), \
                mock.patch.dict(os.environ, {"FLEET_TITLE_COMMAND": ""}):
            refresh_title._resolve_commands("x")
            refresh_title._resolve_commands("x", command_options={"stdin_prompt": True, "out_tag": "panel-question"})
        self.assertEqual(sorted(seen[0]), ["explicit_provider", "model"])
        self.assertEqual((seen[1]["stdin_prompt"], seen[1]["out_tag"]), (True, "panel-question"))


if __name__ == "__main__":
    unittest.main()
