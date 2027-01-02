"""12-16: a framed route's direction check (frame-review) as a DISCUSSION box at the top of the work tab (the person:
"사용자와 직접 토론하는 라우팅도 있잖아? 그건 작업에 떠야할거고", "토론은 그냥 프롬프트 창에서 해도 상관없지?").

1. the facts come from the records the check already writes; a missing or broken record gives none;
2. the box stands while the check is open and, once it ended, as long as a route result does; a session's closed check whose
   route row has left is still drawn and never counted as a route;
3. open: title, `frame · 물을 것 N`, `◑ 답 필요: …` only while a question of this route is answered here; a press opens it;
4. ended: conclusion, `정한 것 N` (`· 대신 정함` when the supervisor answered), what stays open, the next work (a press opens it);
5. the DISPATCH `frame → ??` line does not stand beside its box; without facts the old line stands;
6. the same in the three harnesses' windows; 7. short of cells and short of rows.

The review of #2530 (its eight findings, each reproduced here; `R1`..`R8` in the test names):
R1 only a box that is drawn takes its route out of DISPATCH, and the ROUTE popup shows every route;
R2 a broken string, R3 a record that is not a file, cost only that check's box and never hold the pass;
R4 `끝` only once the ledger released that round's gate, the next work only once its start is recorded;
R5 only records of this route and round, and who decided only from the answer's own source;
R6 the conclusion is what the person picked; R7 the next work's arrow opens that work, or there is no arrow;
R8 many routes are read once, not at every pass; and the review's smaller points (the `⇄N` count, the next closed
candidate, the `답 필요` line's question, the tab row short of cells).
"""
import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [
        sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"),
        "--direct-run", sys.executable, *sys.orig_argv[1:],
    ])

import hashlib
import json
import subprocess
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "utilities")]
RENDERER = ROOT / "utilities/session-shell/panel-view.cjs"
BLOCK_INPUT = ROOT / "utilities/session-shell/block-input.cjs"

from fleet import frame_discussion, session_panel  # noqa: E402
from fleet.explorer import live  # noqa: E402
import frame_interview as FI  # noqa: E402
import route_plan as RP  # noqa: E402
import workflow_state as WS  # noqa: E402

NOW = 1_800_000_000.0
FRAME, CODE = "rt-frame0000000001", "rt-code00000000001"
HASH = "sha256:" + "f" * 64
TITLE = "케언 접속 방식 정하기"
QUESTION = "어느 방식을 기본으로 할까요?"
OUTCOME = "사설 접속을 기본으로 둔다. 그 밖은 뒤에."
LABELS = ("사설 접속을 기본으로", "공개 주소")


def option(label):
    return {"label": label, "means": label + "로 간다"}


def interview(questions=2, *, labels=LABELS, open_="휴대폰 접속은 나중에", outcome=OUTCOME, route=FRAME, qid="route-choice",
              proposals=False, both=False, recommended=0, number=1):
    asked = [{"id": qid, "topic": "접속 방식", "question": QUESTION, "kind": "choice",
              "options": [option(label) for label in labels], "recommended": recommended},
             {"id": "phone", "topic": "휴대폰", "question": "휴대폰도?", "kind": "yes-no",
              "options": [option("나중에"), option("지금")], "recommended": 0}]
    value = {"schema": "frame_interview_v1", "route_id": route, "round": number, "understanding": "접속 방식을 정한다. 그 뒤.",
             "brief": {"open": open_, "outcome": outcome}, "questions": asked[:questions]}
    if proposals:
        # The route question the runtime registers: its first option selects a proposal, the second selects none (the
        # runtime's `declined`) unless ``both`` carry one.
        value["route_proposals"] = {"question": qid, "by_option": {label: {
            "summary": label + " 경로", "execution_scope": "complete",
            "legs": [{"capability": "autopilot-code", "shape": "staged", "intensity": "standard"}]}
            for label in labels[:2 if both else 1]}}
    return value


class Records:
    """The frame records of one check in a temporary cycle, written by the product's own writers where it has them: the
    agreed intent (`render_intent`), the route decision (`route_plan`) and the gate's raise and release (the workflow
    ledger). ``actor`` answers (None: still open); ``release`` is the gate's state (``blocked``, ``proceed``, ``revise``,
    ``stop``, or None for no ledger at all)."""

    def __init__(self, case, actor="user", *, questions=2, choice=0, note=None, correction=None, release="proceed",
                 write_answers=True, intent=True, decision=True, started=True, ledger_answers=True, route=FRAME,
                 answer_extra=None, **kwargs):
        temp = tempfile.TemporaryDirectory()
        case.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        self.frame = self.folder / "shards/frame"
        self.round = self.frame / "round-1"
        self.round.mkdir(parents=True)
        self.interview = interview(questions, route=route, **kwargs)
        self.write("round-1/interview.json", self.interview)
        self.journal = self.folder / "ledger" / FRAME / "journal.jsonl"
        self.ledger = None
        if release is not None:
            self.ledger = WS.WorkflowLedger(FRAME, HASH, root=self.folder / "ledger")
            self.raise_gate(self.round)
        self.answers = None
        if actor is None:
            return
        qid = self.interview["questions"][0]["id"] if questions else "route-choice"
        given = {qid: {"choice": choice, **({"note": note} if note else {})}, "phone": {"choice": 0}}
        self.answers = {"actor_kind": actor, "understanding_confirmed": correction is None,
                        **({"correction": correction} if correction else {}), "route_id": FRAME, "round": 1,
                        "answers": dict(list(given.items())[:questions]), **(answer_extra or {})}
        if write_answers:
            self.write("round-1/answers.json", self.answers)
        if intent:
            rendered = FI.render_intent(self.interview, self.answers, now="2026-12-16")
            self.write("round-1/intent.md", rendered)
            self.write("intent.md", rendered)
        if decision and intent:
            self.decide(started=started)
        if release in ("proceed", "revise"):
            self.ledger.set_workflow_state("RUNNING", evidence={
                "released_gate": "frame-review", "released_by": actor, "actor_kind": actor, "decision": release,
                "answers": self.answers if ledger_answers else None})
        elif release == "stop":
            self.ledger.set_workflow_state("CANCELLED", evidence={
                "gate": "frame-review", "abandon_reason": "operator-decision", "released_by": actor, "actor_kind": actor})

    def raise_gate(self, folder, digest=False):
        path = folder / "interview.json"
        evidence = {"gate": "frame-review", "artifact": str(path), "interview": True, "questions": 2}
        if digest:
            evidence["artifact_sha256"] = hashlib.sha256(path.read_bytes()).hexdigest()
        self.ledger.set_workflow_state("BLOCKED_HUMAN_GATE", evidence=evidence)

    def decide(self, *, started=True, frame_route=None, selected=None):
        chosen = FI.route_choice(self.interview, self.answers)
        label = selected or (chosen["label"] if chosen and chosen["state"] == "selected" else LABELS[0])
        decision = RP.build_decision(
            frame_route=frame_route or {"route_id": FRAME, "route_hash": HASH, "cycle_id": "cyc_" + "1" * 32},
            selected=label, reason="", briefs=[],
            intent={"path": "shards/frame/intent.md", "sha256": hashlib.sha256((self.frame / "intent.md").read_bytes()).hexdigest()},
            proposal={"summary": label, "legs": [{"capability": "autopilot-code", "shape": "staged", "intensity": "standard",
                                                  "field": "code"}]},
            first_leg_compose={"capability": "autopilot-code", "shape": "staged", "intensity": "standard"})
        record = RP.build_record(decision, {"route": {"route_id": CODE, "route_hash": "sha256:" + "c" * 64,
                                                      "route_file": ".runtime/routes/%s.json" % CODE}})
        if started:
            receipt = {"state": "started", "launches": 1, "route_id": CODE}
            encoded = json.dumps(receipt, sort_keys=True, ensure_ascii=False)
            record = RP.bind_first_leg(record, {"start_receipt": json.loads(encoded),
                                                "receipt_digest": "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()})
        (self.frame / "route-decision.json").write_bytes(RP.render(record))

    def write(self, name, value):
        """(A JSON record is written as its writers do, `\\u` escapes and all: an unpaired surrogate reads back as one.)"""
        path = self.frame / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value if isinstance(value, str) else json.dumps(value, ensure_ascii=True), encoding="utf-8",
                        errors="replace")

    def record(self):
        return {"route_id": FRAME, "route_hash": HASH, "artifact_root": str(self.folder)}

    def patches(self):
        return (mock.patch.object(frame_discussion, "_cycle_output", lambda record: (self.folder, self.folder)),
                mock.patch.object(frame_discussion, "_journal_paths", lambda record, jobs: [self.journal], create=True))

    def facts(self):
        cycle, ledger = self.patches()
        with cycle, ledger:
            return frame_discussion.facts(self.record())


def clear_caches():
    for name in ("_FILES", "_CYCLES", "_LISTS", "_ROOTS"):
        getattr(frame_discussion, name, {}).clear()


def begin_pass():
    getattr(frame_discussion, "begin_pass", lambda: None)()


class Case(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "ko"})
        patcher.start()
        self.addCleanup(patcher.stop)
        clear_caches()
        self.addCleanup(clear_caches)


class FromTheRecords(Case):
    def test_1_open_and_answered_checks(self):
        self.assertEqual(Records(self, None, release="blocked").facts(), {"state": "open", "questions": 2, "ask": QUESTION})
        self.assertIsNone(Records(self, None, release=None).facts(), "no ledger read: neither open nor done")
        self.assertEqual(Records(self, None, questions=0, release="blocked").facts(),
                         {"state": "open", "questions": 0, "ask": "접속 방식을 정한다."})
        done = Records(self, "user").facts()
        self.assertEqual((done["state"], done["decided"], done["on_behalf"], done["result"], done["declined"], done["remaining"]),
                         ("done", 2, False, "사설 접속을 기본으로", False, "휴대폰 접속은 나중에"))
        self.assertEqual(done["next"], {"route_id": CODE, "capability": "autopilot-code", "shape": "staged",
                                        "intensity": "standard", "field": "code"})
        self.assertTrue(Records(self, "supervisor").facts()["on_behalf"])
        self.assertEqual(Records(self, "user", decision=False).facts()["next"], {})
        self.assertEqual(Records(self, "user", open_="None recorded.").facts()["remaining"], "")
        self.assertEqual(Records(self, "user", open_="").facts()["remaining"], "")

    def test_1_a_missing_or_broken_record_gives_no_facts(self):
        broken = Records(self, None, release="blocked")
        broken.write("round-1/interview.json", "{not json")
        self.assertIsNone(broken.facts())
        broken = Records(self, "user", ledger_answers=False)
        broken.write("round-1/answers.json", "[1, 2")
        self.assertIsNone(broken.facts())
        self.assertIsNone(Records(self, None, route="rt-other000000000001", release="blocked").facts())
        empty = Records(self, None, release="blocked")
        (empty.frame / "round-1/interview.json").unlink()
        self.assertIsNone(empty.facts())
        # A broken next-route record costs only the box, never the panel.
        broken = Records(self, "user")
        broken.write("route-decision.json", "{")
        self.assertIsNone(broken.facts())
        with mock.patch.object(frame_discussion, "_cycle_output", side_effect=ValueError("frame-cycle-unavailable")):
            self.assertIsNone(frame_discussion.facts({"route_id": FRAME, "artifact_root": "/nonexistent"}))
        self.assertIsNone(frame_discussion.facts({}))

    def test_1_a_later_round_without_an_answer_is_the_open_one(self):
        records = Records(self, "user", release="revise", intent=False)
        records.write("round-2/interview.json", interview(1, number=2))
        records.raise_gate(records.frame / "round-2")
        self.assertEqual(records.facts(), {"state": "open", "questions": 1, "ask": QUESTION})


class R2BrokenStrings(Case):
    """A string the panel's projection could not write costs only that check's box (the review: one unpaired surrogate in a
    finished check emptied every session's question board)."""

    BAD = "\ud800"

    def test_r2_a_broken_string_anywhere_gives_no_facts(self):
        open_ = Records(self, None, release="blocked")
        open_.write("round-1/interview.json", json.dumps({**open_.interview, "questions": [
            {**open_.interview["questions"][0], "question": "어느 " + self.BAD}]}))
        self.assertIsNone(open_.facts(), "the open question")
        label = Records(self, "user", labels=("사설 " + self.BAD, "공개"), decision=False)
        self.assertIsNone(label.facts(), "the option's name")
        # (the ledger cannot hold such a string, its writer refuses it: the answer file is read)
        note = Records(self, "user", choice="none", note="직접 " + self.BAD, decision=False, ledger_answers=False)
        self.assertIsNone(note.facts(), "an off-menu note")
        remaining = Records(self, "user", open_="쟁점 " + self.BAD, decision=False)
        self.assertIsNone(remaining.facts(), "what stays open")
        upcoming = Records(self, "user")
        record = json.loads((upcoming.frame / "route-decision.json").read_text())
        record["decision"]["first_leg_compose"]["intensity"] = self.BAD
        (upcoming.frame / "route-decision.json").write_text(json.dumps(record, ensure_ascii=True))
        self.assertIsNone(upcoming.facts(), "the next work's intensity")

    def test_r2_the_shared_publication_keeps_the_other_sessions(self):
        import human_wait_state
        broken = Records(self, "user")
        record = json.loads((broken.frame / "route-decision.json").read_text())
        record["decision"]["first_leg_compose"]["intensity"] = self.BAD
        (broken.frame / "route-decision.json").write_text(json.dumps(record, ensure_ascii=True))
        good = Records(self, "user")
        rows = []
        for records, rid in ((broken, FRAME), (good, FRAME)):
            found = records.facts()
            rows.append({"id": rid, "shape": "framed", **({"direction": found} if found else {})})
        self.assertNotIn("direction", rows[0])
        self.assertIn("direction", rows[1])
        panels = {"claude\0broken": [rows[0]], "codex\0other": [rows[1], {"id": CODE, "title": "다른 세션의 경로"}]}
        json.dumps(panels, ensure_ascii=False).encode("utf-8")      # the projection's own weighing (`publish_cache`)
        self.assertTrue(human_wait_state.publish_cache({"items": [], "complete": True, "observed_at": NOW, "route_panels": panels}))
        published = human_wait_state._read_cache_file()
        self.assertTrue(published["complete"])
        self.assertEqual(sorted(published["route_panels"]), ["claude\0broken", "codex\0other"])

    def test_r2_the_panel_drops_a_box_it_could_not_send(self):
        bad = {**DONE, "result": "결론 " + self.BAD}
        model = panel([frame_row(bad, done=True), frame_row(DONE, done=True, id="rt-good0000000001")])
        self.assertEqual([box["id"] for box in model["directions"]], ["rt-good0000000001"])
        json.dumps(model, ensure_ascii=False).encode("utf-8")


class R3NotAFile(Case):
    """A frame record that is not a regular file (a FIFO no one writes) is refused without waiting."""

    def fifo_records(self, name, **kwargs):
        records = Records(self, "user", **kwargs)
        path = records.frame / name
        path.unlink(missing_ok=True)
        os.mkfifo(path)
        return records, path

    def within(self, call, seconds=3.0):
        done = []
        worker = threading.Thread(target=lambda: done.append(call()), daemon=True)
        worker.start()
        worker.join(seconds)
        return done, worker

    def release_reader(self, path):
        try:
            os.close(os.open(path, os.O_WRONLY | os.O_NONBLOCK))      # a reader still waiting gets its end of file
        except OSError:
            pass

    def test_r3_a_fifo_answer_does_not_hold_the_pass_and_the_next_route_is_read(self):
        for name, kwargs in (("round-1/answers.json", {"ledger_answers": False}), ("intent.md", {}),
                             ("route-decision.json", {}), ("round-1/interview.json", {})):
            records, path = self.fifo_records(name, **kwargs)
            good = Records(self, "user")
            done, worker = self.within(lambda: (records.facts(), good.facts()))
            in_time = bool(done)
            self.release_reader(path)
            worker.join(5)
            self.assertTrue(in_time, name + ": the read waited on a FIFO")
            broken, fine = done[0]
            if name != "intent.md" or broken is None:
                self.assertTrue(broken is None or broken["next"] == {}, (name, broken))
            self.assertEqual(fine["state"], "done", name)

    def test_r3_the_ledger_and_an_answer_of_another_kind(self):
        records = Records(self, "user", ledger_answers=False)
        (records.frame / "round-1/answers.json").unlink()
        (records.frame / "round-1/answers.json").mkdir()
        self.assertIsNone(records.facts())
        records = Records(self, "user")
        records.journal.unlink()
        os.mkfifo(records.journal)
        done, worker = self.within(records.facts)
        in_time = list(done)
        self.release_reader(records.journal)
        worker.join(5)
        self.assertEqual(in_time, [None])


class R4OnlyWhatTheLedgerReleased(Case):
    def test_r4_answered_and_not_released_is_not_done(self):
        # The conversation path writes the answer and the intent before it releases; a release that failed stays blocked.
        written = Records(self, "user", release="blocked")
        self.assertTrue((written.frame / "intent.md").is_file())
        self.assertEqual(written.facts()["state"], "open")
        # No ledger read at all: an answered check is not said to be done.
        self.assertIsNone(Records(self, "user", release=None).facts())

    def test_r4_the_board_releases_first(self):
        # The question board releases with the person's answer and writes nothing else; the box reads the released answer.
        board = Records(self, "user", write_answers=False, intent=False)
        found = board.facts()
        self.assertEqual((found["state"], found["result"], found["on_behalf"], found["next"]),
                         ("done", "사설 접속을 기본으로", False, {}))

    def test_r4_revise_stop_and_another_rounds_release(self):
        self.assertIsNone(Records(self, "user", release="revise", intent=False).facts())
        self.assertIsNone(Records(self, "user", release="stop", intent=False).facts())
        records = Records(self, "user")
        records.write("round-2/interview.json", interview(1, number=2))       # its gate not raised yet
        self.assertIsNone(records.facts())
        # A raise bound by digest: a round whose question changed since is not that raise's.
        records = Records(self, None, release=None)
        records.ledger = WS.WorkflowLedger(FRAME, HASH, root=records.folder / "ledger")
        records.raise_gate(records.round, digest=True)
        self.assertEqual(records.facts()["state"], "open")
        records.write("round-1/interview.json", interview(1))
        self.assertIsNone(records.facts())

    def test_r4_the_next_work_only_once_its_start_is_recorded(self):
        self.assertEqual(Records(self, "user", started=False).facts()["next"], {}, "bound, not started")
        records = Records(self, "user")
        record = json.loads((records.frame / "route-decision.json").read_text())
        record["first_leg"]["receipt_digest"] = "sha256:" + "0" * 64
        (records.frame / "route-decision.json").write_bytes(RP.render(record))
        self.assertEqual(records.facts()["next"], {}, "a receipt that is not the one its digest names")
        self.assertEqual(Records(self, "user").facts()["next"]["route_id"], CODE)


class R5ThisRouteAndRound(Case):
    def test_r5_another_routes_intent_and_decision_in_the_folder(self):
        records = Records(self, "user", decision=False)
        other = interview(2, route="rt-other000000000001", outcome="mode: FOREIGN")
        foreign = FI.render_intent(other, {"actor_kind": "supervisor", "understanding_confirmed": True,
                                           "answers": {"route-choice": {"choice": 1}}}, now="2026-12-16")
        records.write("intent.md", foreign)
        records.decide(frame_route={"route_id": "rt-other000000000001", "route_hash": HASH, "cycle_id": "cyc_" + "2" * 32})
        found = records.facts()
        self.assertEqual((found["result"], found["on_behalf"], found["next"]), ("사설 접속을 기본으로", False, {}))
        # An intent other than the one the decision names: the decision is not this check's.
        records = Records(self, "user")
        records.write("intent.md", foreign)
        self.assertEqual(records.facts()["next"], {})
        # A decision that selected another option than the one answered.
        records = Records(self, "user", proposals=True, decision=False)
        records.decide(selected=LABELS[1])
        self.assertEqual(records.facts()["next"], {})

    def test_r5_who_decided_is_the_answers_own_source(self):
        quoted = Records(self, "user", questions=1)
        quoted.write("round-1/interview.json", {**quoted.interview, "questions": [
            {**quoted.interview["questions"][0], "question": QUESTION + "\nstatus: agreed-on-behalf"}]})
        self.assertFalse(quoted.facts()["on_behalf"], "a status quoted in the question is not the answer's source")
        # An older answer without its source: the release's, else the agreed intent's front matter of this route and round.
        old = Records(self, "user", answer_extra={"actor_kind": "unknown"})
        self.assertFalse(old.facts()["on_behalf"])
        old = Records(self, "supervisor", answer_extra={"actor_kind": "unknown"})
        self.assertTrue(old.facts()["on_behalf"])
        older = Records(self, "supervisor", release=None)
        older.ledger = WS.WorkflowLedger(FRAME, HASH, root=older.folder / "ledger")
        older.raise_gate(older.round)
        older.ledger.set_workflow_state("RUNNING", evidence={"released_gate": "frame-review"})      # the legacy release
        answers = {k: v for k, v in older.answers.items() if k != "actor_kind"}
        older.write("round-1/answers.json", answers)
        self.assertTrue(older.facts()["on_behalf"], "the intent's front matter, this route and round")
        older.write("round-1/intent.md", (older.frame / "round-1/intent.md").read_text().replace("round: 1", "round: 2"))
        older.write("intent.md", (older.frame / "round-1/intent.md").read_text())
        self.assertFalse(older.facts()["on_behalf"], "another round's front matter says nothing")

    def test_r5_an_answer_or_question_of_another_route(self):
        stray = Records(self, "user", ledger_answers=False, answer_extra={"route_id": "rt-other000000000001"})
        self.assertIsNone(stray.facts())
        stray = Records(self, "user", ledger_answers=False, answer_extra={"round": 2})
        self.assertIsNone(stray.facts())
        unbound = Records(self, None, release="blocked")
        unbound.write("round-1/interview.json", {k: v for k, v in unbound.interview.items() if k != "route_id"})
        self.assertIsNone(unbound.facts())


class R6WhatThePersonPicked(Case):
    def test_r6_the_chosen_option(self):
        self.assertEqual(Records(self, "user", choice=1).facts()["result"], "공개 주소")
        self.assertEqual(Records(self, "user", labels=("사설 접속 (권장)", "공개")).facts()["result"], "사설 접속")
        for label in ("진행", "이대로 진행", "진행 (권장)", "기존 지시대로 진행", "예"):
            self.assertEqual(Records(self, "user", labels=(label, "멈춤"), outcome="**A를 택한다.** 그 까닭.").facts()["result"],
                             "A를 택한다.", label)

    def test_compound_affirmations_show_the_proposal_in_the_panel(self):
        for lead in ("예,", "네,"):
            for plan in ("권장안대로", "제안대로"):
                for ending in ("", " 진행"):
                    label = f"{lead} {plan}{ending}"
                    with self.subTest(label=label):
                        self.assertEqual(frame_discussion.answer_word(label), "yes")
                        found = Records(self, labels=(label, "보류"), proposals=True, note="이유는 비용.",
                                        outcome="목록을 유지한다. 세부 설명.").facts()
                        box, = panel([frame_row(found, done=True)])["directions"]
                        self.assertEqual(box["lines"][0]["text"], "목록을 유지한다.")

    def test_compound_affirmations_require_an_exact_label(self):
        self.assertEqual(frame_discussion.answer_word("네,  제안대로 진행! (권장)"), "yes")
        for label in ("예, 권장안대로 진행 안 함", "네, 제안대로 진행 후 중단", "예, 확인 후 제안대로",
                      "네, 제안대로 진행한다면", "권장안대로", "예, 예, 권장안대로"):
            self.assertIsNone(frame_discussion.answer_word(label), label)
            self.assertEqual(Records(self, labels=(label, "보류")).facts()["result"], label)

    def test_r6_the_registered_question_and_not_the_proposal(self):
        # The review: `route_proposals.question` is "go"; the person picked "Use mode B"; the proposal said "mode: A".
        picked = Records(self, "user", qid="go", labels=("Use mode B", "Use mode C"), outcome="mode: A", proposals=True)
        found = picked.facts()
        self.assertEqual((found["result"], found["declined"]), ("Use mode B", False))
        self.assertEqual(found["next"]["route_id"], CODE)

    def test_r6_off_menu_words_and_a_correction(self):
        # 가: words outside the route question's options; 나: the understanding corrected, before any option's name.
        self.assertEqual(Records(self, "user", qid="go", labels=("진행", "멈춤"), outcome="mode: A", proposals=True,
                                 choice="none", note="mode: C로 간다. 그 이유.").facts()["result"], "mode: C로 간다.")
        self.assertEqual(Records(self, "user", choice="none", decision=False).facts()["result"], "", "no words: no line")
        for labels in (("진행", "멈춤"), ("사설 접속", "공개")):
            self.assertEqual(Records(self, "user", labels=labels, outcome="mode: A",
                                     correction="모드 B로 바꿔 주세요. 꼭.").facts()["result"], "모드 B로 바꿔 주세요.", labels)
        confirmed = Records(self, "user", labels=("사설 접속", "공개"), answer_extra={"correction": "덧붙임."})
        self.assertEqual(confirmed.facts()["result"], "사설 접속", "a correction with the understanding confirmed is not 나")

    def test_r6_r2_a_go_on_option_with_a_note_is_the_proposal(self):
        # The review's 🔴2: a note beside "진행" says why it was approved, not what was decided.
        for actor, label, note in (("user", "진행", "좋아, 그대로 해."), ("supervisor", "진행", "원문을 마지막 줄까지 읽었다."),
                                   ("supervisor", "진행 (권장)", "권장안은 감독이 채택."), ("user", "Yes", "go")):
            found = Records(self, actor, labels=(label, "보류"), note=note, outcome="mode: A로 간다. 그 까닭.").facts()
            self.assertEqual((found["result"], found["declined"]), ("mode: A로 간다.", False), (actor, label, note))
        # No proposal sentence: no line, never the note in its place.
        found = Records(self, "user", labels=("진행", "보류"), note="좋아, 그대로 해.", outcome="").facts()
        self.assertEqual(found["result"], "")
        box, = panel([frame_row(found, done=True)])["directions"]
        self.assertNotIn("result", [line["field"] for line in box["lines"]])

    def test_r6_r3_a_no_is_declined_never_the_proposal(self):
        # The review's 🔴3: "아니오" chosen, the proposal said the opposite.
        cases = {"without route_proposals": {}, "both options carry a route": {"proposals": True, "both": True},
                 "only the first carries one": {"proposals": True}}
        for name, extra in cases.items():
            for labels in (("예", "아니오"), ("진행", "아니요 (권장)"), ("Yes", "No")):
                records = Records(self, "user", labels=labels, choice=1, decision=False,
                                  outcome="휴대폰 접속까지 지금 만든다.", **extra)
                found = records.facts()
                self.assertEqual((found["result"], found["declined"]), ("", True), (name, labels))
                if extra.get("both"):
                    self.assertEqual(FI.route_choice(records.interview, records.answers)["state"], "selected")
                box, = panel([frame_row(found, done=True)])["directions"]
                self.assertEqual(box["lines"][0]["text"], "제안 거절", (name, labels))
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "en"}):
            box, = panel([frame_row({**DONE, "result": "", "declined": True, "next": {}}, done=True)])["directions"]
            self.assertEqual(box["lines"][0]["text"], "proposal declined")

    def test_r6_r1_a_chosen_name_is_never_said_declined(self):
        # The review's 🔴1: the recommended option, with no route of its own to start, read 「제안 거절 · 바로 구현」.
        for labels, recommended in ((("설계 문서 작성", "바로 구현"), 1), (("진행", "Fleet 개편에 합침"), 1),
                                    (("진행", "다른 방향으로"), 0), (("진행", "보류"), 0), (("진행", "중단"), 0)):
            records = Records(self, "user", labels=labels, recommended=recommended, proposals=True, choice=1, decision=False)
            self.assertEqual(FI.route_choice(records.interview, records.answers)["state"], "declined")
            found = records.facts()
            self.assertEqual((found["result"], found["declined"]), (labels[1], False), labels)
            box, = panel([frame_row(found, done=True)])["directions"]
            self.assertEqual(box["lines"][0]["text"], labels[1], labels)

    def test_r6_the_answer_words_one_table_in_the_catalog_languages(self):
        catalog = json.loads((ROOT / "tools/i18n/messages.json").read_text(encoding="utf-8"))["messages"]
        languages = {language for entry in catalog.values() if isinstance(entry, dict) for language in entry}
        self.assertEqual(set(frame_discussion.ANSWER_WORDS), languages)
        for label, word in (("진행", "yes"), ("진행 (권장)", "yes"), ("이대로 진행", "yes"), ("네, 진행", "yes"),
                            ("Proceed as proposed", "yes"), ("OK.", "yes"), ("아니오", "no"), ("No", "no"),
                            ("아니요 (권장)", "no"), ("보류", None), ("중단", None), ("승인", None), ("Go", None),
                            ("다른 방향으로", None), ("진행 안 함", None)):
            self.assertEqual(frame_discussion.answer_word(label), word, label)


class R9NoLedgerAndNoRecordYet(Case):
    """The second review's 🟡1 and 🟡2."""

    def test_r9_a_check_whose_ledger_is_not_read_is_neither_open_nor_done(self):
        for records in (Records(self, None, release=None),
                        Records(self, "user", release=None, write_answers=False, intent=False, decision=False),
                        Records(self, "user", release=None)):
            found = records.facts()
            self.assertIsNone(found)
            model = panel([frame_row(found), code_row()])
            self.assertEqual((model["directions"], model["directions_open"]), ([], 0), "and not counted in `⇄N`")
        # Ledger read, gate not raised yet: not open either.
        records = Records(self, None, release=None)
        records.ledger = WS.WorkflowLedger(FRAME, HASH, root=records.folder / "ledger")
        records.ledger.record_event(evidence={"note": "composed"})
        self.assertIsNone(records.facts())

    def test_r9_a_record_not_written_yet_is_not_looked_for_elsewhere(self):
        import artifact_producer
        records = Records(self, "user", decision=False, write_answers=False)
        (records.frame / "intent.md").unlink()
        looked = []
        with mock.patch.object(artifact_producer, "resolve_placed_output", side_effect=lambda path: looked.append(path) or path):
            begin_pass()
            found = records.facts()
            self.assertEqual((found["state"], found["next"]), ("done", {}))
            self.assertEqual(looked, [], "no search of the cycle records for a moved file")
            # Written since: the next pass finds it in its place.
            records.write("intent.md", (records.frame / "round-1/intent.md").read_text(encoding="utf-8"))
            records.decide()
            begin_pass()
            self.assertEqual(records.facts()["next"]["route_id"], CODE)
            self.assertEqual(looked, [])


def frame_row(facts, *, done=False, **extra):
    row = {"id": FRAME, "title": TITLE, "state": "done" if done else "blocked", "shape": "framed", "capability": "frame",
           "chain": [["frame", "done" if done else "active"]], "elapsed_min": 12, "stages": [],
           **({"direction": facts} if facts else {}), **extra}
    if done:
        row.setdefault("outcome", "success")
        row.setdefault("result_at", NOW - 60)
    return row


def code_row(rid=CODE):
    return {"id": rid, "title": "전달부 판 교체", "state": "working", "shape": "staged", "capability": "code",
            "intensity": "standard", "field": "code", "elapsed_min": 31, "stages": [],
            "chain": [["frame", "done"], ["code", "active"]]}


OPEN = {"state": "open", "questions": 2, "ask": QUESTION}
DONE = {"state": "done", "decided": 2, "on_behalf": False, "result": "사설 접속을 기본으로", "declined": False,
        "remaining": "휴대폰 접속은 나중에",
        "next": {"route_id": CODE, "capability": "autopilot-code", "shape": "staged", "intensity": "standard", "field": "code"}}
BEHALF = {**DONE, "on_behalf": True}


def panel(rows, *, label="route 2", display=None, harness="claude", now=NOW):
    return session_panel.presentation({"harness": harness, "route_label": label},
                                      {"route_panels": {harness + "\0s": rows}}, harness, "s", 40, display=display, now=now)


class TheBoxAndTheResultRule(Case):
    def test_2_open_needs_its_route_row(self):
        model = panel([frame_row(OPEN), code_row()])
        box, = model["directions"]
        self.assertEqual((box["id"], box["done"], box["mark"], box["title"], box["meta"]["text"], box["ask"]["text"]),
                         (FRAME, False, "⇄", TITLE, "frame · 물을 것 2", QUESTION))
        self.assertEqual([route["id"] for route in model["routes"]], [FRAME, CODE])
        self.assertEqual(panel([frame_row(None)])["directions"], [])
        self.assertEqual(panel([frame_row(OPEN, state="dead")])["directions"], [], "a stopped route keeps its own line")
        self.assertEqual(panel([frame_row(OPEN, direction_only=True)])["directions"], [])

    def test_2_ended_stays_as_a_route_result_does(self):
        # 12-18: the ended box follows the results' rule -- one hour from when the check ended.
        for closed_at, shown in ((NOW - 60, True), (NOW - 3599, True), (NOW - 3601, False)):
            for extra in ({}, {"direction_only": True}):
                model = panel([frame_row(DONE, done=True, result_at=closed_at, **extra)])
                self.assertEqual(bool(model["directions"]), shown, (closed_at, extra))
        # The person's next input no longer ends it (12-18: input never clears a result).
        after = {"human": {"at": NOW - 30}}
        for extra in ({}, {"direction_only": True}):
            self.assertTrue(panel([frame_row(DONE, done=True, **extra)], display=after)["directions"])
        # A record added for its box alone is never a route row.
        model = panel([code_row(), frame_row(DONE, done=True, direction_only=True)], label="route 1")
        self.assertEqual([route["id"] for route in model["routes"]], [CODE])
        self.assertEqual(model["route_total"], 1)
        # Released and not closed yet (the first work is being started): the box already says what was decided.
        self.assertTrue(panel([frame_row(DONE)])["directions"])

    def test_2_the_words(self):
        box, = panel([frame_row(BEHALF, done=True)])["directions"]
        self.assertEqual(box["note"], "끝")
        self.assertEqual([(line["field"], line["label"], line["text"]) for line in box["lines"]],
                         [("result", "결론:", "사설 접속을 기본으로"), ("decided", "정한 것 2", "대신 정함"),
                          ("remaining", "남은 쟁점:", "휴대폰 접속은 나중에"), ("next", "이어진 작업:", "code(team·standard)")])
        self.assertEqual(box["lines"][-1]["route"], CODE)
        box, = panel([frame_row(DONE, done=True)])["directions"]
        self.assertEqual(box["lines"][1]["text"], "")
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "en"}):
            box, = panel([frame_row(BEHALF, done=True)])["directions"]
            self.assertEqual([line["label"] for line in box["lines"]],
                             ["conclusion:", "decided 2", "still open:", "next work:"])

    def test_r8_the_tab_count_is_every_open_check(self):
        rows = [frame_row(OPEN, id="rt-frame000000000%d" % i, title="방향 %d" % i) for i in range(4)]
        model = panel(rows, label="route 4")
        self.assertEqual((len(model["directions"]), model["directions_open"]), (3, 4))
        model = panel([frame_row(OPEN), frame_row(DONE, done=True, id="rt-frame0000000009")])
        self.assertEqual(model["directions_open"], 1, "an ended check waits for no one")


class AttachedByFleet(Case):
    def session(self, *nodes):
        return mock.Mock(route_chain={"nodes": list(nodes)})

    def node(self, rid, *, at=NOW - 60, state="done", capability="route-frame"):
        return {"route_id": rid, "route_file": "/fixture/%s.json" % rid, "state": state, "capability": capability,
                "result": {"at": at, "result": "success", "name": TITLE, "route_id": rid}}

    def attach(self, records, session, facts=DONE, known=()):
        with mock.patch("fleet.route.load", lambda path, _hash, rid: {"route_id": rid, "capability": "route-frame"}), \
                mock.patch.object(frame_discussion, "facts", side_effect=facts if callable(facts) else lambda *a: facts) as read:
            live._attach_directions(records, session, lambda: {}, NOW, set(known))
        return read

    def test_2_a_framed_record_and_a_lately_closed_check(self):
        records = [{"id": FRAME, "shape": "framed"}, {"id": CODE, "shape": "staged"}]
        read = self.attach(records, self.session(self.node(FRAME)), OPEN)
        self.assertEqual(records[0]["direction"], OPEN)
        self.assertNotIn("direction", records[1])
        self.assertEqual(read.call_count, 1, "only framed routes are read")
        records = [{"id": CODE, "shape": "staged"}]
        self.attach(records, self.session(self.node(FRAME), self.node(CODE, capability="autopilot-code", state="open")))
        self.assertEqual([(r["id"], r.get("direction_only", False)) for r in records], [(CODE, False), (FRAME, True)])
        self.assertEqual((records[1]["title"], records[1]["state"], records[1]["result_at"]), (TITLE, "done", NOW - 60))
        for node in (self.node(FRAME, at=NOW - 3700), self.node(FRAME, state="open"), self.node(FRAME, capability="autopilot-code")):
            records = [{"id": CODE, "shape": "staged"}]
            read = self.attach(records, self.session(node))
            self.assertEqual(len(records), 1, node)
            self.assertEqual(read.call_count, 0, "an old or open check is not read for a box")
        records = []
        self.attach(records, self.session(self.node(FRAME)), None)
        self.assertEqual(records, [])

    def test_r8_the_newest_closed_check_unread_gives_way_to_the_next(self):
        older = "rt-frame0000000002"
        records = []
        self.attach(records, self.session(self.node(older, at=NOW - 120), self.node(FRAME, at=NOW - 30)),
                    lambda document, jobs: None if document["route_id"] == FRAME else DONE)
        self.assertEqual([(r["id"], r["direction_only"]) for r in records], [(older, True)])
        records = []
        self.attach(records, self.session(self.node(older, at=NOW - 120), self.node(FRAME, at=NOW - 30)))
        self.assertEqual([r["id"] for r in records], [FRAME], "the newest one that reads, and only one")

    def test_r7_the_next_work_is_marked_where_fleet_knows_it_for_this_session(self):
        records = [{"id": FRAME, "shape": "framed"}]
        self.attach(records, self.session(self.node(FRAME, state="open")), DONE, known={CODE})
        self.assertIs(records[0]["direction"]["next"]["open"], True)
        records = [{"id": FRAME, "shape": "framed"}]
        self.attach(records, self.session(self.node(FRAME, state="open")), DONE, known=())
        self.assertIs(records[0]["direction"]["next"]["open"], False)
        self.assertNotIn("open", DONE["next"], "the facts read are not changed in place")


class ThroughFleet(Case):
    def snapshot(self, *sessions):
        from fleet.collectors import dispatch  # noqa: F401  (the collectors register their readers)
        from fleet.model import DispatchJob, Session, WorkProjection
        made, jobs = [], []
        for number, (sid, rid) in enumerate(sessions):
            made.append(Session(harness="claude", pid=os.getpid() + number, session_id=sid, session_tag="s%d" % number,
                                cwd="/fixture", liveness="idle"))
            record = {"route_id": rid, "capability": "route-frame", "selection": {"shape": "framed"},
                      "owner_attempt_id": "att-%d" % number}
            work = WorkProjection(source="route-exact", route_id=rid, _route_view={"record": record, "view": {
                "nodes": [{"id": "frame", "state": "done"}, {"id": "frame-review", "state": "todo"}], "liveness": "working"}})
            jobs.append(DispatchJob(key="owner%d" % number, slug="frame", harness="claude", depth=1, route_id=rid,
                                    attempt_id="att-%d" % number, parent_sid=sid, liveness="idle", work_projection=work))
        return {"sessions": made, "jobs": jobs, "resources": []}

    def test_2_a_framed_route_row_carries_its_check_to_the_panel(self):
        with mock.patch.object(frame_discussion, "facts", return_value=OPEN) as read:
            _, panels = live.session_route_status(self.snapshot(("sid-1", FRAME)), include_details=True)
        row, = panels["claude\0sid-1"]
        self.assertEqual((row["shape"], row["direction"]), ("framed", OPEN))
        self.assertEqual(read.call_args[0][0]["route_id"], FRAME)
        self.assertEqual([getattr(job, "route_id") for job in read.call_args[0][1]], [FRAME], "the route's own rows")

    def test_r8_the_routes_are_worked_out_once_a_pass(self):
        snapshot = self.snapshot(("sid-1", FRAME), ("sid-2", "rt-frame0000000002"))
        calls = []
        real = live._collect_routes
        with mock.patch.object(frame_discussion, "facts", return_value=OPEN), \
                mock.patch.object(live, "_collect_routes", side_effect=lambda snap: calls.append(1) or real(snap)):
            _, panels = live.session_route_status(snapshot, include_details=True)
        self.assertEqual(len([key for key, rows in panels.items() if rows and rows[0].get("direction")]), 2)
        self.assertEqual(len(calls), 2, "once for the route rows and once for every session's checks")

    def test_1_the_cycle_is_found_with_the_sealed_route_keys_only(self):
        import artifact_producer
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        cycle = {"campaign_id": "c", "cycle_id": "y"}
        record = {"route_id": FRAME, "artifact_root": temp.name, "_fleet_schema_status": "current"}
        with mock.patch.object(artifact_producer, "route_cycle_for", return_value=cycle) as find, \
                mock.patch.object(artifact_producer, "cycle_dir", return_value=Path(temp.name)):
            (Path(temp.name) / "artifacts").mkdir()
            for _ in range(3):
                self.assertEqual(frame_discussion._cycle_output(record)[1], Path(temp.name) / "artifacts")
        self.assertEqual(find.call_count, 1, "a folder found is kept while it stands")
        self.assertNotIn("_fleet_schema_status", find.call_args[0][1])


class R8ManyRoutes(Case):
    """The review: past 64 framed routes every pass looked every cycle up again and read every record again."""

    def routes(self, count):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        made = []
        for number in range(count):
            rid = "rt-many%011d" % number
            output = root / "cycles" / rid / "artifacts"
            frame = output / "shards/frame/round-1"
            frame.mkdir(parents=True)
            (frame / "interview.json").write_text(json.dumps(interview(1, route=rid)), encoding="utf-8")
            answers = {"actor_kind": "user", "understanding_confirmed": True, "answers": {"route-choice": {"choice": 0}}}
            (frame / "answers.json").write_text(json.dumps(answers), encoding="utf-8")
            (frame.parent / "intent.md").write_text(FI.render_intent(interview(1, route=rid), answers, now="2026-12-16"),
                                                    encoding="utf-8")
            ledger = WS.WorkflowLedger(rid, HASH, root=root / "ledger")
            ledger.set_workflow_state("BLOCKED_HUMAN_GATE", evidence={"gate": "frame-review", "artifact": str(frame / "interview.json")})
            ledger.set_workflow_state("RUNNING", evidence={"released_gate": "frame-review", "decision": "proceed", "actor_kind": "user"})
            made.append(({"route_id": rid, "route_hash": HASH, "artifact_root": str(root)}, output))
        return root, made

    def passes(self, count, rounds=3):
        import artifact_producer
        root, made = self.routes(count)
        outputs = {record["route_id"]: output for record, output in made}
        import io
        looked, opened = [], []
        real_os_open, real_io_open = os.open, io.open

        def find(_root, route):
            looked.append(route["route_id"])
            return {"campaign_id": "c", "cycle_id": route["route_id"]}

        def counted(real):
            def opening(path, *args, **kwargs):
                if str(path).startswith(str(root)):
                    opened.append(path)
                return real(path, *args, **kwargs)
            return opening
        per_pass = []
        with mock.patch.object(artifact_producer, "route_cycle_for", side_effect=find), \
                mock.patch.object(artifact_producer, "cycle_dir", side_effect=lambda r, c, cid, rec: outputs[cid].parent), \
                mock.patch.object(frame_discussion, "_journal_paths",
                                  lambda record, jobs: [root / "ledger" / record["route_id"] / "journal.jsonl"], create=True), \
                mock.patch.object(os, "open", side_effect=counted(real_os_open)), \
                mock.patch.object(io, "open", side_effect=counted(real_io_open)):
            for _ in range(rounds):
                begin_pass()
                del looked[:], opened[:]
                found = [frame_discussion.facts(record) for record, _output in made]
                self.assertTrue(all(f and f["state"] == "done" for f in found), found[:2])
                per_pass.append((len(looked), len(opened)))
        return per_pass

    def test_r8_63_64_and_65_routes_are_read_once(self):
        for count in (63, 64, 65):
            per_pass = self.passes(count)
            clear_caches()
            self.assertEqual(per_pass[0][0], count, count)
            self.assertGreaterEqual(per_pass[0][1], count * 2, count)
            self.assertEqual(per_pass[1:], [(0, 0), (0, 0)], (count, per_pass))

    def test_r8_a_changed_record_is_read_again_and_a_cycle_found_later(self):
        records = Records(self, "user", decision=False)
        cycle, ledger = records.patches()
        with cycle, ledger:
            begin_pass()
            self.assertEqual(frame_discussion.facts(records.record())["result"], "사설 접속을 기본으로")
            # A new round replaces the old one: its folder changed, so it is read.
            records.write("round-2/interview.json", interview(1, number=2, labels=("공개 주소", "사설")))
            records.raise_gate(records.frame / "round-2")
            begin_pass()
            self.assertEqual(frame_discussion.facts(records.record())["state"], "open")
        # Missing, then made: the cycle is looked for again once the producer's cycle records changed, not before.
        import artifact_producer
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        cycles = artifact_producer.producer_dir(root) / "cycles"
        cycles.mkdir(parents=True)
        record = {"route_id": FRAME, "route_hash": HASH, "artifact_root": str(root)}
        found = []
        with mock.patch.object(artifact_producer, "route_cycle_for", side_effect=lambda r, route: found and found[0]) as find, \
                mock.patch.object(artifact_producer, "cycle_dir", side_effect=lambda r, c, cid, rec: root / cid):
            self.assertEqual(frame_discussion._cycle_output(record)[1], None)
            self.assertEqual(frame_discussion._cycle_output(record)[1], None)
            self.assertEqual(find.call_count, 1)
            (root / "y/artifacts").mkdir(parents=True)
            found.append({"campaign_id": "c", "cycle_id": "y"})
            time.sleep(0.02)  # past the clock tick of the last change: within it the folder keeps its times
            (cycles / "y.json").write_text("{}")
            self.assertEqual(frame_discussion._cycle_output(record)[1], root / "y/artifacts")
            # Moved from its old place: looked for again.
            (root / "y/artifacts").rename(root / "y/moved")
            found[0] = {"campaign_id": "c", "cycle_id": "z"}
            (root / "z/artifacts").mkdir(parents=True)
            self.assertEqual(frame_discussion._cycle_output(record)[1], root / "z/artifacts")
            self.assertEqual(find.call_count, 3)

    def test_r8_what_a_pass_no_longer_uses_is_let_go(self):
        records = Records(self, "user")
        records.facts()
        self.assertTrue(frame_discussion._FILES)
        begin_pass()
        begin_pass()
        self.assertFalse(frame_discussion._FILES)


STYLES = {"dim": {"dim": True}, "plain": {}, "loc_repo": {"foreground": 253}, "lvl_g": {"foreground": 150}, "lvl_y": {"foreground": 186},
          "g_blocked": {"foreground": 217}, "g_idle": {"foreground": 250}, "zone_request": {"foreground": 43},
          "zoned_request": {"foreground": 43, "dim": True}}


def model_for(rows, **extra):
    model = panel(rows, label="route %d" % sum(1 for r in rows if r.get("state") != "done" and not r.get("direction_only")))
    for row in model["routes"]:
        row["paint"] = {"glyph": {"text": row.get("glyph", "·")}}
    model.update(styles=STYLES, colors=256, tag="[74]", repo_side=[{"text": "hearting"}], selected=[{"text": "Opus high"}],
                 session_title="Panel", now="Comparing", **extra)
    return model


SCRIPT = r"""
const pv=require(process.argv.at(-1));
const cases=JSON.parse(require('fs').readFileSync(0,'utf8'));
process.stdout.write(JSON.stringify(cases.map(c=>{
  if(c.popup){const b=pv.routesBody({model:c.model,columns:c.width??60});return b?{routes:b.routes,rows:b.rows.map(r=>r.map(p=>p.text).join(''))}:null;}
  const brief=c.summary?()=>c.summary:undefined;
  const v=pv.render({width:c.width??40,height:c.height??40,side:c.side??true,fill:true,harness:c.harness??'claude',model:c.model,state:'idle',frame:1,
    brief,background:'dark',configuration:{theme:'terminal',rule_motion:'off'},folded:false,tab:c.tab??'work'});
  return {rows:v.rows.map(r=>r.map(p=>p.text).join('')),
    actions:(v.hits||[]).map(h=>[h.row,h.action])};
})));
"""


def render(*cases):
    done = subprocess.run(["node", "-e", SCRIPT, str(RENDERER)], input=json.dumps(list(cases), ensure_ascii=False),
                          capture_output=True, text=True, timeout=300)
    if done.returncode:
        raise AssertionError(done.stderr)
    return json.loads(done.stdout)


def summary(route=FRAME, answerable=True, line=QUESTION):
    return {"count": 1, "label": "QUESTIONS", "answerable": answerable,
            "waits": [{"word": "답 대기", "line": [{"text": line}], "answerable": answerable, "open": "q1", "route": route}]}


def inside(row):
    return row.strip("│ ").strip("│ ").rstrip()


def box_rows(rows, head):
    start = next(i for i, row in enumerate(rows) if "╭" in row and head in row)
    end = next(i for i in range(start, len(rows)) if "╰" in rows[i])
    return rows[start:end + 1]


def every_box(rows, head):
    """The rows of every box whose top line names ``head``."""
    out, inside_box = [], False
    for row in rows:
        if "╭" in row:
            inside_box = head in row
        if inside_box:
            out.append(row)
        if "╰" in row:
            inside_box = False
    return out


def action_at(view, text):
    at = next(i for i, row in enumerate(view["rows"]) if text in row)
    return sorted({action for row, action in view["actions"] if row == at and not action.startswith("tab:")})


class OpenBox(Case):
    def test_3_the_open_box(self):
        model = model_for([frame_row(OPEN), code_row()], wait="◑답 대기 1")
        asking, quiet, elsewhere = render({"model": model, "summary": summary()}, {"model": model},
                                          {"model": model, "summary": summary(route="rt-other000000000001")})
        rows = box_rows(asking["rows"], "DISCUSSION")
        self.assertIn("1 DISCUSSION", rows[0])
        self.assertIn("답 필요", rows[0])
        self.assertEqual(inside(rows[1]), "⇄ " + TITLE)
        self.assertRegex(inside(rows[2]), r"^frame · 물을 것 2 +12m$")
        self.assertTrue(inside(rows[3]).startswith("◑ 답 필요: 어느 방식을"), rows[3])
        self.assertEqual(len(rows), 5)
        self.assertEqual(action_at(asking, "◑ 답 필요"), ["question:q1"])
        self.assertEqual(action_at(asking, "물을 것"), ["question:q1"])
        for view in (quiet, elsewhere):
            rows = box_rows(view["rows"], "DISCUSSION")
            self.assertNotIn("답 필요", "\n".join(rows))
            self.assertEqual(len(rows), 4, rows)
            self.assertEqual(action_at(view, "물을 것"), ["popup:ROUTE:" + FRAME])
        # The question row above stays: the answer is given there, in one place.
        self.assertTrue(any("답 대기" in row for row in box_rows(asking["rows"], "QUESTIONS")))

    def test_r8_the_need_line_is_the_question_its_wait_row_shows(self):
        model = model_for([frame_row(OPEN), code_row()], wait="◑답 대기 1")
        view, = render({"model": model, "summary": summary(line="이해한 것이 맞나요?"), "width": 48})
        rows = box_rows(view["rows"], "DISCUSSION")
        self.assertEqual(inside(rows[3]), "◑ 답 필요: 이해한 것이 맞나요?")
        self.assertTrue(any("이해한 것이 맞나요?" in row for row in box_rows(view["rows"], "QUESTIONS")))

    def test_3_no_second_line_in_dispatch_and_the_counts_follow(self):
        model = model_for([frame_row(OPEN), code_row()])
        view, plain = render({"model": model}, {"model": {**model, "directions": [], "directions_open": 0}})
        whole = "\n".join(view["rows"])
        self.assertNotIn("→ ??", whole)
        self.assertEqual(whole.count(TITLE), 1, whole)
        self.assertIn("1 DISPATCH", "\n".join(box_rows(view["rows"], "DISPATCH")))
        self.assertIn("작업 2 ⇄1 │ 소통 │ 기록", whole)
        # Without facts the old line stands as before.
        old = "\n".join(plain["rows"])
        self.assertIn("frame → ??", old)
        self.assertIn("2 DISPATCH", old)
        self.assertNotIn("DISCUSSION", old)
        self.assertNotIn("⇄", old)
        # The check alone: no empty DISPATCH box and no "checking" row beside it.
        alone, = render({"model": model_for([frame_row(OPEN)])})
        self.assertNotIn("DISPATCH", "\n".join(alone["rows"]))
        self.assertNotIn("확인 중", "\n".join(alone["rows"]))
        self.assertNotIn("Checking", "\n".join(alone["rows"]))

    def test_3_the_bottom_layout_keeps_the_route_line(self):
        view, = render({"model": model_for([frame_row(OPEN), code_row()]), "side": False, "height": 16})
        whole = "\n".join(view["rows"])
        self.assertNotIn("DISCUSSION", whole)
        self.assertIn(TITLE[:8], whole, "the route row stands as it did")
        self.assertIn("route 2", whole)


class R1OnlyADrawnBoxLeavesDispatch(Case):
    def test_r1_a_box_the_rows_cannot_hold_leaves_the_route_line(self):
        # The review: a side panel 40×13, one open framed route and its question answered here.
        model = model_for([frame_row(OPEN)], wait="◑답 대기 1")
        low, = render({"model": model, "summary": summary(), "height": 13})
        whole = "\n".join(low["rows"])
        self.assertNotIn("DISCUSSION", whole)
        self.assertIn("1 DISPATCH", whole, whole)
        self.assertIn(TITLE[:6], whole, whole)
        self.assertIn("popup:ROUTE:" + FRAME, {action for _row, action in low["actions"]})
        self.assertIn("작업 1 ⇄1", whole, "the open check is still counted")
        # The same as the panel without the box at that height.
        plain, = render({"model": {**model, "directions": [], "directions_open": 1}, "summary": summary(), "height": 13})
        self.assertEqual(low["rows"], plain["rows"])

    def test_r1_three_checks_short_of_rows_every_title_stands_once(self):
        titles = ["방향 하나", "방향 둘", "방향 셋"]
        rows = [frame_row(OPEN, id="rt-frame000000000%d" % i, title=title) for i, title in enumerate(titles)]
        model = model_for(rows)
        for height in (14, 16, 18, 20, 24, 40):
            view, = render({"model": model, "height": height})
            whole = "\n".join(view["rows"])
            boxed, lined = ("\n".join(every_box(view["rows"], head)) for head in ("DISCUSSION", "DISPATCH"))
            for title in titles:
                self.assertEqual(whole.count(title), 1, (height, title, whole))
                self.assertEqual((title in boxed) + (title in lined), 1, (height, title, whole))

    def test_r1_the_route_popup_shows_every_route(self):
        model = model_for([frame_row(OPEN), code_row()])
        popup, = render({"model": model, "popup": True})
        self.assertIsNotNone(popup)
        self.assertEqual(popup["routes"], [FRAME, CODE])
        alone, = render({"model": model_for([frame_row(OPEN)]), "popup": True})
        self.assertEqual(alone["routes"], [FRAME])


class EndedBox(Case):
    def test_4_the_ended_box(self):
        model = model_for([code_row(), frame_row(DONE, done=True)])
        behalf = model_for([code_row(), frame_row(BEHALF, done=True)])
        view, other = render({"model": model, "width": 48}, {"model": behalf, "width": 48})
        rows = box_rows(view["rows"], "DISCUSSION")
        self.assertIn("끝", rows[0])
        self.assertEqual([inside(row) for row in rows[1:-1]],
                         ["✓ " + TITLE, "결론: 사설 접속을 기본으로", "정한 것 2", "남은 쟁점: 휴대폰 접속은 나중에",
                          "이어진 작업: code(team·standard)"])
        self.assertIn("정한 것 2 · 대신 정함", "\n".join(box_rows(other["rows"], "DISCUSSION")))
        self.assertEqual(action_at(view, "이어진 작업:"), ["popup:ROUTE:" + CODE])
        self.assertEqual(action_at(view, "결론:"), ["popup:ROUTE:" + CODE])
        # An ended check waits for no one: no `⇄N`, and no `frame → ??` line.
        self.assertNotIn("⇄1", "\n".join(view["rows"]))
        self.assertNotIn("→ ??", "\n".join(view["rows"]))

    def test_r7_the_next_work_opens_that_work_or_has_no_arrow(self):
        gone = "rt-gone000000000001"
        fleet_only = model_for([frame_row({**DONE, "next": {**DONE["next"], "route_id": gone, "open": True}}, done=True)])
        neither = model_for([frame_row({**DONE, "next": {**DONE["next"], "route_id": gone}}, done=True)])
        neither_left = model_for([frame_row({**DONE, "next": {**DONE["next"], "route_id": gone}}, done=True, direction_only=True)])
        shown, hidden, left = render({"model": fleet_only, "width": 48}, {"model": neither, "width": 48},
                                     {"model": neither_left, "width": 48})
        self.assertIn("이어진 작업: code(team·standard)", "\n".join(shown["rows"]))
        self.assertEqual(action_at(shown, "이어진 작업:"), ["popup:ROUTE:" + gone])
        for view, own in ((hidden, "popup:ROUTE:" + FRAME), (left, "popup:ROUTE")):
            rows = [inside(row) for row in box_rows(view["rows"], "DISCUSSION")]
            self.assertIn("이어진 작업: code(team·standard)", rows)
            self.assertEqual(action_at(view, "이어진 작업:"), [own], "never another work than the line names")
            self.assertNotIn("popup:ROUTE:" + gone, {action for _row, action in view["actions"]})


class ThreeHarnesses(Case):
    def test_6_the_same_in_every_window(self):
        views = []
        for harness in ("claude", "codex", "opencode"):
            model = panel([frame_row(OPEN), code_row()], harness=harness)
            for row in model["routes"]:
                row["paint"] = {}
            model.update(styles=STYLES, colors=256, tag="[74]", repo_side=[{"text": "hearting"}], selected=[{"text": "Opus"}])
            views.append({"model": model, "harness": harness, "summary": summary()})
        shown = [box_rows(view["rows"], "DISCUSSION") for view in render(*views)]
        self.assertEqual(shown[0], shown[1])
        self.assertEqual(shown[0], shown[2])


class Narrow(Case):
    def test_7_short_of_cells(self):
        model = model_for([code_row(), frame_row(BEHALF, done=True)])
        opened = model_for([frame_row(OPEN), code_row()])
        for width in (40, 32, 26, 20, 14, 12):
            view, asking = render({"model": model, "width": width}, {"model": opened, "width": width, "summary": summary()})
            for row in view["rows"] + asking["rows"]:
                self.assertLessEqual(sum(2 if ord(c) > 0x2E7F else 1 for c in row), width, (width, row))
        view, = render({"model": model, "width": 32})
        rows = [inside(row) for row in box_rows(view["rows"], "DISCUSSION")]
        self.assertIn("이어진 작업: code", rows, "the next work drops its bracket before it is cut")
        self.assertIn("정한 것 2 · 대신 정함", rows)

    def test_7_short_of_rows_the_open_points_go_first(self):
        model = model_for([frame_row(BEHALF, done=True)])
        heights = list(range(30, 7, -1))
        views = render(*({"model": model, "height": height} for height in heights))
        seen = []
        for view in views:
            whole = "\n".join(view["rows"])
            seen.append(tuple(word for word in ("남은 쟁점", "이어진 작업", "정한 것", "결론:") if word in whole))
        order = [s for i, s in enumerate(seen) if not i or s != seen[i - 1]]
        self.assertEqual(order[0], ("남은 쟁점", "이어진 작업", "정한 것", "결론:"))
        for earlier, later in zip(order, order[1:]):
            self.assertLess(set(later), set(earlier), order)
        self.assertIn(("이어진 작업", "정한 것", "결론:"), order)
        self.assertIn(("정한 것", "결론:"), order)

    def test_r8_short_of_cells_the_new_count_goes_first(self):
        # The review: English, 32 cells, an open check, an open discussion between sessions and a request to answer.
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "en"}):
            model = model_for([frame_row(OPEN), code_row()])
        talk = {"id": "rq-1", "kind": "discussion", "done": False, "title": "t", "mark": "⇄", "note": "", "lines": []}
        owed = {"id": "rq-2", "side": "in", "state": "open", "title": "q"}
        model.update(labels={"tab_work": "Work", "tab_requests": "Talk", "tab_records": "Records"},
                     discussions=[talk], requests=[owed])
        for width in (32, 36, 40, 60):
            view, plain = render({"model": model, "width": width},
                                 {"model": {**model, "directions": [], "directions_open": 0}, "width": width})
            tab = next(row for row in view["rows"] if "│ Talk" in row)
            before = next(row for row in plain["rows"] if "│ Talk" in row)
            talk = lambda row: row[row.index("Talk"):row.index("Records")]  # noqa: E731
            self.assertEqual(talk(tab), talk(before), (width, tab, before))
            self.assertIn("Talk 1 ⇄1", tab, (width, tab))


class BlockSummary(Case):
    def test_3_a_wait_says_which_route_it_is(self):
        code = r"""
const create=require(process.argv[1]);
const b=create({changed(){},answer:async()=>({state:'submitted'}),action(){}});
b.update([{id:'a',revision:'r',answerable:true,route_id:'rt-x',questions:[{id:'q',question:'Q?',choices:['A','B']}]}],'',{styles:{dim:{}}});
process.stdout.write(JSON.stringify(b.summary().waits.map(w=>[w.route,w.answerable,typeof w.open])));
"""
        done = subprocess.run(["node", "-e", code, str(BLOCK_INPUT)], capture_output=True, text=True, timeout=60)
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertEqual(json.loads(done.stdout), [["rt-x", True, "string"]])


if __name__ == "__main__":
    unittest.main()
