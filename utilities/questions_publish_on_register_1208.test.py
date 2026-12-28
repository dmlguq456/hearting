#!/usr/bin/env python3
"""A registered question is on the board at once (12-08, rq-f7be52).

`questions ask` and an intercepted native question (``native_question_redirect.decide``) only asked
the shared producer for a pass, so the panel's QUESTIONS, `questions list` and Fleet showed the
question after that producer's next whole pass: up to about three pass lengths (the repro: 2.9 x D),
and never for one its asker closed before then. Registration now adds its rows to the published
views itself, the pair of the close path's ``_settle_published_wait``; a publication whose pass read
S4 before the registration keeps a row whose source is still open, so the row never blinks out.
"""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import contextlib
import io
import json
from pathlib import Path
import sqlite3
import threading
import time
import unittest
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tools"))
import human_gate_observation as observation  # noqa: E402
import human_wait_state as state  # noqa: E402
import native_question_redirect as redirect  # noqa: E402
import questions  # noqa: E402
import session_shell as shell  # noqa: E402

SID = "publish-on-register-session"
HARNESSES = ("claude", "codex", "opencode")
SHOWN_WITHIN = 1.0   # seconds from registration to the board (the request: "1초 안")


def wait_until(condition, limit):
    end = time.monotonic() + limit
    while not condition():
        if time.monotonic() > end:
            raise AssertionError("not within %.1f s" % limit)
        time.sleep(0.02)


def native_call(harness, text):
    question = {"question": text, "header": "Pick", "multiSelect": False,
                "options": [{"label": "Pond"}, {"label": "Ridge"}]}
    return {"claude": {"session_id": SID, "hook_event_name": "PreToolUse", "tool_name": "AskUserQuestion",
                       "tool_input": {"questions": [question]}},
            "codex": {"session_id": SID, "hook_event_name": "PreToolUse", "tool_name": "request_user_input",
                      "tool_input": {"questions": [question]}},
            "opencode": {"tool": "question", "sessionID": SID, "args": {"questions": [question]}}}[harness]


class Base(unittest.TestCase):
    def setUp(self):
        from fixtures.message_questions import MessageQuestionFixture
        import session_tidy as tidy
        from fleet import process_identity
        self.fixture = MessageQuestionFixture()
        self.f = self.fixture.__enter__()
        self.addCleanup(self.fixture.__exit__, None, None, None)
        self.harness = "claude"
        for patch in (mock.patch.object(tidy, "resolve_seat",
                                        side_effect=lambda harness, *a, **k: self.f.seat(harness, SID)),
                      mock.patch.object(process_identity, "current_launch_context", return_value=None),
                      mock.patch("dispatch_parent_completion.interactive_parent_identity",
                                 side_effect=lambda: (self.harness, SID)),
                      mock.patch.object(observation, "_session_liveness_probe", lambda: (lambda h, s: "live"))):
            patch.start()
            self.addCleanup(patch.stop)
        self.assertTrue(state.publish_cache(self.collect()))   # the running producer's last publication

    @staticmethod
    def collect():
        """One collection pass's reading (the producer's S4 read and the rest of its pass)."""
        return observation.read_answer_waits(jobs_paths=())

    def cli(self, *argv):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            code = questions.main(list(argv))
        return code, out.getvalue()

    def ask(self, harness, text):
        """The real `questions ask` command of this harness's session: the new id."""
        self.harness = harness
        code, out = self.cli("ask", text, "--choice", "Pond", "--choice", "Ridge", "--json")
        self.assertEqual(code, 0, out)
        return json.loads(out)["id"]

    def hook(self, harness, text):
        """The real native question hook path of this harness: the new id."""
        self.harness = harness
        outcome = redirect.decide(harness, native_call(harness, text))
        self.assertEqual(outcome.kind, "registered", outcome)
        rows, _ = state.message_questions(harness, SID)
        return next(item_id for item_id, row in rows.items()
                    if row["detail"]["questions"][0]["question"] == text)

    def fleet_ids(self):
        return [row["id"] for row in json.loads(state._fleet_cache_path().read_text(encoding="utf-8"))["items"]]

    def listed_ids(self):
        code, out = self.cli("list", "--json")
        self.assertEqual(code, 0)
        return [row["id"] for row in json.loads(out)["items"]]

    def assertShown(self, item_id, harness):
        """Exactly once in Fleet, `questions list`, the private board and the session's panel index."""
        self.assertEqual(self.fleet_ids().count(item_id), 1)
        self.assertEqual(self.listed_ids().count(item_id), 1)
        view = state.cached_view(request=False)
        self.assertEqual([row["id"] for row in view["items"]].count(item_id), 1)
        self.assertEqual(view["by_session"].get((harness, SID), []).count(item_id), 1)
        fleet = json.loads(state._fleet_cache_path().read_text(encoding="utf-8"))
        self.assertEqual((view["total"], fleet["total"]), (len(view["items"]), len(fleet["items"])))

    def assertGone(self, item_id):
        self.assertNotIn(item_id, self.fleet_ids())
        self.assertNotIn(item_id, self.listed_ids())


class PublishOnRegisterTest(Base):
    def test_cli_and_hook_questions_are_shown_at_once_and_go_at_once_when_closed(self):
        for harness in HARNESSES:
            for path, register in (("cli", self.ask), ("hook", self.hook)):
                with self.subTest(harness=harness, path=path):
                    began = time.monotonic()
                    item_id = register(harness, "%s %s question" % (harness, path))
                    self.assertIn(item_id, self.fleet_ids())
                    self.assertIn(item_id, self.listed_ids())
                    self.assertLess(time.monotonic() - began, SHOWN_WITHIN)
                    self.assertShown(item_id, harness)
                    fleet = json.loads(state._fleet_cache_path().read_text(encoding="utf-8"))
                    row = next(row for row in fleet["items"] if row["id"] == item_id)
                    # The very row the collection publishes for it, question-free.
                    self.assertTrue(state.publish_cache(self.collect()))
                    self.assertEqual(next(r for r in json.loads(state._fleet_cache_path().read_text(
                        encoding="utf-8"))["items"] if r["id"] == item_id), row)
                    self.assertNotIn("question", json.dumps(row))
                    self.harness = harness
                    code, out = self.cli("close", item_id, "--json")
                    self.assertEqual((code, json.loads(out)["state"]), (0, "cancelled"))
                    self.assertGone(item_id)

    def test_a_pass_that_read_s4_before_the_registration_keeps_it_and_the_next_one_too(self):
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                early = self.collect()                       # this pass read S4 before the question
                item_id = self.ask(harness, harness + " early-read question")
                self.assertNotIn(item_id, [row["id"] for row in early["items"]])
                self.assertTrue(state.publish_cache(early))
                self.assertShown(item_id, harness)
                self.assertTrue(state.publish_cache(self.collect()))   # one more whole pass
                self.assertShown(item_id, harness)
                # A pass that read S4 before the close publishes after it: still gone.
                early = self.collect()
                self.assertEqual(self.cli("close", item_id, "--json")[0], 0)
                self.assertGone(item_id)
                self.assertTrue(state.publish_cache(early))
                self.assertGone(item_id)
                # And one that read S4 before the question was asked at all.
                stale = {"items": [], "observed_at": time.time(), "complete": True}
                self.assertTrue(state.publish_cache(stale))
                self.assertGone(item_id)

    def test_before_any_publication_the_first_one_carries_it(self):
        # A producer just starting has published nothing: nothing is shown yet, and its first
        # publication, from a pass that read S4 before the question, carries the question.
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                state._cache_path().unlink()
                state._fleet_cache_path().unlink()
                early = self.collect()
                item_id = self.hook(harness, harness + " before any publication")
                self.assertIsNone(state.cached_view(request=False))
                self.assertFalse(state._fleet_cache_path().exists())
                self.assertTrue(state.publish_cache(early))
                self.assertShown(item_id, harness)

    def test_a_damaged_board_never_stops_the_registration(self):
        # 12-08 (review A of #2216): publishing at once is best effort. A board it cannot use (here its
        # `selected_responses` not a map) leaves the question registered and `ask` answering as before.
        value = state._read_cache_file()
        value["selected_responses"] = ["not-a-map"]
        state._write_cache_value(value)
        item_id = self.ask("claude", "asked over a damaged board")
        self.assertIn(item_id, state.message_questions("claude", SID)[0])

    def test_a_producer_failure_record_drops_the_row_until_the_next_good_pass(self):
        # 12-08 (review A of #2216): the producer's failure record (`_refresh_cache`'s except path) is
        # an empty publication whose `observed_at` is the failure time — after the row's
        # `published_at`, so a just-registered open question leaves Fleet and `questions list` until
        # the next whole pass, exactly as an empty pass leaves every question out (main's design).
        # The panel keeps answering with its retained row meanwhile (11-22), and the next good pass
        # carries the question again.
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                item_id = self.ask(harness, harness + " failure-record question")
                self.assertShown(item_id, harness)
                shown = shell.session_questions(harness, SID, view=state.cached_view(request=False),
                                                retained=())
                self.assertIn(item_id, [row["id"] for row in shown])
                retained = [{"id": row["id"], "revision": row["revision"]} for row in shown]
                self.assertTrue(state.publish_cache({"items": [], "complete": False, "observed_at": time.time(),
                                                     "health": [{"source": "producer", "state": "unknown"}]}))
                self.assertGone(item_id)
                row = next(row for row in shell.session_questions(
                    harness, SID, view=state.cached_view(request=False) or {}, retained=retained)
                    if row["id"] == item_id)
                self.assertTrue(row["answerable"])    # the retained row stands: nothing listed says it left
                self.assertTrue(state.publish_cache(self.collect()))
                self.assertShown(item_id, harness)

    def test_a_bundle_registration_reads_the_session_file_once_for_its_publication(self):
        # 12-08 (review A of #2216): the at-once publication re-read the session's question file for
        # every signal of the call, so a bundle of N read it N times. One reading per question file
        # decides the whole bundle (its rows cannot change inside the publication's lock), and the
        # publication adds the same rows.
        import session_tidy as tidy
        for harness in HARNESSES:
            with self.subTest(harness=harness):
                seat = self.f.seat(harness, SID)
                captured = []
                with mock.patch.object(state, "_publish_registered",
                                       side_effect=lambda signals: captured.append(list(signals))):
                    found = state.register_messages(
                        harness, SID, seat,
                        [{"text": "%s bundle question %d" % (harness, n), "choices": ["Pond", "Ridge"]}
                         for n in range(3)],
                        sequence=tidy.read_prompt_seq(seat), cwd=str(self.f.root))
                self.assertEqual([row["id"] for row in found], [row["id"] for row in captured[0]])
                reads = []
                real = state.message_questions

                def counting(*args, **kwargs):
                    reads.append(1)
                    return real(*args, **kwargs)
                with mock.patch.object(state, "message_questions", side_effect=counting):
                    state._publish_registered(captured[0])
                self.assertEqual(len(reads), 1)       # was one per signal (3 here) before 12-08
                for row in found:
                    self.assertShown(row["id"], harness)

    def test_a_question_closed_before_its_publication_is_never_shown(self):
        real = state._publish_registered

        def closed_first(signals):
            for signal in signals:
                state.close_message(signal["harness"], signal["session_id"], signal["seat_key"], signal["id"])
            real(signals)
        with mock.patch.object(state, "_publish_registered", closed_first):
            item_id = self.ask("codex", "closed before shown")
        self.assertGone(item_id)
        self.assertTrue(state.publish_cache({"items": [], "observed_at": time.time(), "complete": True}))
        self.assertGone(item_id)

    def test_publication_and_registration_at_the_same_time_neither_drop_nor_double_a_row(self):
        # Every interleaving of one pass's publication and one registration, under the store lock
        # both take: the pass read S4 before the registration (it keeps the row) or after it (the
        # row is its own); the registration's own write comes before or after that publication.
        for harness in HARNESSES:
            with self.subTest(harness=harness, order="registered between the pass's read and its publication"):
                early = self.collect()
                item_id = self.ask(harness, harness + " between")
                self.assertTrue(state.publish_cache(early))
                self.assertShown(item_id, harness)
            with self.subTest(harness=harness, order="the pass read it; published before the registration's own write"):
                real = state._publish_registered
                late = {}

                def published_first(signals):
                    late["result"] = self.collect()
                    self.assertTrue(state.publish_cache(late["result"]))
                    real(signals)
                with mock.patch.object(state, "_publish_registered", published_first):
                    item_id = self.ask(harness, harness + " published first")
                self.assertIn(item_id, [row["id"] for row in late["result"]["items"]])
                self.assertShown(item_id, harness)
                self.assertTrue(state.publish_cache(late["result"]))
                self.assertShown(item_id, harness)

    def test_a_producer_publishing_while_sessions_register_never_loses_or_doubles_a_row(self):
        stop, failures, asked = threading.Event(), [], []

        def producer():
            while not stop.is_set():
                result = self.collect()
                time.sleep(0.01)                 # registrations land between its read and its publication
                if not state.publish_cache(result):
                    failures.append("publication failed")

        def watcher():
            while not stop.is_set():
                shown = set(asked)               # each returned before this read began
                missing = shown - set(self.fleet_ids())
                if missing:
                    failures.append("blinked out: %d" % len(missing))
        threads = [threading.Thread(target=producer), threading.Thread(target=watcher)]
        for thread in threads:
            thread.start()
        try:
            for n in range(12):
                harness = HARNESSES[n % 3]
                register = self.ask if n % 2 else self.hook
                asked.append(register(harness, "concurrent question %d" % n))
                time.sleep(0.005)
        finally:
            stop.set()
            for thread in threads:
                thread.join(10)
        self.assertEqual(failures, [])
        self.assertTrue(state.publish_cache(self.collect()))
        for item_id in asked:
            self.assertEqual(self.fleet_ids().count(item_id), 1)
            self.assertEqual(self.listed_ids().count(item_id), 1)


class DiscussionOfferTest(Base):
    # The seven observed layouts, with invented surrounding text.
    REPLIES = (
        "연필의 굵기는 한 번만 더 여쭙습니다. 논의로 열까요? 답이 없으시면 메모만 남깁니다.",
        "종이 크기는 견본부터 보겠습니다.\n\n표지의 모양을 논의로 열까요? 답이 없으시면 기다리겠습니다."
        "\n\n다음 주에 견본도 가져오겠습니다.",
        "그림을 나누어 두었습니다.\n\n이 주제를 논의로 열까요? 답이 없으면 닫아 두겠습니다.",
        "색을 고르는 일은 따로 적었습니다.\n\n논의로 열까요?\n\n표 목록은 만들었습니다.",
        "- 사다리 길이를 적었습니다.\n\n논의로 열까요?\n\n## 앞선 실험\n종이는 보관했습니다.",
        "이 방향(연필은 짧은 것이 기준)을 논의로 열까요?",
        "무대의 배치를 어떻게 고를지, 논의로 열까요? 답이 없으시면 견본부터 그리겠습니다.",
    )

    def observe(self, harness, text, **fields):
        import session_tidy_clear
        import session_tidy_idle as idle
        import tidy_transcripts

        payload = {"session_id": SID, "cwd": str(self.f.root), "turn_id": "fixture-stop", **fields}
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(idle, "_tokens_and_provider", return_value=(None, "", "")))
            stack.enter_context(mock.patch.object(session_tidy_clear, "observe_idle_event"))
            if harness == "opencode":
                path = self.f.root / "opencode.db"
                with contextlib.closing(sqlite3.connect(path)) as db, db:
                    db.execute("CREATE TABLE IF NOT EXISTS session_message "
                               "(id INTEGER PRIMARY KEY, session_id TEXT, type TEXT, time_created INTEGER, data TEXT)")
                    db.execute("INSERT INTO session_message(session_id, type, time_created, data) VALUES (?, ?, ?, ?)",
                               (SID, "assistant", time.time_ns(), json.dumps({
                                   "finish": "stop", "time": {"completed": 1},
                                   "content": [{"type": "text", "text": text}]})))
                stack.enter_context(mock.patch.object(tidy_transcripts, "opencode_db_path", return_value=path))
                payload["event"] = "session.idle"
            else:
                payload["last_assistant_message"] = text
                payload["hook_event_name"] = "Stop"
            idle.observe_payload(harness, payload)

    def test_seven_layouts_are_selectable_without_an_answer_wait_in_each_harness(self):
        import steward_check
        state._cache_path().unlink()
        state._fleet_cache_path().unlink()
        for harness in HARNESSES:
            for number, reply in enumerate(self.REPLIES, 1):
                with self.subTest(harness=harness, reply=number):
                    self.observe(harness, reply)
                    (item_id,) = self.listed_ids()
                    self.assertEqual(self.fleet_ids(), [item_id])
                    (row,) = shell.session_questions(harness, SID)
                    self.assertEqual((row["id"], row["answerable"]), (item_id, True))
                    self.assertEqual(row["questions"][0]["choices"], ["열기", "열지 않기"])
                    self.assertTrue(state.publish_cache(self.collect()))
                    self.assertEqual(state.cached_view(request=False)["total"], 0)
                    self.assertEqual(state.cached_count(harness, SID)[1], 0)
                    self.assertFalse(steward_check._human_wait_open(harness, SID, time.time()))
                    signal = state.message_questions(harness, SID)[0][item_id]
                    self.f.direct(signal, "다음 장면을 보여 주세요.")
                    self.assertEqual(state.message_questions(harness, SID)[0][item_id]["lifecycle"], "cancelled")
                    self.assertGone(item_id)

    def test_quotes_drafts_reports_and_registered_turns_do_not_open_an_offer(self):
        for reply in ("안내에는 「논의로 열까요?」라고 적습니다.",
                      "> 논의로 열까요?",
                      "초안\n\n```\n논의로 열까요?\n```",
                      "실험에서는 ‘어떤 방식을 논의로 열까요?’를 예로 들었습니다.",
                      "작업 설명: 논의로 열까요?",
                      "논의로 열까요? 이 문장을 보고의 예로 썼습니다."):
            with self.subTest(reply=reply):
                self.observe("claude", reply)
                self.assertEqual(self.listed_ids(), [])
        item_id = self.ask("claude", "어느 색을 고르시겠어요?")
        self.observe("claude", self.REPLIES[4])
        self.assertShown(item_id, "claude")

    def test_replayed_offer_reuses_its_id_and_a_late_stop_cannot_reopen_it(self):
        from session_tidy import read_prompt_seq
        sequence = read_prompt_seq(self.f.seat("codex", SID))
        self.observe("codex", self.REPLIES[4], _answer_wait_prompt_seq=sequence)
        (item_id,) = self.listed_ids()
        self.observe("codex", self.REPLIES[5], _answer_wait_prompt_seq=sequence)
        self.assertEqual(self.listed_ids(), [item_id])
        signal = state.message_questions("codex", SID)[0][item_id]
        unrelated = self.ask("codex", "Which color?")
        self.f.direct(signal, "1")
        rows, _ = state.message_questions("codex", SID)
        self.assertEqual((rows[item_id]["lifecycle"], rows[unrelated]["lifecycle"]),
                         ("cancelled", "answered"))
        self.observe("codex", self.REPLIES[4], _answer_wait_prompt_seq=sequence)
        self.assertEqual(self.listed_ids(), [])
        self.assertGreater(read_prompt_seq(self.f.seat("codex", SID)), sequence)

    def test_choice_reaches_the_asking_session_through_the_existing_message_receipt(self):
        for harness, choice in zip(HARNESSES, ("열기", "열지 않기", "열기")):
            with self.subTest(harness=harness):
                self.observe(harness, self.REPLIES[5])
                (row,) = shell.session_questions(harness, SID)
                signal = state.message_questions(harness, SID)[0][row["id"]]
                envelope = state.read_selected_request(row["id"])
                result = self.f.submit_values(envelope, [choice], action="discussion-" + harness)
                self.assertEqual(result["state"], "submitted", result)
                self.f.direct(signal, "다음 장면도 보여 주세요.")
                self.assertEqual(state.message_questions(harness, SID)[0][row["id"]]["lifecycle"], "open")
                calls, _, pending = self.f.courier(signal)
                self.assertEqual(len(calls), 1)
                self.assertEqual(pending["to"]["session_id"], SID)
                self.assertIn("\n" + choice + "\n", pending["text"])
                self.f.consume(signal, pending["text"])
                self.assertEqual(state.message_questions(harness, SID)[0][row["id"]]["lifecycle"], "answered")
                self.assertGone(row["id"])


class ProducerLoopTest(Base):
    """The repro (rc-questions-ask-1208) on the real producer loop: one pass reads S4, works D seconds
    and publishes; it rests at least D before the next. Registered just after a pass read S4, the
    question used to reach Fleet after 2.9 x D; the pass that read S4 before it must not drop it."""

    D = 1.0

    def test_registered_just_after_a_pass_read_s4_it_is_shown_at_once_and_stays_until_closed(self):
        import fcntl
        root = state.state_root()
        (root / ".demand").touch()
        fd = os.open(root / ".projection.lock", os.O_CREAT | os.O_RDWR, 0o600)
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        stop, s4_read, published = threading.Event(), [], []

        def slow_pass():                 # the real order: S4 read, route collection, publication
            if stop.is_set():
                raise RuntimeError("test over")    # the loop ends on any error
            read_at = time.monotonic()
            s4_read.append(read_at)
            result = self.collect()
            time.sleep(self.D)
            ok = state.publish_cache(result)
            published.append((read_at, set(self.fleet_ids())))
            return ok

        rest = lambda delay, generation, ready_at: time.sleep(max(0.0, ready_at - time.monotonic()))
        with mock.patch.object(state, "_refresh_cache", slow_pass), \
             mock.patch.object(state, "_sleep_until_registry_change", rest), \
             mock.patch.object(state, "_follow_installed_release", lambda fd: None), \
             mock.patch.object(state, "_notification_available", lambda: False), \
             mock.patch.object(state, "_wake_events", lambda: None):
            loop = threading.Thread(target=state._producer_loop, args=(fd,))
            loop.start()
            try:
                for harness in HARNESSES:
                    for path, register in (("cli", self.ask), ("hook", self.hook)):
                        seen = len(s4_read)
                        wait_until(lambda: len(s4_read) > seen, 4 * self.D)
                        time.sleep(0.3 * self.D)             # just after this pass read S4
                        began = time.monotonic()
                        item_id = register(harness, "%s %s loop question" % (harness, path))
                        wait_until(lambda: item_id in self.fleet_ids(), 6 * self.D)
                        fleet_at = time.monotonic() - began
                        wait_until(lambda: item_id in self.listed_ids(), 6 * self.D)
                        listed_at = time.monotonic() - began
                        self.assertLess(max(fleet_at, listed_at), SHOWN_WITHIN)
                        after = len(published)
                        # The pass that read S4 before it and one more whole pass both keep it.
                        wait_until(lambda: len(published) >= after + 2, 6 * self.D)
                        self.assertLess(published[after][0], began)
                        self.assertTrue(all(item_id in ids for _read, ids in published[after:]))
                        self.harness = harness
                        self.assertEqual(self.cli("close", item_id, "--json")[0], 0)
                        closed = time.monotonic()
                        self.assertGone(item_id)
                        wait_until(lambda: any(read > closed for read, _ids in published), 6 * self.D)
                        self.assertFalse(any(item_id in ids for _read, ids in published[after + 2:]))
                        print("producer-loop %s %s: fleet.json %.3f s, questions list %.3f s (D=%.1f s)"
                              % (harness, path, fleet_at, listed_at, self.D), file=sys.stderr)
            finally:
                stop.set()
                loop.join(4 * self.D)
        self.assertFalse(loop.is_alive())


if __name__ == "__main__":
    unittest.main()
