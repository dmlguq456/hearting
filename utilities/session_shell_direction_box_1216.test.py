"""12-16: a framed route's direction check (frame-review) as a DISCUSSION box at the top of the work tab (the person:
"사용자와 직접 토론하는 라우팅도 있잖아? 그건 작업에 떠야할거고", "토론은 그냥 프롬프트 창에서 해도 상관없지?").

1. the facts come from the records the check already writes; a missing or broken record gives none;
2. the box stands while the check is open and, once it ended, as long as a route result does; a session's closed check whose
   route row has left is still drawn and never counted as a route;
3. open: title, `frame · 물을 것 N`, `◑ 답 필요: …` only while a question of this route is answered here; a press opens it;
4. ended: conclusion, `정한 것 N` (`· 대신 정함` when the supervisor answered), what stays open, the next work (a press opens it);
5. the DISPATCH `frame → ??` line does not stand beside its box; without facts the old line stands;
6. the same in the three harnesses' windows; 7. short of cells and short of rows.
"""
import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [
        sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"),
        "--direct-run", sys.executable, *sys.orig_argv[1:],
    ])

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "utilities")]
RENDERER = ROOT / "utilities/session-shell/panel-view.cjs"
BLOCK_INPUT = ROOT / "utilities/session-shell/block-input.cjs"

from fleet import frame_discussion, session_panel  # noqa: E402
from fleet.explorer import live  # noqa: E402

NOW = 1_800_000_000.0
FRAME, CODE = "rt-frame0000000001", "rt-code00000000001"
TITLE = "케언 접속 방식 정하기"
QUESTION = "어느 방식을 기본으로 할까요?"


def option(label):
    return {"label": label, "means": label + "로 간다"}


def interview(questions=2, *, labels=("사설 접속을 기본으로", "공개 주소"), open_="휴대폰 접속은 나중에", route=FRAME):
    asked = [{"id": "route-choice", "topic": "접속 방식", "question": QUESTION, "kind": "choice",
              "options": [option(label) for label in labels], "recommended": 0},
             {"id": "phone", "topic": "휴대폰", "question": "휴대폰도?", "kind": "yes-no",
              "options": [option("나중에"), option("지금")], "recommended": 0}]
    return {"schema": "frame_interview_v1", "route_id": route, "understanding": "접속 방식을 정한다. 그 뒤.",
            "brief": {"open": open_}, "questions": asked[:questions]}


class Records:
    """The frame records of one check in a temporary cycle."""

    def __init__(self, case, actor="user", *, questions=2, intent=True, choice=0, outcome="사설 접속을 기본으로 둔다. 그 밖은 뒤에.",
                 remaining="휴대폰 접속은 나중에", decision=True, **kwargs):
        temp = tempfile.TemporaryDirectory()
        case.addCleanup(temp.cleanup)
        self.folder = Path(temp.name).resolve()
        self.frame = self.folder / "shards/frame"
        (self.frame / "round-1").mkdir(parents=True)
        self.write("round-1/interview.json", interview(questions, **kwargs))
        if actor is not None:
            answers = {"route-choice": {"choice": choice}, "phone": {"choice": 0}}
            self.write("round-1/answers.json", {"actor_kind": actor, "answers": dict(list(answers.items())[:questions])})
            if intent:
                status = "agreed" if actor == "user" else "agreed-on-behalf"
                (self.frame / "intent.md").write_text(
                    "---\nstatus: %s\nactor_kind: %s\n---\n\n# Intent\n\n## Proposed Outcome\n\n%s\n\n## Open Questions\n\n%s\n"
                    % (status, actor, outcome, remaining), encoding="utf-8")
                if decision:
                    self.write("route-decision.json", {
                        "decision": {"first_leg_compose": {"capability": "autopilot-code", "shape": "staged", "intensity": "standard"}},
                        "first_leg": {"route": {"route_id": CODE}}})

    def write(self, name, value):
        path = self.frame / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(value if isinstance(value, str) else json.dumps(value, ensure_ascii=False), encoding="utf-8")

    def facts(self):
        with mock.patch.object(frame_discussion, "_cycle_output", lambda record: (self.folder, self.folder)):
            return frame_discussion.facts({"route_id": FRAME, "artifact_root": str(self.folder)})


class Case(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "ko"})
        patcher.start()
        self.addCleanup(patcher.stop)


class FromTheRecords(Case):
    def test_1_open_and_answered_checks(self):
        self.assertEqual(Records(self, None).facts(), {"state": "open", "questions": 2, "ask": QUESTION})
        self.assertEqual(Records(self, None, questions=0).facts(), {"state": "open", "questions": 0, "ask": "접속 방식을 정한다."})
        done = Records(self, "user").facts()
        self.assertEqual((done["state"], done["decided"], done["on_behalf"], done["result"], done["remaining"]),
                         ("done", 2, False, "사설 접속을 기본으로", "휴대폰 접속은 나중에"))
        self.assertEqual(done["next"], {"route_id": CODE, "capability": "autopilot-code", "shape": "staged",
                                        "intensity": "standard", "field": ""})
        behalf = Records(self, "supervisor").facts()
        self.assertTrue(behalf["on_behalf"])
        self.assertEqual(Records(self, "user", decision=False).facts()["next"], {})
        self.assertEqual(Records(self, "user", remaining="None recorded.", open_="").facts()["remaining"], "")

    def test_1_the_conclusion_is_the_chosen_option_unless_it_only_says_go_on(self):
        self.assertEqual(Records(self, "user", choice=1).facts()["result"], "공개 주소")
        self.assertEqual(Records(self, "user", labels=("사설 접속 (권장)", "공개")).facts()["result"], "사설 접속")
        for label in ("진행", "이대로 진행", "진행 (권장)", "기존 지시대로 진행", "예"):
            self.assertEqual(Records(self, "user", labels=(label, "멈춤"), outcome="**A를 택한다.** 그 까닭.").facts()["result"],
                             "A를 택한다.", label)
        # No route question, or an off-menu answer: the agreed outcome speaks.
        self.assertEqual(Records(self, "user", choice="none").facts()["result"], "사설 접속을 기본으로 둔다.")

    def test_1_a_missing_or_broken_record_gives_no_facts(self):
        self.assertIsNone(Records(self, "user", intent=False).facts())     # asked for a revision or a stop
        broken = Records(self, None)
        broken.write("round-1/interview.json", "{not json")
        self.assertIsNone(broken.facts())
        broken = Records(self, "user")
        broken.write("round-1/answers.json", "[1, 2")
        self.assertIsNone(broken.facts())
        other = Records(self, None, route="rt-other000000000001")
        self.assertIsNone(other.facts())
        empty = Records(self, None)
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
        records = Records(self, "user", intent=False)
        records.write("round-2/interview.json", interview(1))
        self.assertEqual(records.facts()["state"], "open")
        self.assertEqual(records.facts()["questions"], 1)


def frame_row(facts, *, done=False, **extra):
    row = {"id": FRAME, "title": TITLE, "state": "done" if done else "blocked", "shape": "framed", "capability": "frame",
           "chain": [["frame", "done" if done else "active"]], "elapsed_min": 12, "stages": [],
           **({"direction": facts} if facts else {}), **extra}
    if done:
        row.setdefault("outcome", "success")
        row.setdefault("result_at", NOW - 60)
    return row


def code_row():
    return {"id": CODE, "title": "전달부 판 교체", "state": "working", "shape": "staged", "capability": "code",
            "intensity": "standard", "field": "code", "elapsed_min": 31, "stages": [],
            "chain": [["frame", "done"], ["code", "active"]]}


OPEN = {"state": "open", "questions": 2, "ask": QUESTION}
DONE = {"state": "done", "decided": 2, "on_behalf": False, "result": "사설 접속을 기본으로", "remaining": "휴대폰 접속은 나중에",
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
        for closed_at, shown in ((NOW - 60, True), (NOW - 599, True), (NOW - 601, False)):
            for extra in ({}, {"direction_only": True}):
                model = panel([frame_row(DONE, done=True, result_at=closed_at, **extra)])
                self.assertEqual(bool(model["directions"]), shown, (closed_at, extra))
        # The person's next input ends it, as it ends a route's result.
        after = {"human": {"at": NOW - 30}}
        for extra in ({}, {"direction_only": True}):
            self.assertEqual(panel([frame_row(DONE, done=True, **extra)], display=after)["directions"], [])
        # A record added for its box alone is never a route row.
        model = panel([code_row(), frame_row(DONE, done=True, direction_only=True)], label="route 1")
        self.assertEqual([route["id"] for route in model["routes"]], [CODE])
        self.assertEqual(model["route_total"], 1)
        # Answered and not closed yet (the first work is being started): the box already says what was decided.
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


class AttachedByFleet(Case):
    def session(self, *nodes):
        return mock.Mock(route_chain={"nodes": list(nodes)})

    def node(self, rid, *, at=NOW - 60, state="done", capability="route-frame"):
        return {"route_id": rid, "route_file": "/fixture/%s.json" % rid, "state": state, "capability": capability,
                "result": {"at": at, "result": "success", "name": TITLE, "route_id": rid}}

    def attach(self, records, session, facts=DONE):
        with mock.patch.object(live, "_collect_routes", return_value={}), \
                mock.patch("fleet.route.load", lambda path, _hash, rid: {"route_id": rid, "capability": "route-frame"}), \
                mock.patch.object(frame_discussion, "facts", return_value=facts) as read:
            live._attach_directions(records, session, {"sessions": [], "jobs": []}, NOW)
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
        for node in (self.node(FRAME, at=NOW - 700), self.node(FRAME, state="open"), self.node(FRAME, capability="autopilot-code")):
            records = [{"id": CODE, "shape": "staged"}]
            read = self.attach(records, self.session(node))
            self.assertEqual(len(records), 1, node)
            self.assertEqual(read.call_count, 0, "an old or open check is not read for a box")
        records = []
        self.attach(records, self.session(self.node(FRAME)), None)
        self.assertEqual(records, [])


class ThroughFleet(Case):
    def test_2_a_framed_route_row_carries_its_check_to_the_panel(self):
        from fleet.collectors import dispatch  # noqa: F401  (the collectors register their readers)
        from fleet.model import DispatchJob, Session, WorkProjection
        session = Session(harness="claude", pid=os.getpid(), session_id="sid-1", session_tag="s1", cwd="/fixture", liveness="idle")
        record = {"route_id": FRAME, "capability": "route-frame", "selection": {"shape": "framed"}, "owner_attempt_id": "att-1"}
        work = WorkProjection(source="route-exact", route_id=FRAME,
                              _route_view={"record": record, "view": {
                                  "nodes": [{"id": "frame", "state": "done"}, {"id": "frame-review", "state": "todo"}],
                                  "liveness": "working"}})
        job = DispatchJob(key="owner", slug="frame", harness="claude", depth=1, route_id=FRAME, attempt_id="att-1",
                          parent_sid="sid-1", liveness="idle", work_projection=work)
        with mock.patch.object(frame_discussion, "facts", return_value=OPEN) as read:
            _, panels = live.session_route_status({"sessions": [session], "jobs": [job], "resources": []}, include_details=True)
        row, = panels["claude\0sid-1"]
        self.assertEqual((row["shape"], row["direction"]), ("framed", OPEN))
        self.assertEqual(read.call_args[0][0]["route_id"], FRAME)

    def test_1_the_cycle_is_found_with_the_sealed_route_keys_only(self):
        import artifact_producer
        frame_discussion._CYCLES.clear()
        self.addCleanup(frame_discussion._CYCLES.clear)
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
  const brief=c.summary?()=>c.summary:undefined;
  const v=pv.render({width:c.width??40,height:c.height??40,side:c.side??true,fill:true,harness:c.harness??'claude',model:c.model,state:'idle',frame:1,
    brief,background:'dark',configuration:{theme:'terminal',rule_motion:'off'},folded:false,tab:'work'});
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


def summary(route=FRAME, answerable=True):
    return {"count": 1, "label": "QUESTIONS", "answerable": answerable,
            "waits": [{"word": "답 대기", "line": [{"text": QUESTION}], "answerable": answerable, "open": "q1", "route": route}]}


def inside(row):
    return row.strip("│ ").strip("│ ").rstrip()


def box_rows(rows, head):
    start = next(i for i, row in enumerate(rows) if "╭" in row and head in row)
    end = next(i for i in range(start, len(rows)) if "╰" in rows[i])
    return rows[start:end + 1]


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

    def test_3_no_second_line_in_dispatch_and_the_counts_follow(self):
        model = model_for([frame_row(OPEN), code_row()])
        view, plain = render({"model": model}, {"model": {**model, "directions": []}})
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


class EndedBox(Case):
    def test_4_the_ended_box(self):
        model = model_for([code_row(), frame_row(DONE, done=True)])
        behalf = model_for([code_row(), frame_row(BEHALF, done=True)])
        view, other = render({"model": model, "width": 48}, {"model": behalf, "width": 48})
        rows = box_rows(view["rows"], "DISCUSSION")
        self.assertIn("끝", rows[0])
        self.assertEqual([inside(row) for row in rows[1:-1]],
                         ["✓ " + TITLE, "결론: 사설 접속을 기본으로", "정한 것 2", "남은 쟁점: 휴대폰 접속은 나중에",
                          "이어진 작업: code(team·standard) ›"])
        self.assertIn("정한 것 2 · 대신 정함", "\n".join(box_rows(other["rows"], "DISCUSSION")))
        self.assertEqual(action_at(view, "이어진 작업:"), ["popup:ROUTE:" + CODE])
        self.assertEqual(action_at(view, "결론:"), ["popup:ROUTE:" + CODE])
        # An ended check waits for no one: no `⇄N`, and no `frame → ??` line.
        self.assertNotIn("⇄1", "\n".join(view["rows"]))
        self.assertNotIn("→ ??", "\n".join(view["rows"]))

    def test_4_a_next_route_that_left_the_panel(self):
        model = model_for([frame_row({**DONE, "next": {**DONE["next"], "route_id": "rt-gone000000000001"}}, done=True)])
        view, = render({"model": model, "width": 48})
        self.assertIn("이어진 작업: code(team·standard) ›", "\n".join(view["rows"]))
        self.assertEqual(action_at(view, "이어진 작업:"), ["popup:ROUTE:" + FRAME])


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
        self.assertIn("이어진 작업: code ›", rows, "the next work drops its bracket before it is cut")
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
