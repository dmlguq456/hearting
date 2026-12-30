#!/usr/bin/env python3
"""A delivery opens with what happened, in every window that shows it whole, and is known as before."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import contextlib
import importlib.util
import io
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "tools")]

import codex_queue_delivery as queue  # noqa: E402
import delivery_first_line  # noqa: E402
import dispatch_completion_join as join  # noqa: E402
import dispatch_notice_receipt as notice_receipt  # noqa: E402
import dispatch_pending_delivery as pending  # noqa: E402
import dispatch_recipient_receipt as recipient  # noqa: E402
import dispatch_session_sweep as sweep  # noqa: E402
import dispatch_supervision as supervision  # noqa: E402
import dispatch_terminal_commit as terminal  # noqa: E402
import notice_text  # noqa: E402
import peer_steward_native  # noqa: E402
import session_notice  # noqa: E402
import session_tidy  # noqa: E402
import work_intent  # noqa: E402
from route_identity import route_hash, route_id_from_hash  # noqa: E402

SID = "thread-first-line"
ASKED = "정리 버튼 색을 고친다"
OPENING = {"ko": "Hearting 알림 — ", "en": "Hearting notice — "}
# What a first line never holds: a field, an attempt or route id, an agent's order.
INNER = re.compile(r"reason=|\batt-|\brt-|required_action|HEARTING_RECEIPT|AGENT_HARNESS|harvest|classification|supervisor")


def load(name, file):
    spec = importlib.util.spec_from_file_location(name, HERE / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def language(lang):
    return mock.patch.dict(os.environ, {"FLEET_NOW_LANG": lang})


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve() / "dispatch"
        self.root.mkdir()
        self.jobs = self.root / "jobs.log"
        self.jobs.touch()
        for name in ("ensure_normal_runner", "request_dispatch_reconciliation"):
            patch = mock.patch("peer_obligations." + name, return_value=False)
            patch.start()
            self.addCleanup(patch.stop)

    def work(self, number=1, *, asked=ASKED, summary=True, status="done", carrier="codex-native-queue", **fields):
        """One registered owner with its sealed route, its row and, when it finished, its sealed summary."""
        attempt = f"att-{number:032x}"
        path = self.root / f"route-{number}.json"
        route = {"artifact_root": str(self.root / "artifacts"), "capability": "autopilot-code", "nodes": [],
                 "number": number, **({"work_request": {"text": "Intent: " + asked}} if asked else {})}
        route["route_hash"] = route_hash(route)
        route["route_id"] = route_id_from_hash(route["route_hash"])
        path.write_text(json.dumps(route), encoding="utf-8")
        meta = {"attempt_id": attempt, "attempt_schema_version": "2", "worker_type": "owner", "dispatch_depth": "1",
                "registered_worker": "1", "harness": "codex", "workflow_completion": "runtime-v1",
                "note": "completed-marker", "failure_class": "pass", "parent_sid": SID,
                "parent_completion_delivery": carrier, "owner_route_file": str(path),
                "owner_route_id": route["route_id"], "owner_route_hash": route["route_hash"], **fields}
        with self.jobs.open("a", encoding="utf-8") as out:
            out.write(f"2026-12-30T00:00:0{number}Z\t{status}\t/r\t/w\tbutton-color-{number}\t"
                      + ",".join(f"{key}={value}" for key, value in meta.items() if value) + "\n")
        if summary:
            slot = terminal.terminal_slot(self.root / "artifacts", route["route_id"], attempt)
            slot.mkdir(parents=True)
            (slot / work_intent.SUMMARY_NAME).write_text(
                f"[완료 요약] autopilot-code · route {route['route_id']}\n의도: {asked}\n결과: 완료\n"
                "비용: 걸린 시간 3m 5s · 12k\n산출물: 없음\n", encoding="utf-8")
        return attempt, route

    def completion(self, number=1, *, failed=False, carrier="codex-native-queue", **options):
        attempt, route = self.work(number, summary=not failed, carrier=carrier, **options)
        child = {"attempt_id": attempt, "status": "done", "readiness": "ready", "reason": "completed", "harness": "codex",
                 "required_action": "inspect-done-failure" if failed else "advance-completed",
                 "delivery_classification": "attention" if failed else "success"}
        receipt = {"schema_version": 2, "state": "ready", "children": [child], "job_registry": str(self.jobs),
                   "delivery_classification": child["delivery_classification"], "parent_attempt_id": "-"}
        return pending.create(
            self.root, recipient_kind=carrier, recipient_key=SID, delivery_id=f"delivery-{number:032x}",
            session_generation="", session_generation_supported="0", attempt_ids=[attempt], parent_attempt_id="-",
            route_id=route["route_id"], route_node="_owner", receipt=receipt,
            receipt_digest=pending._canonical_receipt_digest(receipt), row_revisions={attempt: "revision"})

    def notice(self, key, *, harness="codex", subject="s", text="t", action="read-notice", **fields):
        return session_notice.notify(harness, SID, key=key, subject=subject, text=text, required_action=action,
                                     jobs=self.jobs, **fields)

    def batch(self, *records):
        return [(self.root, [{**record, sweep.STORAGE_KEY: SID} for record in records])]

    def single(self, record, **options):
        """What the Codex queue courier sends for one finished work."""
        return queue.native_completion_body(SID, [record], record["receipt"], join.completion_followup_text(
            record["receipt"], jobs=str(self.jobs)), root=self.root, **options)

    def assert_says(self, text, lang, *words, under=None):
        first, _newline, rest = text.partition("\n")
        self.assertTrue(first.startswith((OPENING[lang], notice_text.text("notice.headline.batch_opening", "", lang))), first)
        for word in words:
            self.assertIn(word, first)
        self.assertNotRegex(first, INNER)
        # (The asked words and a sealed summary's own result keep the language they were written in.)
        self.assertEqual(bool(re.search("[가-힣]", re.sub("완료|표를 다시 만든다|" + ASKED, "", first))), lang == "ko", first)
        if under is not None:
            self.assertEqual(rest, under)


class EveryWindowReadsWhatHappened(Base):
    """1: each kind, on each way a window shows it whole; what the agent reads below it is what it read before."""

    def test_a_finished_work_says_the_line_a_claude_window_has(self):
        record = self.completion()
        for lang, said in (("ko", "작업 끝: " + ASKED + " — 완료 (3분 5초)"), ("en", "Work done: " + ASKED + " — 완료 (3m 5s)")):
            with self.subTest(lang=lang), language(lang):
                single = self.single(record)
                self.assertEqual(single.split("\n", 1)[0], OPENING[lang] + said)
                self.assertEqual(sweep.delivery_display_text(self.batch(record)), "↳ " + said)
                self.assertTrue(single.split("\n", 1)[1].startswith("AGENT_HARNESS_COMPLETION_V1\n{"))
                self.assertEqual(single.split("\n", 1)[1], self.single(record, first_line=False))
                body = sweep.delivery_context(self.batch(record))
                self.assert_says(body, lang, said, under=sweep.delivery_context(self.batch(record), first_line=False))

    def test_the_gateway_and_a_turn_gone_on_with_say_it_too(self):
        receipt = self.completion()["receipt"]
        gateway = load("first_line_gateway", "codex-managed-gateway.py")
        for lang in OPENING:
            with self.subTest(lang=lang), language(lang):
                value = gateway.ManagedGateway._context_params(SID, receipt, "dlv-x")
                self.assert_says(value["additionalContext"]["hearting-completion"]["value"], lang, ASKED)
                followup = join.completion_followup_text(receipt, jobs=str(self.jobs))
                line = delivery_first_line.turn_goes_on(delivery_first_line.receipt_first_line(receipt, followup, self.jobs))
                asked = dict(thread_id=SID, turn_id="turn-1", source_turn_id="turn-1", receipt_text="{}", followup=followup,
                             source_messages=[{"item_id": "i", "text": "x"}])
                self.assert_says(peer_steward_native._native_continuation_message(**asked, first_line=line), lang, ASKED,
                                 "이어 감" if lang == "ko" else "goes on",
                                 under=peer_steward_native._native_continuation_message(**asked))

    def test_a_work_without_a_summary_is_named_by_what_was_asked_or_its_title(self):
        cases = [
            (dict(), ("작업이 결과 없이 끝남", "Work ended without a result")),
            (dict(note="dead-worker-blocked", failure_class="blocked"), ("작업이 막힘", "Work held up")),
            (dict(note="dead-worker-fail", failure_class="fail"), ("작업 실패", "Work failed")),
            (dict(note="completed-review-blocking", failure_class="fail", worker_type="review"), ("검토 끝", "Review done")),
        ]
        for number, (fields, said) in enumerate(cases, 1):
            record = self.completion(number, failed=True, **{"note": "dead-worker", "failure_class": "crash", **fields})
            for lang, words in zip(("ko", "en"), said):
                with self.subTest(said=said[1], lang=lang), language(lang):
                    self.assert_says(self.single(record), lang, words, ASKED)
                    self.assert_says(sweep.delivery_context(self.batch(record)), lang, words, ASKED)
        nameless = self.completion(8, failed=True, asked="", note="dead-worker", failure_class="crash")
        with language("ko"):
            self.assert_says(self.single(nameless), "ko", "button-color-8")

    def test_every_supervision_reason_is_told_in_words(self):
        attempt, _route = self.work(status="running")
        for reason in sorted(supervision.REASONS):
            receipt = {"schema_version": 1, "kind": "supervision", "owner_attempt_id": attempt, "reason": reason,
                       "job_registry": str(self.jobs)}
            for lang in OPENING:
                with self.subTest(reason=reason, lang=lang):
                    said = delivery_first_line.receipt_first_line(receipt, "the text", lang=lang)
                    self.assert_says(said, lang, ASKED, delivery_first_line.say(reason, lang))
                    self.assertNotIn(reason, said)

    def test_a_supervision_notice_opens_with_it_on_the_queue_and_in_a_shared_delivery(self):
        self.work(status="running")
        record = supervision.materialize(self.jobs, {f"att-{1:032x}"}, reason="join-deadline")[0]
        for lang, words in (("ko", "오래 기다렸지만 아직 끝나지 않음"), ("en", "it has not ended after a long wait")):
            with self.subTest(lang=lang), language(lang):
                native = notice_receipt.native_text(record["receipt"])
                self.assert_says(native, lang, ASKED, words, under=supervision.render_text(record["receipt"]))
                self.assertIn("reason=join-deadline", native)
                self.assert_says(sweep.delivery_context(self.batch(record)), lang, ASKED, words)
                # One that goes on by itself asks nothing of the person.
                view = {**record, "receipt": {**record["receipt"], "reason": "answer-awaiting-parent"},
                        supervision.CONTINUED_KEY: {"resume_at": "10:00"}}
                with mock.patch.object(supervision, "validate", side_effect=lambda receipt, **_k: receipt):
                    self.assert_says(sweep.delivery_context(self.batch(view)), lang, ASKED,
                                     "스스로 이어 감" if lang == "ko" else "goes on by itself")

    def test_what_a_supervision_text_is_told_by_is_what_it_renders(self):
        source = "".join(re.sub(r'"\s*\n\s*f?"', "", (HERE / "dispatch_supervision.py").read_text(encoding="utf-8")))
        for words in supervision._GOES_ON:
            self.assertEqual(source.count(words), 2, words)      # named once, rendered once

    def test_a_question_a_gate_waits_on(self):
        human = load("first_line_gate_fixture", "human_gate_receipt.test.py")
        import human_gate_receipt
        with tempfile.TemporaryDirectory() as temporary:
            fixture = human.Fixture(Path(temporary).resolve(), human_gate_receipt)
            for lang, words in (("ko", "확인을 기다림"), ("en", "Waiting for your word")):
                with self.subTest(lang=lang), language(lang):
                    native = notice_receipt.native_text(fixture.receipt)
                    self.assert_says(native, lang, words, "owner")
                    self.assertTrue(native.split("\n", 1)[1].startswith("AGENT_HARNESS_HUMAN_GATE_V1\n"))
                    asked = {**fixture.receipt, "interview": True, "questions": 3}
                    self.assertIn("3", delivery_first_line.receipt_first_line(asked, "x", lang=lang))

    def test_every_other_notice(self):
        kinds = [
            (dict(key="steward-check:codex:s:e:1", subject="steward-check", text="Do these now: open: x", action="assign-next"),
             "다음에 맡길 일이 있음", "work to hand out next"),
            (dict(key="steward-check:codex:s:e:5", subject="steward-check", action="assign-next",
                  text="Steward check: work remains. Do these now: 2 peer request(s) queued for you → handle them as they arrive; "
                       "open: Update the button colors → one-off: start a route. Then run it."),
             "다음에 맡길 일이 있음 — Update the button colors", "hand out next — Update the button colors"),
            (dict(key="steward-check:codex:s:e:2", subject="steward-check", text="due", action="run-steward-check"),
             "살펴볼 때가 됨", "time to look over"),
            (dict(key="steward-check:codex:s:e:3", subject="steward-check", text="none", action="release-if-idle"),
             "돌볼 창도 남은 일도 없음", "no session and no work"),
            (dict(key="steward-check:codex:s:e:4", subject="steward-check", text="all", action="tidy-and-release"),
             "모두 끝남", "has finished"),
            (dict(key="capacity-resume:rt-1:9", subject="capacity resume", text="route rt-1 resumed after the usage limit "
                  "reset: state running, owner att-1", action="report-to-user"), "다시 이어짐", "goes on again"),
            (dict(key="capacity-resume:rt-1:8", subject="capacity resume", text="route rt-1 x: state odd"), "이어지지 못함", "needs a look"),
            (dict(key="compute-run:gpu-a-20261230-120000-x", subject="compute run", text="ended", exit_code=3, host="gpu-a"),
             "실행 실패: gpu-a-20261230-120000-x — 종료 코드 3", "Run failed: gpu-a-20261230-120000-x — exit code 3"),
            (dict(key="compute-run-claim:r7:1:codex:s", subject="compute run recipient"), "다른 창이 받음: r7", "another window: r7"),
            (dict(key="experiment:r7:final:a:1:codex:s", subject="experiment final (1/1)"), "실행 끝: r7", "Run ended: r7"),
            (dict(key="frame-answer:q", subject="Frame question answered"), "답이 옴", "was answered"),
            (dict(key="batch-expired:d", subject="Expired completion watch"), "14일", "14 days"),
            (dict(key="route-resume-blocked:rt-1", subject="x"), "이어 시작하지 못함", "could not be started again"),
            (dict(key="native-resume-v1:[]", subject="x"), "끊긴 작업을 이어 감", "goes on"),
            (dict(key="steward-panel:codex:s:1:1", subject="x"), "감독할 창이 바뀜", "supervised"),
            (dict(key="parent-deploy-1", subject="ship deploy ready"), "올릴 준비가 됨", "Ready to put up"),
            (dict(key="something-new", subject="odd internal words"), "새 소식이 있음", "There is news"),
        ]
        for fields, *said in kinds:
            record = self.notice(**fields)
            for lang, words in zip(("ko", "en"), said):
                with self.subTest(key=fields["key"], lang=lang):
                    body = sweep.delivery_context(self.batch(record), lang=lang)
                    self.assert_says(body, lang, words, under=sweep.delivery_context(self.batch(record), lang=lang, first_line=False))
                    self.assertNotIn("odd internal words", body.split("\n", 1)[0])

    def test_several_at_once_say_what_asks_most_of_the_person_and_how_many(self):
        done, failed = self.completion(1), self.completion(2, asked="표를 다시 만든다", failed=True, note="dead-worker-fail", failure_class="fail")
        news = self.notice("steward-check:codex:s:e:1", subject="steward-check", action="assign-next")
        bodies = {sweep.delivery_context(self.batch(*order), lang="ko").split("\n", 1)[0]
                  for order in ((done, failed, news), (news, failed, done), (failed, done, news))}
        self.assertEqual(bodies, {"Hearting 알림 묶음 — 3건, 확인할 것 1건: 작업 실패: 표를 다시 만든다"})
        unit = queue.native_batch_unit_body(self.root, SID, [done, failed], lang="en")
        self.assertRegex(unit.split("\n", 1)[0], "^Hearting notices — 2, 1 to look at: Work failed: ")

    def test_the_opencode_carrier_hands_it_over(self):
        self.completion(carrier="opencode-turn")
        out = io.StringIO()
        with language("ko"), mock.patch.object(sweep, "_state_roots", return_value=[self.root]), \
             mock.patch.object(sys, "stdin", io.StringIO('{"messages": []}')), contextlib.redirect_stdout(out):
            self.assertEqual(sweep.main(["deliver", "--recipient-kind", "opencode-turn", "--session", SID]), 0)
        self.assert_says(json.loads(out.getvalue())["text"], "ko", "작업 끝: " + ASKED)

    def test_a_long_text_keeps_it_above_its_preview_and_its_file(self):
        peer = load("first_line_peer", "peer-message.py")
        record = self.notice("steward-check:codex:s:e:1", subject="steward-check", action="assign-next")
        body = sweep.delivery_context(self.batch(record), lang="ko") + "\n" + "x" * 4000
        runtime = {"harness": "runtime", "session_id": None, "name": "Hearting runtime"}
        envelope = peer._body_reference_envelope(body, Path("/p"), 4000, runtime, "0" * 32)
        self.assert_says(envelope, "ko", "감독 점검")
        self.assertRegex(envelope.split("\n")[1], r"^Long peer message \(4000 UTF-8 bytes\)\. Preview only; do not act on it:$")
        person = {"harness": "claude", "session_id": "s", "name": "n"}
        self.assertTrue(peer._body_reference_envelope(body, Path("/p"), 4000, person, "0" * 32).startswith("Long peer message"))
        with language("ko"):
            self.assert_says(sweep.overflow_pointer(body, self.root, 1000), "ko", "감독 점검")
            self.assertEqual(notice_text.headed("[h]", body).split("\n")[:2], [body.split("\n")[0], "[h]"])
            self.assertEqual(notice_text.headed("[h]", "plain"), "[h]\n\nplain")


class TheCouriersOwnWindows(unittest.TestCase):
    """1, as the courier puts it into the window: the person's answer, a secret one, a steward check."""

    def window(self, harness, *, secret=False, lang="ko"):
        from fixtures.message_questions import MessageQuestionFixture
        fixture = MessageQuestionFixture()
        with fixture, mock.patch.dict(os.environ, {"FLEET_NOW_LANG": lang}):
            fixture.hold_projection_lock()
            signal, envelope = fixture.ask(harness, "asks-" + harness, text="연습 666 색을 고르세요", secret=secret)
            fixture.submit(envelope, "빨강")
            calls, ref, row = fixture.courier(signal)
            self.assertEqual(len(calls), 1, calls)
            text = calls[0]
            if harness == "claude" and not secret:      # what the prompt hook of that very window reads in it
                named = recipient.claude_prompt_bindings(text, signal["session_id"])
                self.assertEqual([delivery for delivery, _digest in named], [fixture.record(signal)["delivery_id"]])
            fixture.consume(signal, text)
            self.assertEqual(fixture.record(signal)["state"], "acked")
            return text

    def test_an_answer_and_a_secret_one(self):
        for harness in ("codex", "opencode", "claude"):
            for lang, said in (("ko", "질문에 답함"), ("en", "Answered")):
                with self.subTest(harness=harness, lang=lang):
                    text = self.window(harness, lang=lang)
                    self.assertEqual(text.split("\n", 1)[0], OPENING[lang] + said + ": 빨강 (연습 666 색을 고르세요)")
                    hidden = self.window(harness, secret=True, lang=lang)
                    self.assertEqual(hidden.split("\n", 1)[0], OPENING[lang] + said + ": •••")
                    self.assertNotIn("빨강", hidden)


class SentTextsAreKnown(Base):
    """2: a text an earlier release sent, with no such line, and one with it are both known, and nothing else is."""

    def owned(self, record, text, *, batch):
        client = queue.native_client_message_id(SID, [record["delivery_id"]], batch=batch)
        return queue.wholly_ours(self.root, SID, client, [{"type": "text", "text": text}], record["receipt"])

    def texts(self, record):
        for lang in OPENING:
            with language(lang):
                for first_line in (True, False):
                    yield lang, first_line, False, self.single(record, first_line=first_line)
                    yield lang, first_line, True, queue.native_batch_unit_body(self.root, SID, [record], first_line=first_line)

    def test_a_waiting_queue_item_is_ours_only_to_the_letter(self):
        for record in (self.completion(1), self.completion(2, failed=True, note="dead-worker-fail", failure_class="fail")):
            for sent, first_line, batch, text in list(self.texts(record)):
                for reader in OPENING:
                    with self.subTest(sent=sent, reader=reader, first_line=first_line, batch=batch), language(reader):
                        self.assertTrue(self.owned(record, text, batch=batch))
                        self.assertFalse(self.owned(record, "이거 뭐야?\n" + text, batch=batch))
                        if first_line:
                            line, rest = text.split("\n", 1)
                            for edited in (line + " 이거 뭐야?", OPENING["ko"] + "이건 하지 마", OPENING["en"]):
                                self.assertFalse(self.owned(record, edited + "\n" + rest, batch=batch), edited)

    def test_a_prompt_is_bound_to_its_records(self):
        first, second = self.completion(1), self.completion(2)
        texts = [text for _lang, _line, _batch, text in self.texts(first)]
        for text in texts:
            with self.subTest(text=text[:60]):
                # (A batch's text goes on under its last marker, and was never bound this way.)
                self.assertEqual(recipient.bound_delivery_ids(text, SID, [self.root]),
                                 [first["delivery_id"]] if "AGENT_HARNESS_COMPLETION_V1\n" in text else [])
                view = {**first, sweep.STORAGE_KEY: SID}
                self.assertEqual(len(recipient.delivered_in([text], view, SID)), 1)
                _fresh, carried, missing = sweep.split_carried(self.batch(first), text)
                self.assertEqual(len(carried), 1)
        two = queue.native_completion_body(SID, [first, second], first["receipt"], "x", root=self.root)
        self.assertEqual(len(recipient.bound_delivery_ids(two, SID, [self.root])), 2)

    def test_an_opencode_conversation_holds_it_in_either_form(self):
        record = self.completion(carrier="opencode-turn")
        with mock.patch.object(pending, "_replacement_disposition", return_value=""):
            pending.claim(self.root, SID, record["delivery_id"], claim_owner="o", lease_seconds=30, jobs=self.jobs,
                          require_generation_proof=False)
        view = {**pending.read(self.root, SID, record["delivery_id"])}
        bare = sweep.delivery_context(self.batch(view), lang="ko", first_line=False)
        line = delivery_first_line.first_line(self.batch(view), bare, "ko")
        for text, known in ((bare, True), (line + "\n" + bare, True), ("Hearting 알림 — 이름이 바뀐 작업\n" + bare, True),
                            (line + "\n이거 뭐야?\n" + bare, False), (line + "\n" + bare + "\n고쳐 줘", False)):
            messages = [{"info": {"sessionID": SID, "role": "user"}, "parts": [{"type": "text", "text": text}]}]
            with self.subTest(text=text[:70], known=known), language("en"):
                found = sweep._opencode_delivery_expectations([self.root], "opencode-turn", SID, messages)
                self.assertEqual([item["text"] for item in found], [text] if known else [])


class ThePersonsWordsStayTheirs(Base):
    """3: a delivery is never read as the person's words, and a text that opens like one stays theirs."""

    def test_no_delivery_becomes_the_persons_words(self):
        import goal_line
        import prompt_recall_query
        record = self.completion()
        waiting = supervision.materialize(self.jobs, {self.work(3, status="running")[0]}, reason="join-deadline")[0]
        check = self.notice("steward-check:codex:s:e:1", subject="steward-check", action="assign-next")
        followup = join.completion_followup_text(record["receipt"], jobs=str(self.jobs))
        for lang in OPENING:
            with language(lang):
                line = delivery_first_line.receipt_first_line(record["receipt"], followup, self.jobs)
                marked = "\n" + recipient.receipt_marker(waiting, SID)
                texts = [self.single(record), *(sweep.delivery_context(self.batch(one)) for one in (record, waiting, check)),
                         sweep.delivery_context(self.batch(record, waiting, check)), notice_receipt.native_text(waiting["receipt"]) + marked,
                         sweep.delivery_context(self.batch(check)) + "\n\n(runtime-from: runtime [?] Hearting runtime ; ref=" + "0" * 32 + ")",
                         peer_steward_native._native_continuation_message(
                             thread_id=SID, turn_id="t", source_turn_id="t", receipt_text="{}", followup=followup, source_messages=[
                                 {"item_id": "i", "text": "x"}], first_line=delivery_first_line.turn_goes_on(line))]
                self.assertTrue(all(map(notice_text.first_line_of, texts)))
                for text in (*texts, *map(notice_text.under_first_line, texts), texts[0][:2000].ljust(2000, "x")):
                    with self.subTest(lang=lang, text=text[:80]):
                        self.assertEqual(work_intent._human_text(text), "")
                        self.assertEqual(goal_line.own_words(text), "")
                        self.assertFalse(prompt_recall_query.typed_by_person(text))

    def test_a_line_the_person_types_or_quotes_is_theirs(self):
        import goal_line
        import prompt_recall_query
        record = self.completion()
        text = self.single(record)
        line, marker = text.split("\n", 1)[0], text.rsplit("\n", 1)[1]
        for lang in OPENING:
            for typed in (OPENING[lang] + "작업 끝: 내가 쓴 글", line, line + "\n이거 무슨 알림이야?"):
                with self.subTest(typed=typed):
                    self.assertEqual(work_intent._human_text(typed), typed)
                    self.assertEqual(goal_line.own_words(typed), typed)
                    self.assertTrue(prompt_recall_query.typed_by_person(typed))
                    self.assertEqual(recipient.bound_delivery_ids(typed, SID, [self.root]), [])
        # 12-30 15:57: the first lines of a notice pasted, and 「이거 무슨 알림이야?」 under them; an earlier release's too.
        check = self.notice("steward-check:codex:s:e:1", subject="steward-check", action="assign-next")
        waiting = supervision.materialize(self.jobs, {self.work(3, status="running")[0]}, reason="join-deadline")[0]
        for lang in OPENING:
            with language(lang):
                sent = [self.single(record), notice_receipt.native_text(waiting["receipt"]),
                        *(sweep.delivery_context(self.batch(one)) for one in (record, check, waiting))]
            for whole in (*sent, *map(notice_text.under_first_line, sent)):
                for count in (1, 2):
                    asked = "이거 무슨 알림이야? 하던 일은 멈춰 줘."
                    typed = "\n".join([*whole.split("\n")[:count], asked])
                    with self.subTest(lang=lang, count=count, quoted=whole[:50]):
                        # The one line a panel keeps of it is what was asked, however it stands under the quotation.
                        for under, shown in ((typed, asked), (typed.replace(asked, "\n" + asked + "\n둘째 줄"), asked)):
                            self.assertEqual(session_tidy.prompt_first_line(under), shown)
                        self.assertEqual(session_tidy.prompt_first_line(whole + "\n" + "HEARTING_RECEIPT_V1 delivery-1 " + "a" * 64),
                                         session_tidy.prompt_first_line(whole.split("\n")[0], received=True))
                        self.assertEqual(work_intent._human_text(typed), typed)
                        self.assertTrue(goal_line.own_words(typed))          # (cut to its own length)
                        self.assertTrue(prompt_recall_query.typed_by_person(typed))
        under = text.split("\n", 1)[1]
        for typed in (line + "\n" + marker, line + "\n이거 무슨 알림이야?\n" + marker,
                      OPENING["ko"] + "이거 무슨 알림이야?\n" + under, "이거 무슨 알림이야?\n" + text):
            with self.subTest(typed=typed[:60]):
                self.assertEqual(recipient.bound_delivery_ids(typed, SID, [self.root]), [])

    def test_a_marker_in_an_answer_never_reaches_the_line(self):
        marker = "HEARTING_RECEIPT_V1 delivery-" + "a" * 32 + " " + "b" * 64
        self.assertNotIn("HEARTING_RECEIPT_V1", delivery_first_line._plain("Answered: " + marker))
        self.assertEqual(delivery_first_line._plain("a\nb\x1b[31m\tc"), "a b [31m c")


class TheTextGoesAnyway(Base):
    """4: a line that cannot be made, or has no room, leaves the text as it was; it keeps nothing back and scans nothing."""

    def test_a_failure_leaves_the_text_alone(self):
        record = self.completion()
        for broken in ("_words", "_receipt", "_plain"):
            with self.subTest(broken=broken), mock.patch.object(delivery_first_line, broken, side_effect=RuntimeError("x")):
                self.assertEqual(self.single(record), self.single(record, first_line=False))
                self.assertEqual(sweep.delivery_context(self.batch(record)), sweep.delivery_context(self.batch(record), first_line=False))
        gone = self.completion(2, failed=True)
        self.jobs.write_text("")
        self.assertEqual(self.single(gone), self.single(gone, first_line=False))

    def test_the_line_takes_no_other_records_room(self):
        records = [self.completion(number) for number in (1, 2, 3)]
        plain = sweep.delivery_context(self.batch(*records), first_line=False)
        for limit, lined in ((len(plain), False), (len(plain) + 400, True)):
            with self.subTest(limit=limit):
                text, chosen, rest = sweep.fit(self.batch(*records), sweep.delivery_context, limit)
                self.assertEqual((sum(len(held) for _root, held in chosen), rest), (3, []))
                self.assertEqual(notice_text.under_first_line(text), plain)
                self.assertEqual(text != plain, lined)
        line = "Hearting notice — x"
        fits, over, long = "a" * 100, "a" * (notice_text.CARRIER_BYTES - 1024), "a" * (notice_text.CARRIER_BYTES + 1)
        self.assertEqual([notice_text.with_first_line(line, body) != body for body in (fits, over, long)], [True, False, True])
        self.assertEqual(notice_text.with_first_line("", fits), fits)

    def test_it_reads_no_registry_again(self):
        import dispatch_registry_cache as cache
        records = [self.completion(1), self.completion(2, failed=True, note="dead-worker-fail", failure_class="fail")]
        def reads(first_line):
            cache._CACHE.clear()
            before = cache._METRICS["content_reads"]
            self.assertEqual(bool(notice_text.first_line_of(sweep.delivery_context(self.batch(*records), first_line=first_line))), first_line)
            return cache._METRICS["content_reads"] - before
        self.assertEqual(reads(True), reads(False))


if __name__ == "__main__":
    unittest.main()
