#!/usr/bin/env python3
"""The goal document's one line: read from the path a task writes, shown on the launch card,
the steward check and the saved card, and nothing at all without such a document. And the
person's own words under it on a card that is handed on. Every sentence here is made up."""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import io
import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path[:0] = [str(HERE), str(HERE.parent / "tools")]

import goal_line as G  # noqa: E402
import session_card_format as cards  # noqa: E402
import session_tidy as st  # noqa: E402
import steward_check as SC  # noqa: E402
import work_intent as WI  # noqa: E402

SID = "11111111-aaaa-4bbb-8ccc-000000000001"
END = "사용자가 문제를 한 번 말하면 고쳐진 것을 볼 때까지 하팅이 쥔다."
PREMISE = "「설치했다」로 닫지 않는다."
DOC = (f"# 목표 — 다시 말하지 않아도 되게 (2026-12-24 정함, 감독)\n\n## 사용자 말씀 (원문)\n- 「그만」\n\n"
       f"## 끝의 모습\n{END} 둘째 문장.\n\n## 전제 (이미 정한 것)\n- {PREMISE}\n- 둘째 전제.\n")


def korean():
    return WI._ui_text().translator("ko")


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name).resolve()
        self.root = self.repo / ".agent_reports"
        self.jobs = self.repo / "jobs.log"
        self.jobs.write_text("", encoding="utf-8")
        env = mock.patch.dict(os.environ, {"AGENT_DISPATCH_JOBS": str(self.jobs), "FLEET_NOW_LANG": "ko"})
        env.start()
        self.addCleanup(env.stop)
        self.routes = 0

    def goal(self, name="GOAL-SAY-1224.md", text=DOC, day=(2026, 12, 24)):
        path = self.root / "research/topic/inputs" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        import datetime
        stamp = datetime.datetime(*day, 12).timestamp()
        os.utime(path, (stamp, stamp))
        return path

    def route(self, request):
        self.routes += 1
        return {"route_id": f"rt-{self.routes:016x}", "capability": "autopilot-code",
                "artifact_root": str(self.root), "work_request": {"text": request, "owner_harness": None}}

    def launch(self, request, sid=SID, depth="1", harness="claude", root=None, at=None, status="open", more=""):
        route = self.route(request)
        path = self.root / ".runtime/routes" / (route["route_id"] + ".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(route, ensure_ascii=False), encoding="utf-8")
        meta = (f"capability=x,dispatch_depth={depth},harness={harness},parent_sid={sid},"
                f"route_file={path},route_id={route['route_id']},artifact_root={root or self.root},attempt_id=att-{self.routes}")
        with self.jobs.open("a", encoding="utf-8") as handle:
            handle.write(f"{G._stamp(at) if at else f'2026-12-24T00:00:{self.routes:02d}'}Z\t{status}\t/w\t/w\tslug-{self.routes}\t{meta}{more}\n")
        return route


class ReadTest(Base):
    def test_end_state_premise_date_and_path(self):
        path = self.goal()
        goal = G.task_goals(f"목표 글: {path}", str(self.root))[0]
        self.assertEqual((goal["end"], goal["premise"], goal["date"]), (END, PREMISE, "12-24"))
        self.assertEqual(G.line(goal, str(self.root), korean()),
                         f"목표: {END} · 전제: {PREMISE} (목표 글 12-24 고침 · research/topic/inputs/GOAL-SAY-1224.md)")
        english = G.line(goal, str(self.root), WI._ui_text().translator("en"))
        self.assertTrue(english.startswith(f"Goal: {END} · premise: "), english)

    def test_the_title_stands_in_and_a_table_is_not_an_end_state(self):
        path = self.goal(text="# 목표 — 기억이 닿게 (2026-12-23 정함, 감독)\n\n## 끝났다고 할 조건\n| 무엇 | 끝 |\n")
        goal = G.read_goal(path)
        self.assertEqual((goal["end"], goal["premise"]), ("기억이 닿게", ""))
        self.assertNotIn("전제", G.line(goal, str(self.root), korean()))

    def test_words_written_as_a_markdown_quotation_come_without_its_marks(self):
        ends = "\n\n## 끝의 모습\n\n창고 문이 닫혀 있다.\n"
        for words, said in (("> 창고 문이 왜\n> 열려 있지?\n>\n> 불도 켜져 있네", "창고 문이 왜 열려 있지?"),
                            ("> - 「문 닫아」 하신 말씀", "문 닫아"), ("기온이 > 5도면 열어", "기온이 > 5도면 열어")):
            path = self.goal(text="# 목표 — 문\n\n## 사용자 말씀\n\n" + words + ends)
            self.assertEqual(G.read_goal(path)["said"], said)

    def test_a_long_line_gives_up_the_premise_first_and_keeps_the_path(self):
        t, shown = korean(), "research/topic/inputs/GOAL-SAY-1224.md"
        goal = {"end": "끝" * 40, "premise": "전" * 90, "date": "12-24", "path": str(self.root / shown)}
        text = G.line(goal, str(self.root), t)
        self.assertEqual(len(text), G.MAX_LINE)
        self.assertIn("끝" * 40 + " · 전제: 전", text)
        self.assertTrue(text.endswith(f"… (목표 글 12-24 고침 · {shown})"), text)
        longer = G.line({**goal, "end": "끝" * 200}, str(self.root), t)
        self.assertEqual(len(longer), G.MAX_LINE)
        self.assertNotIn("전제", longer)
        self.assertTrue(longer.endswith(f"… (목표 글 12-24 고침 · {shown})"), longer)

    def test_missing_deleted_unreadable_and_similar_names_show_nothing(self):
        root = str(self.root)
        self.assertEqual(G.task_goals(f"목표 글: {self.root}/research/topic/inputs/GOAL-NONE.md", root), [])
        path = self.goal()
        path.unlink()
        self.assertEqual(G.task_goals(f"목표 글: {path}", root), [])
        for name in ("NOT-GOAL-x.md", "GOALS-x.md", "goal-x.md", "GOAL.md"):
            self.assertEqual(G.task_goals(f"읽기: {self.goal(name)}", root), [], name)
        self.goal("GOAL-x.md")
        self.assertEqual(G.task_goals("inputs/GOAL-x.md.bak · inputs/GOAL-x.mdx · GOAL-x.md", root), [])
        folder = self.root / "research/topic/inputs/GOAL-dir.md"
        folder.mkdir()
        self.assertEqual(G.task_goals(f"`{folder}`", root), [])
        locked = self.goal("GOAL-locked.md")
        with mock.patch("builtins.open", side_effect=PermissionError):
            self.assertIsNone(G.read_goal(locked))
        self.assertIsNone(G.read_goal(self.goal("GOAL-empty.md", text="")))

    def test_the_ways_a_task_writes_the_path(self):
        path = self.goal()
        for written in (str(path), f"`{path}`의 표", f"(원본:{path})",
                        ".agent_reports/research/topic/inputs/GOAL-SAY-1224.md.",
                        "research/topic/inputs/GOAL-SAY-1224.md", "[cf]의 inputs/GOAL-SAY-1224.md」"):
            self.assertEqual([g["end"] for g in G.task_goals(written, str(self.root))], [END], written)

    def test_two_documents_keep_their_order_and_a_not_doing_mention_comes_last(self):
        one, two = self.goal("GOAL-ONE.md"), self.goal("GOAL-TWO.md")
        text = f"안 할 것: {one}의 값은 다시 재지 않는다\n\n목표의 원본: {two}\n다시 {two}"
        self.assertEqual([Path(p).name for p in G.goal_paths(text, str(self.root))],
                         ["GOAL-TWO.md", "GOAL-ONE.md"])


class LaunchCardTest(Base):
    def test_one_line_right_under_the_intent(self):
        path = self.goal()
        self.goal("GOAL-TWO.md")
        route = self.route(f"의도: 고친다.\n왜: 보이게\n\n목표 글: {path} 과 inputs/GOAL-TWO.md")
        lines = WI.card_lines(route, t=korean())
        self.assertEqual(lines[0], "  [의도] 고친다.")
        self.assertEqual(lines[1], "    " + G.line(G.read_goal(path), str(self.root), korean()))
        self.assertEqual(lines[2], "    왜 보이게")
        self.assertEqual(sum("목표:" in line for line in lines), 1)
        self.assertEqual(WI.card_lines(route), lines)                       # no translator: Korean labels
        self.assertNotIn("목표 글 12-24 고침", WI.prompt_block(route))       # workers' text is unchanged

    def test_without_a_document_the_card_is_the_same_bytes(self):
        path = self.goal()
        requests = ["의도: 고친다.\n왜: 보이게\n\n본문.", f"의도: 고친다.\n\n목표 글: {path}",
                    "의도: 고친다.\n\n목표 글: inputs/GOAL-NONE.md"]
        path.unlink()
        for request in requests:
            route = self.route(request)
            with mock.patch.object(WI, "goal_line_of", return_value=""):
                before = WI.card_lines(route, t=korean())
            self.assertEqual(WI.card_lines(route, t=korean()), before)


class CompletionSummaryTest(Base):
    def report(self, text):
        path = self.repo / "final_report.md"
        path.write_text(text, encoding="utf-8")
        return str(path)

    def test_the_line_goes_right_under_the_intent_and_the_rest_is_unchanged(self):
        path = self.goal()
        short = self.report("## 바뀐 것\n- 하나\n\n## 못 한 것\n- 둘\n")
        long = self.repo / "long" / "final_report.md"                      # a summary that fills its cap
        long.parent.mkdir()
        long.write_text("## 바뀐 것\n" + "- 바뀐 줄 " * 200 + "\n\n## 검증\n" + "- 확인한 줄 " * 200
                        + "\n\n## 못 한 것\n" + "- 남은 줄 " * 200 + "\n", encoding="utf-8")
        line = G.line(G.read_goal(path), str(self.root), korean())
        for request in (f"의도: 고친다.\n완료: 시험 통과.\n\n목표 글: {path}", f"목표 글: {path} 의 표를 채운다."):
            for primary in (short, str(long)):
                route = self.route(request)
                with mock.patch.object(WI, "goal_line_of", return_value=""):
                    before = WI.completion_summary(route, primary, t=korean())
                got = WI.completion_summary(route, primary, t=korean())
                lines = got.split("\n")
                self.assertTrue(lines[1].startswith("의도: "), lines)
                self.assertEqual(lines[2], line, lines)
                self.assertEqual(got.replace(line + "\n", "", 1), before)
                self.assertIn(primary, got)                               # the report path is never pushed out
                self.assertEqual(WI.completion_line(got, korean()), WI.completion_line(before, korean()))

    def test_without_a_document_the_summary_is_the_same_bytes(self):
        path = self.goal()
        primary = self.report("## 바뀐 것\n- 하나\n")
        path.unlink()
        for request in ("의도: 고친다.\n\n본문.", f"의도: 고친다.\n\n목표 글: {path}"):
            route = self.route(request)
            with mock.patch.object(WI, "goal_line_of", return_value=""):
                before = WI.completion_summary(route, primary, t=korean())
            self.assertEqual(WI.completion_summary(route, primary, t=korean()), before)


class CheckBase(Base):
    def setUp(self):
        super().setUp()
        self.seen = {"targets": [{"name": "worker", "harness": "claude", "session_id": "sid-w",
                                  "state": "idle", "liveness": "live"}],
                     "pending_messages": 0, "open_work": ["남은 일"]}
        for name, value in (("_role_held", lambda h, s: {"held": True, "reason": None, "successor": None,
                                                        "origins": ["sid-origin"]}),
                            ("_observe_role", lambda h, s: {**self.seen, "targets": list(self.seen["targets"])})):
            patch = mock.patch.object(SC, name, side_effect=value)
            patch.start()
            self.addCleanup(patch.stop)
        for name in ("ensure_normal_runner", "request_dispatch_reconciliation"):
            patch = mock.patch("peer_obligations." + name, return_value=False)
            patch.start()
            self.addCleanup(patch.stop)

    def check(self, harness="claude", now=1_000_000.0, sid=SID):
        import peer_obligations
        store = peer_obligations.ObligationStore(Path(tempfile.mkdtemp(dir=self.repo)))   # each check is a first one
        out = io.StringIO()
        with mock.patch.object(SC, "_store", return_value=store):
            self.assertEqual(SC.cmd_check(harness, sid, now=now, out=out), 0)
        return out.getvalue().splitlines()


class StewardCheckTest(CheckBase):
    def test_the_two_latest_documents_right_above_the_next_actions(self):
        old, one, two = self.goal("GOAL-OLD.md"), self.goal("GOAL-ONE.md"), self.goal("GOAL-TWO.md")
        self.launch(f"목표 글: {old}")
        self.launch(f"목표 글: {one}", sid="sid-origin")       # launched before this session took the role over
        self.launch(f"목표 글: {two}")
        self.launch(f"목표 글: {two}")                          # the same one again is not a second line
        self.launch(f"목표 글: {old}", sid="someone-else")
        self.launch(f"목표 글: {old}", depth="2")
        lines = self.check()
        goals = [line for line in lines if line.startswith("목표: ")]
        self.assertEqual([line.rsplit("/", 1)[1] for line in goals], ["GOAL-TWO.md)", "GOAL-ONE.md)"])
        first_next = next(i for i, line in enumerate(lines) if line.startswith("next="))
        self.assertEqual(lines[first_next - 2:first_next], goals)
        for harness in ("codex", "opencode"):
            self.assertEqual([line for line in self.check(harness) if line.startswith("목표: ")], goals)

    def test_nothing_left_still_shows_the_goal(self):
        self.launch(f"목표 글: {self.goal()}")
        self.seen = {"targets": [], "pending_messages": 0}
        lines = self.check()
        self.assertTrue(lines[-2].startswith("목표: "), lines)
        self.assertTrue(lines[-1].startswith("hint=nothing to supervise"), lines)

    def test_without_a_document_the_output_is_the_same_bytes(self):
        path = self.goal()
        self.launch("목표 글 없이 한 일")
        self.launch(f"목표 글: {path}")
        path.unlink()
        self.launch("목표 글: inputs/GOAL-NONE.md")
        with mock.patch.object(SC, "goal_lines", return_value=[]):
            before = self.check()
        self.assertEqual(self.check(), before)
        self.jobs.unlink()                                                  # an unreadable registry says nothing
        self.assertEqual(self.check(), before)


class StandsTest(CheckBase):
    """A goal stands until its status line says it was achieved or stopped, and one that stopped moving says for how long (12-29)."""

    OTHER = "22222222-aaaa-4bbb-8ccc-000000000002"
    DAY = 86400

    def setUp(self):
        super().setUp()
        for held in (G._launches, G._reads, G._complete, G._begun):
            held.clear()
        for patch in (mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.repo / "state")}),
                      mock.patch.object(SC, "_holder_cwd", return_value=str(self.repo)),
                      *(mock.patch.object(G, name, value) for name, value in
                        (("_LOOK_SECONDS", 0), ("_LOOK_WAIT", 5), ("_FIRST_READ_SECONDS", 5), ("_RETRY_SECONDS", 0)))):
            patch.start()
            self.addCleanup(patch.stop)
        self.now = __import__("datetime").datetime(2026, 12, 29, 12).timestamp()
        self.numbers({SID: "74", self.OTHER: "cf"})

    def numbers(self, tags, since=1.0):
        path = self.repo / "state/agent-fleet/tag-assignments.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"version": 1, "assignments": [
            {"harness": "claude", "session_id": sid, "tag": tag, "first_seen": since, "started_at": 1.0}
            for sid, tag in tags.items()]}), encoding="utf-8")

    def aged(self, name, days, owner="74", status="", end="창고 문이 닫혀 있다."):
        """A goal document last changed that many days ago."""
        path = self.goal(name, f"# 목표 — 창고 (2026-12-01 정함, 감독{f' [{owner}]' if owner else ''})\n\n{status}\n\n"
                               f"## 끝의 모습\n{end}\n\n## 사용자 말씀 (원문)\n상태: 이룸 2026-12-02 — 말씀 안의 줄은 상태가 아니다\n")
        os.utime(path, (self.now - days * self.DAY,) * 2)
        return path

    def stalled(self, now=None, **more):
        """``{document: its line in the check}`` of the goals the check calls stalled."""
        lines = [line for line in self.check(now=now or self.now, **more) if line.startswith("멈춘 목표:")]
        return {Path(line.rsplit("(", 1)[1][:-1]).name: line for line in lines}

    def test_1_a_goal_left_for_eight_days_is_named_with_its_days(self):
        path = self.aged("GOAL-LEFT.md", 10)
        self.launch(f"목표 글: {path}", sid=self.OTHER, at=self.now - 8 * self.DAY - 60, status="done")      # it left the work to others
        lines = self.check(now=self.now)
        said = "멈춘 목표: 창고 문이 닫혀 있다. · 8일째 멈춤 (research/topic/inputs/GOAL-LEFT.md)"
        self.assertIn(said, lines)
        advice = lines[lines.index(said) + 1]
        for word in ("이어 하", "상태: 쉼 YYYY-MM-DD까지 — ", "상태: 이룸 YYYY-MM-DD — ", "상태: 그만둠 YYYY-MM-DD — ", "사용자께 말", "패널 질문"):
            self.assertIn(word, advice)
        self.assertTrue(lines[lines.index(advice) + 1].startswith("next="), lines)
        self.seen = {"targets": [], "pending_messages": 0}                        # nothing left to supervise: said all the same
        self.assertIn(said, self.check(now=self.now))
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "en"}):
            self.assertIn("Stalled goal: 창고 문이 닫혀 있다. · no movement for 8 days (research/topic/inputs/GOAL-LEFT.md)",
                          self.check(now=self.now))

    def test_2_every_open_goal_is_named_once(self):
        """However many there are and however long ago each moved: the ones being worked on, the ones at rest, then every stalled one."""
        for days in (0, 0.1, 0.2, 1, 3, 5, 9):
            self.launch(f"목표 글: {self.aged(f'GOAL-{days}.md', days)}", at=self.now - days * self.DAY, status="done")
        self.aged("GOAL-REST.md", 6, status="상태: 쉼 2027-01-01까지 — 열쇠를 기다림")
        self.aged("GOAL-NEW.md", 1.5)                                             # no work was ever launched for it
        lines = self.check(now=self.now)
        shown = [line for line in lines if line.startswith(("목표:", "쉬는 목표:", "멈춘 목표:"))]
        self.assertEqual([(line.split(":")[0], Path(line.rsplit(" · ", 1)[1] if line.startswith("목표") else line.rsplit("(", 1)[1]).name[:-1])
                          for line in shown],
                         [*(("목표", f"GOAL-{name}.md") for name in ("0", "0.1", "0.2", "1", "NEW")), ("쉬는 목표", "GOAL-REST.md"),
                          *(("멈춘 목표", f"GOAL-{days}.md") for days in (9, 5, 3))])
        self.assertIn(" · 2027-01-01까지 쉼 (", shown[5])
        self.assertEqual([line.split(" · ")[1].split()[0] for line in shown[6:]], ["9일째", "5일째", "3일째"])
        self.assertEqual(sum("상태: 쉼" in line for line in lines), 1)
        for harness in ("codex", "opencode"):
            self.assertEqual(len(self.stalled(harness=harness)), 3)
        long = self.aged("GOAL-LONG.md", 4, end="끝" * 300)
        self.assertEqual(len(self.stalled()[long.name]), G.MAX_LINE)
        self.assertTrue(self.stalled()[long.name].endswith("… · 4일째 멈춤 (research/topic/inputs/GOAL-LONG.md)"))

    def test_2_two_documents_of_one_name_are_both_named(self):
        """Two topics may each have a goal document of the same file name."""
        one = self.aged("GOAL-SAME.md", 0.5)
        other = self.root / "research/another/inputs/GOAL-SAME.md"
        other.parent.mkdir(parents=True)
        other.write_text(one.read_text(encoding="utf-8"), encoding="utf-8")
        os.utime(other, (self.now - self.DAY,) * 2)
        self.launch(f"목표 글: {one}", at=self.now - 3600, status="done")
        lines = [line for line in self.check(now=self.now) if line.startswith("목표: ")]
        self.assertEqual([line.rsplit(" · ", 1)[1] for line in lines],
                         ["research/topic/inputs/GOAL-SAME.md)", "research/another/inputs/GOAL-SAME.md)"])

    def test_3_an_ended_goal_and_one_at_rest_are_not_in_the_check(self):
        for status in ("상태: 이룸 2026-12-20 — 닫힌 것을 봄", "상태: 그만둠 2026-12-20 — 「창고는 그만두자」", "**상태**: 이룸 2026-12-20",
                       "Status: achieved 2026-12-20 — seen shut", "status: stopped 2026-12-20 - sold"):
            path = self.aged("GOAL-A.md", 9, status=status)
            self.launch(f"목표 글: {path}", at=self.now - 8 * self.DAY, status="done")
            self.assertNotIn("GOAL-A.md", "\n".join(self.check(now=self.now)), status)
        for status in ("상태: 쉼 2026-12-29까지 — 열쇠를 기다림", "Status: resting until 2026-12-29 — the key"):
            self.aged("GOAL-A.md", 9, status=status)
            evening = self.now + 11.9 * 3600                                      # through the day it names
            self.assertEqual(self.stalled(now=evening), {}, status)
            self.assertEqual(sum(line.startswith("쉬는 목표: ") and "GOAL-A.md" in line for line in self.check(now=evening)), 1, status)
            self.assertIn("8일째 멈춤", self.stalled(now=evening + 3600)["GOAL-A.md"])
        for status in ("상태: 거의 다 됨", "상태: 이룸", "상태: 이룸 2027-01-10까지", "상태: 이룸 2026-12-20에 될 예정", "상태: 이룸 2026-13-40 — x",
                       "상태: 그만둠 2026-12-20", "상태: 그만둠 2026-12-20 — ", "Status: stopped 2026-12-20 -",            # a stop with no reason
                       "상태: 쉼 — 까닭", "상태: 쉼 2027-01-01 — x", "Status: done 2026-12-20", "상태: 이룸 아님 2026-12-20 — x", ""):
            self.aged("GOAL-A.md", 9, status=status)
            self.assertIn("8일째 멈춤", self.stalled()["GOAL-A.md"], status)

    def test_3_an_ended_goal_leaves_its_place_among_the_two_latest(self):
        one, two, three = (self.aged(f"GOAL-{name}.md", 1) for name in ("ONE", "TWO", "THREE"))
        for path in (one, two, three):
            self.launch(f"목표 글: {path}", at=self.now - 3600)
        self.aged("GOAL-THREE.md", 1, status="상태: 이룸 2026-12-28 — 봄")
        self.assertEqual([G.written_name(line) for line in self.check(now=self.now) if line.startswith("목표:")],
                         ["GOAL-TWO.md", "GOAL-ONE.md"])

    def test_4_a_goal_that_moves_or_has_work_running_is_not_stalled(self):
        import dispatch_contract_process as processes
        path = self.aged("GOAL-A.md", 1.9)
        self.launch(f"목표 글: {path}", at=self.now - 6 * self.DAY, status="done")
        self.assertEqual(self.stalled(), {})                                      # its document changed
        self.aged("GOAL-A.md", 2)
        self.assertIn("2일째 멈춤", self.stalled()["GOAL-A.md"])
        self.launch(f"참고: {self.aged('GOAL-B.md', 9)}\n목표 글: {path}", at=self.now - self.DAY, status="done")
        self.assertEqual(self.stalled(), {})                                      # work for it, and for one it names besides
        self.jobs.write_text("", encoding="utf-8")
        G._launches.clear()
        self.launch(f"목표 글: {path}", at=self.now - 3600, status="done", root=self.repo / "other/.agent_reports")
        self.assertNotIn("GOAL-A.md", self.stalled())                             # this window's work, launched from another project
        self.jobs.write_text("", encoding="utf-8")
        G._launches.clear()
        start = processes.process_start_ticks(os.getpid())
        for state, more, stands in (("open", f",pid={os.getpid()},pid_start={start}", False),
                                    ("open", f",pid={os.getpid()},pid_start=1", True),           # its process is gone, the row left open
                                    ("open", "", True), ("done", f",pid={os.getpid()},pid_start={start}", True)):
            self.jobs.write_text("", encoding="utf-8")
            G._launches.clear()
            self.launch(f"목표 글: {path}", at=self.now - 5 * self.DAY, status=state, more=more)
            self.assertEqual("GOAL-A.md" in self.stalled(), stands, (state, more))

    def test_5_another_window_s_goal_is_not_named_and_one_nobody_has_is(self):
        self.aged("GOAL-THEIRS.md", 5, owner="cf")
        self.assertEqual(self.stalled(), {})
        plain = self.aged("GOAL-PLAIN.md", 9, owner="")
        self.launch(f"목표 글: {plain}", sid=self.OTHER, at=self.now - 6 * self.DAY, status="done")
        self.assertEqual(self.stalled(), {})                                      # [cf] worked on it in the last seven days
        self.assertEqual([*self.stalled(sid=self.OTHER)], ["GOAL-THEIRS.md", "GOAL-PLAIN.md"][::-1])
        self.assertNotIn("맡은 창", "".join(self.stalled(sid=self.OTHER).values()))
        later = self.now + 2 * self.DAY
        for sid in (SID, self.OTHER):                                             # nobody did: every steward of the project
            self.assertIn("8일째 멈춤 · 맡은 창 모름 (", self.stalled(now=later, sid=sid)["GOAL-PLAIN.md"])
        # One at rest or changed since stays in the check of the window that worked on it, however long ago that was.
        for status, begins in (("상태: 쉼 2027-02-01까지 — 열쇠", "쉬는 목표: "), ("", "목표: ")):
            self.aged("GOAL-PLAIN.md", 0, owner="", status=status)
            shown = {sid: [line for line in self.check(now=self.now + self.DAY * 1.5, sid=sid) if "GOAL-PLAIN.md" in line] for sid in (SID, self.OTHER)}
            self.assertEqual(([line[:len(begins)] for line in shown[self.OTHER]], shown[SID]), ([begins], []))
        self.aged("GOAL-PLAIN.md", 9, owner="")
        self.numbers({SID: "74"})                                                 # [cf] closed and nobody took its seat on
        self.assertIn("5일째 멈춤 · 맡은 창 모름", self.stalled()["GOAL-THEIRS.md"])
        self.numbers({SID: "cf"}, since=self.now - self.DAY)                      # its number given to another window since
        self.assertIn("맡은 창 모름", self.stalled()["GOAL-THEIRS.md"])
        (self.repo / "state/agent-fleet/tag-assignments.json").unlink()            # no number can be known: nothing is guessed
        self.assertEqual(self.stalled(), {})

    def test_5_another_project_s_goal_is_not_named(self):
        far = self.repo / "other/.agent_reports/research/topic/inputs/GOAL-FAR.md"
        far.parent.mkdir(parents=True)
        far.write_text(DOC.replace("감독)", "감독 [74])"), encoding="utf-8")
        os.utime(far, (self.now - 9 * self.DAY,) * 2)
        self.launch(f"목표 글: {far}", at=self.now - 8 * self.DAY, status="done")
        self.assertEqual(self.stalled(), {})
        with mock.patch.object(SC, "_holder_cwd", return_value=None):              # a steward whose folder is not known
            self.aged("GOAL-A.md", 9)
            self.assertEqual(self.stalled(), {})

    def panel(self, *routes, now=None, sid=SID):
        tags = {SID: "74", self.OTHER: "cf"}
        self.rows = {"routes": [{"id": route["route_id"], "kind": "working", "state": "working"} for route in routes]}
        return G.panel_goals("claude", sid, str(self.root), self.rows, tag_of=lambda _harness, who: tags.get(who), now=now or self.now,
                             holders={tag: ("claude", who, 1.0) for who, tag in tags.items()}) or {"mine": [], "still": []}

    def drawn(self, **more):
        goals = self.panel(**more)
        return [[(Path(goal["path"]).name, goal["state"], goal["days"]) for goal in goals[part]] for part in ("mine", "still")]

    def test_6_no_time_that_passes_takes_a_goal_off_the_panel(self):
        paths = {days: self.aged(f"GOAL-{days}.md", days) for days in (1, 3, 5, 9)}
        for days in (5, 3, 1):
            self.launch(f"목표 글: {paths[days]}", at=self.now - days * self.DAY, status="done")
        self.aged("GOAL-REST.md", 6, status="상태: 쉼 2027-01-01까지 — 열쇠를 기다림")
        running = self.launch(f"목표 글: {paths[5]}", at=self.now - 4.5 * self.DAY)
        goals = self.panel(running)
        # A heading reads as it did, with where it stands added.
        self.assertEqual([{key: value for key, value in goal.items() if key not in ("state", "days", "day")} for goal in goals["mine"]], [
            {"id": G._goal_id(str(path)), "path": str(path), "end": "창고 문이 닫혀 있다.", "said": G.read_goal(path)["said"],
             "own": {"tag": "74", "key": "hb_claude", "me": True}} for path in (paths[5], paths[1])])
        self.assertEqual(self.rows["routes"][0]["goal"], goals["mine"][0]["id"])
        self.assertEqual([(goal["state"], goal["days"]) for goal in goals["mine"]], [("doing", 4), ("doing", 1)])
        still = [("GOAL-REST.md", "resting", 6), ("GOAL-3.md", "stalled", 3), ("GOAL-9.md", "stalled", 9)]      # (no work was ever launched for the last)
        self.assertEqual([(Path(goal["path"]).name, goal["state"], goal["days"]) for goal in goals["still"]], still)
        for later in (8, 40, 400):
            mine, still = self.drawn(now=self.now + later * self.DAY)
            self.assertEqual((mine, sorted(still)), ([], sorted((f"GOAL-{name}.md", "stalled", days + later)
                                                               for name, days in ((1, 1), (3, 3), (5, 4), (9, 9), ("REST", 6)))), later)
        self.assertEqual(self.drawn(sid=self.OTHER), [[], []])                    # another window's

    def test_6_an_ended_goal_is_there_that_day_and_the_next(self):
        path = self.aged("GOAL-A.md", 0)
        self.launch(f"목표 글: {path}", at=self.now - 3600, status="done")
        for word, state in (("이룸", "achieved"), ("그만둠", "stopped")):
            self.aged("GOAL-A.md", 0, status=f"상태: {word} 2026-12-29 — 까닭")
            self.assertEqual([self.drawn(now=self.now + days * self.DAY) for days in (0, 1, 2)],
                             [[[], [("GOAL-A.md", state, 0)]], [[], [("GOAL-A.md", state, 1)]], [[], []]])
        self.assertEqual(self.panel()["still"][0]["day"], "2026-12-29")
        self.aged("GOAL-A.md", 0, status="상태: 그만둠 2026-12-29")                  # a stop with no reason is no stop
        self.assertEqual(self.drawn(), [[("GOAL-A.md", "doing", 0)], []])

    def test_6_a_route_that_names_no_goal_goes_under_the_one_worked_on(self):
        self.aged("GOAL-OLD.md", 20)
        new = self.aged("GOAL-NEW.md", 1)
        self.launch(f"목표 글: {new}", at=self.now - self.DAY, status="done")
        bare = self.launch("이름 없음", at=self.now - 60)
        goals = self.panel(bare)
        self.assertEqual(self.rows["routes"][0]["goal"], goals["mine"][0]["id"])
        self.assertEqual(Path(goals["mine"][0]["path"]).name, "GOAL-NEW.md")
        self.aged("GOAL-NEW.md", 1, status="상태: 이룸 2026-12-29 — 봄")              # nor under one that ended
        self.jobs.write_text("", encoding="utf-8")
        G._launches.clear()
        bare = self.launch("이름 없음", at=self.now - 60)
        goals = self.panel(bare)                                                  # under its one open goal, which stands still all the same
        self.assertEqual((goals["mine"], self.rows["routes"][0]["goal"]), ([], goals["still"][0]["id"]))
        self.assertEqual([(Path(goal["path"]).name, goal["state"]) for goal in goals["still"]],
                         [("GOAL-OLD.md", "stalled"), ("GOAL-NEW.md", "achieved")])

    def test_6_only_work_for_a_goal_keeps_it_from_standing_still(self):
        """A route that names no goal is drawn under the window's one goal and is no work for it: the panel says what the check says."""
        path = self.aged("GOAL-LEFT.md", 5)
        self.launch(f"목표 글: {path}", at=self.now - 5 * self.DAY, status="done")
        before = self.panel()
        self.assertEqual((before["mine"], [(goal["state"], goal["days"]) for goal in before["still"]]), ([], [("stalled", 5)]))
        after = self.panel(self.launch("이름 없음", at=self.now - 60))
        self.assertEqual((after, self.rows["routes"][0]["goal"]), (before, before["still"][0]["id"]))
        self.assertIn("5일째 멈춤", self.stalled()["GOAL-LEFT.md"])
        self.assertEqual(self.drawn()[0], [])
        G._launches.clear()                                                       # (rows are added in the order of their times)
        named = self.panel(self.launch(f"목표 글: {path}", at=self.now - 3 * self.DAY))     # this one points at it, and runs
        self.assertEqual([(goal["state"], goal["days"]) for goal in named["mine"]], [("doing", 3)])

    def test_6_work_a_window_did_itself_moves_a_goal(self):
        path = self.aged("GOAL-LEFT.md", 9)
        self.launch(f"목표 글: {path}", at=self.now - 8 * self.DAY, status="done")
        self.assertEqual(self.drawn()[1], [("GOAL-LEFT.md", "stalled", 8)])
        for days, intensity in ((5, "direct"), (1, "quick")):
            route = self.route(f"목표 글: {path}")
            file = self.root / ".runtime/routes" / (route["route_id"] + ".json")
            file.write_text(json.dumps(route), encoding="utf-8")
            outcome = file.with_suffix(".outcome.json")
            outcome.write_text(json.dumps({"effective_intensity": intensity, "closed_at": G._stamp(self.now - days * self.DAY) + "Z"}))
            os.utime(outcome, (self.now - days * self.DAY,) * 2)
        G._reads.clear()
        self.assertEqual(self.drawn()[1], [("GOAL-LEFT.md", "stalled", 5)])
        self.assertIn("5일째 멈춤", self.stalled()["GOAL-LEFT.md"])                # the steward check says the same

    def test_6_a_stalled_drive_does_not_hold_the_panel(self):
        """The project's folder is a reader thread's to list; until it did, the headings are drawn without these values."""
        gate, real = __import__("threading").Event(), G.glob.glob
        self.addCleanup(gate.set)
        path = self.aged("GOAL-A.md", 1)
        self.launch(f"목표 글: {path}", at=self.now - self.DAY)
        with mock.patch.object(G.glob, "glob", lambda *args: (gate.wait(20), real(*args))[1]), mock.patch.object(G, "_LOOK_WAIT", 0.05):
            began = time.monotonic()
            goals = [self.panel() for _ in range(5)]
            self.assertLess(time.monotonic() - began, 5)
        self.assertEqual([[(goal["path"], goal["state"]) for goal in found["mine"]] for found in goals], [[(str(path), "doing")]] * 5)
        gate.set()


BODY = ("## 원래 목표\n- 하팅 백로그를 처리한다.\n\n## 지금 상황\n- 고치는 중\n\n"
        "## 다음 행동\n1. 시험")


def full_card(size):
    """A writer's card of exactly ``size`` bytes, in many whole lines so a cut would show."""
    head = "## 원래 목표\n- 하팅 백로그를 처리한다.\n\n## 진행 중\n"
    tail = "\n\n## 다음 할 일\n1. 마지막 줄까지 남아야 한다"
    room = size - len((head + tail).encode())
    rows, row = [], "- 감독이 쓴 줄은 main과 똑같이 남는다 " + "x" * 40
    while room > 2 * len((row + "\n").encode()):
        rows.append(row)
        room -= len((row + "\n").encode())
    rows.append("y" * room)
    body = head + "\n".join(rows) + tail
    assert len(body.encode()) == size
    return body


class CardBase(Base):
    def card(self, body, harness="claude", sid=SID):
        cwd = str(self.repo)
        seat = st.session_seat(st.resolve_seat(harness, cwd, env={}, sid=sid), harness, sid)
        return st.write_session_card(seat, harness, sid, body, cwd=cwd)

    def save(self, body, harness="claude", sid=SID):
        return self.card(body, harness, sid)["body"]

    def expected(self, path, others=0):
        return G.line(G.read_goal(path), str(self.root), korean(), others)

    def on_top(self, body, *lines):
        return body.replace("## 원래 목표\n", "## 원래 목표\n" + "".join(line + "\n" for line in lines), 1)


class SavedCardTest(CardBase):
    def test_the_latest_line_goes_first_in_the_original_goal_field_only(self):
        older, path = self.goal("GOAL-OLDER.md"), self.goal()
        for harness in ("claude", "codex", "opencode"):
            sid = SID.replace("1111", {"claude": "2222", "codex": "3333", "opencode": "4444"}[harness], 1)
            self.launch(f"목표 글: {older}", sid=sid, harness=harness)
            self.launch(f"목표 글: {path}", sid=sid, harness=harness)
            body = self.save(BODY, harness, sid)
            self.assertEqual(body, self.on_top(BODY, self.expected(path, 1)), harness)
            self.assertEqual(self.save(body, harness, sid), body)              # saved again: not twice

    def test_the_line_counts_the_other_open_goals_and_an_ended_one_leaves(self):
        """One goal a card, and how many more this window has open (12-29); only its status line takes a goal away."""
        paths = [self.goal(f"GOAL-{name}.md") for name in ("A", "B", "C", "D")]
        for path in paths[:3]:
            self.launch(f"목표 글: {path}")
        self.assertIn("(목표 글 12-24 고침 · 그 밖에 열린 목표 2 · research/topic/inputs/GOAL-C.md)", self.expected(paths[2], 2))
        body = self.save(BODY)
        self.assertEqual(body, self.on_top(BODY, self.expected(paths[2], 2)))     # (nobody worked on the fourth: whose it is is not known)
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "en"}):
            english = self.save(BODY)
        self.assertIn(" · other open goals 2 · research/topic/inputs/GOAL-C.md)", english)
        self.assertEqual(self.save(english), body)                                # either language's line is the tool's own
        ended = DOC.replace("\n\n## 사용자 말씀", "\n\n상태: 이룸 2026-12-24 — 봄\n\n## 사용자 말씀", 1)
        self.goal("GOAL-C.md", text=ended)
        self.assertEqual(self.save(body), self.on_top(BODY, self.expected(paths[1], 1)))
        self.goal("GOAL-A.md", text=ended)
        self.assertEqual(self.save(body), self.on_top(BODY, self.expected(paths[1])))
        self.goal("GOAL-B.md", text=ended)
        self.assertEqual(self.save(body), BODY)                                   # nor is the line an earlier save wrote kept

    def test_a_goal_whose_work_others_did_is_on_the_card_of_the_window_that_set_it(self):
        with mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.repo / "state")}):
            tags = self.repo / "state/agent-fleet/tag-assignments.json"
            tags.parent.mkdir(parents=True)
            tags.write_text(json.dumps({"version": 1, "assignments": [
                {"harness": "claude", "session_id": SID, "tag": "74", "first_seen": 1.0, "started_at": 1.0}]}), encoding="utf-8")
            path = self.goal(text=DOC.replace("감독)", "감독 [74])"))
            self.launch(f"목표 글: {path}", sid="22222222-aaaa-4bbb-8ccc-000000000002")
            self.assertEqual(self.save(BODY), self.on_top(BODY, self.expected(path)))

    def test_the_line_is_on_top_of_the_limit_and_the_writers_text_is_cut_as_without_it(self):
        path = self.goal()
        self.launch(f"목표 글: {path}")
        line = self.expected(path)
        for number, size in enumerate((8_190, st.CARD_BODY_MAX_BYTES, 12_000)):
            sid = SID[:-1] + str(number + 2)
            self.launch(f"목표 글: {path}", sid=sid)
            written = full_card(size)
            card = self.card(written, sid=sid)
            history = (st.state_root() / "card-history" / st.card_key(st.session_seat(
                st.resolve_seat("claude", str(self.repo), env={}, sid=sid), "claude", sid)) / "00000001.json")
            without = cards.bounded_body(written, st.CARD_BODY_MAX_BYTES, str(history))   # what main stores
            self.assertEqual(card["body"], self.on_top(without, line), size)
            self.assertEqual(st.take_goal_lines(card["body"]), (without, [line]))
            self.assertEqual(len(card["body"].encode()), len(without.encode()) + len((line + "\n").encode()))
            if size <= st.CARD_BODY_MAX_BYTES:                                  # a card that fits is not cut
                self.assertEqual(without, written)
                self.assertNotIn("source_history", card)
            else:                                                               # the whole text is kept aside
                self.assertEqual(json.loads(history.read_text(encoding="utf-8"))["body"],
                                 self.on_top(written, line))
            self.assertEqual(self.save(card["body"], sid=sid), card["body"], size)

    def test_an_inline_value_stays_on_its_heading_line(self):
        path = self.goal()
        self.launch(f"목표 글: {path}")
        body = self.save("**원래 목표**: 백로그 처리\n지금 상황: 중")
        self.assertEqual(body, f"**원래 목표**: 백로그 처리\n{self.expected(path)}\n지금 상황: 중")
        self.assertEqual(self.save(body), body)

    def test_lines_of_earlier_goals_leave_and_the_tools_own_line_is_renewed(self):
        one, two, three = self.goal("GOAL-A.md"), self.goal("GOAL-B.md"), self.goal("GOAL-C.md")
        english = G.line(G.read_goal(two), str(self.root), WI._ui_text().translator("en"))
        earlier = self.on_top(BODY, self.expected(one), english)
        self.launch(f"목표 글: {one}")
        self.launch(f"목표 글: {three}")
        self.assertEqual(self.save(earlier), self.on_top(BODY, self.expected(three, 1)))
        self.goal("GOAL-C.md", text=DOC.replace(END, "새 끝 문장."), day=(2026, 12, 30))
        renewed = self.save(self.on_top(BODY, self.expected(one)))
        self.assertEqual(renewed, self.on_top(BODY, self.expected(three, 1)))
        self.assertIn("목표 글 12-30 고침", renewed)

    def test_a_session_without_launches_keeps_the_line_it_took_over(self):
        path = self.goal()
        written = full_card(8_190)
        carried = self.on_top(written, self.expected(path))             # a successor's copy of the card
        self.assertEqual(self.save(carried), carried)                   # over the limit by that line only

    def test_a_persons_own_lines_are_left_alone(self):
        path = self.goal()
        self.launch(f"목표 글: {path}")
        shown = "research/topic/inputs/GOAL-SAY-1224.md"
        for written in (self.on_top(BODY, f"목표: 케언도 함께 끝낸다, 12월 안에 (원본 · {shown})"),
                        self.on_top(BODY, self.expected(path) + " — 단 케언 먼저"),
                        BODY.replace("- 하팅", f"- 목표 글 `{path}` — 하팅"),
                        BODY + f"\n{self.expected(path)}"):
            stored = self.save(written)
            self.assertTrue(all(line in stored.split("\n") for line in written.split("\n")), written)
        self.assertEqual(G.written_name(self.expected(path)), "GOAL-SAY-1224.md")

    def test_without_a_document_or_the_field_the_card_is_the_same_bytes(self):
        inline = "원래 목표: 백로그 처리\n지금 상황: 중"
        for body in (BODY, inline, "그냥 적은 카드"):
            self.assertEqual(self.save(body), body)                        # nothing launched
        path = self.goal()
        self.launch(f"목표 글: {path}")
        for body in ("그냥 적은 카드", "## 지금 상황\n- 중"):
            self.assertEqual(self.save(body), body)
        path.unlink()
        for body in (BODY, inline):
            self.assertEqual(self.save(body), body)

    def injected(self, card, notice=False, memory=False, now=2_000_000_000.0):
        """What a compacted session is given: the card saved for it, through the real start hook, and
        the room left for the experiment names after it."""
        cwd = str(self.repo)
        seat = st.session_seat(st.resolve_seat("claude", cwd, env={}, sid=SID), "claude", SID)
        stored = st.read_latest_card(seat)
        stored.update(body=card, authored_at_epoch=now - 60)
        stored["author"]["epoch"] = 0                       # written before the compaction that asks for it
        stored.pop("memory_refs", None)
        if memory:
            stored["memory_refs"] = {"revision": 1, "batch": "b1", "status": "applied", "refs": [
                {"id": f"mem-{n}", "kind": "preference", "headline": "기억 한 줄 " + "가" * 40} for n in range(8)]}
        st.atomic_write_json(st.card_json_path(seat), stored)
        st._notices_path(seat).unlink(missing_ok=True)
        if notice:
            st.write_notice(seat, "작업 끝: " + "나" * 120, author_harness="claude", author_sid=SID, now=now - 30)
        rooms: list[int] = []
        with mock.patch.object(st, "_lab_block", side_effect=lambda cwd, room: rooms.append(room) or ""), \
                mock.patch.object(st, "annotate_memory_changes", side_effect=lambda memory, project: memory):
            text = st.run_hook("claude", "start", SID, source="compact", cwd=cwd, env={}, now=now, deferred=[])
        return text, rooms

    def test_the_injected_text_carries_the_line_on_top_of_its_limit(self):
        path = self.goal()
        self.launch(f"목표 글: {path}")
        line = self.expected(path)
        tool = f"{line}\n사용자 말씀 (원문 · 목표 글):\n- 「그만」\n(사용자 말씀 끝)\n"
        for size in (900, 8_190):                                  # a card that fits the injection, a full one
            written = BODY if size == 900 else full_card(size)
            stored = self.save(written)
            without = st.take_goal_lines(stored)[0]
            self.assertEqual(without, written)
            for notice in (False, True):
                for memory in (False, True):
                    case = (size, notice, memory)
                    with mock.patch.object(st, "card_tool_lines", side_effect=lambda card: (card["body"], [])):
                        main, room = self.injected(without, notice, memory)    # no tool line: main's own text
                    got, got_room = self.injected(stored, notice, memory)
                    self.assertEqual(got_room, room, case)                 # the experiment names lose none
                    self.assertIn(tool, got, case)
                    self.assertEqual(got.replace(tool, "", 1), main, case)
                    self.assertEqual(len(got.encode()), len(main.encode()) + len(tool.encode()), case)
                    self.assertEqual("작업 끝: " in got, notice, case)
                    self.assertEqual("[참고할 기억]" in got, memory, case)
                    self.assertLessEqual(len(main.encode()) + 1, st.INJECTION_MAX_BYTES, case)

    def test_the_cache_opencode_reads_again_is_not_cut_shorter_by_the_line(self):
        path = self.goal()
        self.launch(f"목표 글: {path}", harness="opencode")
        line = self.expected(path)
        cwd = str(self.repo)
        stored = self.save(full_card(8_190), "opencode")
        seat = st.session_seat(st.resolve_seat("opencode", cwd, env={}, sid=SID), "opencode", SID)
        tool = f"{line}\n사용자 말씀 (원문 · 목표 글):\n- 「그만」\n(사용자 말씀 끝)\n"
        plain = mock.patch.object(st, "card_tool_lines", side_effect=lambda card: (card["body"], []))
        cached = {}
        for label, body in (("main", st.take_goal_lines(stored)[0]), ("got", stored)):
            if label == "main":
                plain.start()
            card = st.read_latest_card(seat)
            card["body"] = body
            st.atomic_write_json(st.card_json_path(seat), card)
            st._reread_path("opencode", SID).unlink(missing_ok=True)
            st._consumed_path(seat).unlink(missing_ok=True)
            st.run_hook("opencode", "start", SID, source="compact", cwd=cwd, env={}, now=2_000_000_000.0)
            first = st.read_json(st._reread_path("opencode", SID))
            # A later addition in the same epoch, long enough for the cache to reach its own limit.
            st._reread_path("opencode", SID).write_text(json.dumps(
                {**first, "text": first["text"] + "\n" + "다" * 400}), encoding="utf-8")
            st._consumed_path(seat).unlink(missing_ok=True)
            st.run_hook("opencode", "prompt", SID, cwd=cwd, env={}, now=2_000_000_000.0)
            cached[label] = st.read_json(st._reread_path("opencode", SID))["text"]
            if label == "main":
                plain.stop()
        self.assertGreater(len(cached["main"].encode()), 2 * st.INJECTION_MAX_BYTES - 4)   # it was cut there
        self.assertEqual(cached["got"].replace(tool, ""), cached["main"])

    def test_a_field_edit_keeps_every_other_byte(self):
        text = "머리말\n\n```\n## 원래 목표\n```\n## 원래 목표\n값\n\n## 지금 상황\n\n  들여쓰기"
        edited = cards.edit_field(text, "original_goal", lambda lines: lines[:1] + ["새 줄"] + lines[1:])
        self.assertEqual(edited, text.replace("## 원래 목표\n값", "## 원래 목표\n새 줄\n값"))


class PanelGoalsTest(Base):
    """The work tab's headings: which goal each route of the window stands under (12-24)."""

    OTHER = "22222222-aaaa-4bbb-8ccc-000000000002"

    def setUp(self):
        super().setUp()
        for held in (G._launches, G._reads, G._complete):
            held.clear()
        for name, value in (("_LOOK_SECONDS", 0), ("_LOOK_WAIT", 5), ("_FIRST_READ_SECONDS", 5)):      # (a loaded machine is not what these judge)
            patch = mock.patch.object(G, name, value)
            patch.start()
            self.addCleanup(patch.stop)
        self.one = self.goal("GOAL-ONE.md", DOC.replace("감독)", "감독 [74])"))
        self.two = self.goal("GOAL-TWO.md", "# 목표 — 기억이 닿게 (2026-12-23 정함)\n\n## 사용자 말씀(12-23, 원문)\n- 말씀 없이 적음\n")
        self.theirs = self.goal("GOAL-THEIRS.md", "# 목표 — 한 번 말하면 끝나게 (2026-12-23 정함, 백로그 감독 [cf])\n\n## 끝의 모습\n한 번\n")
        self.now = __import__("datetime").datetime.fromisoformat("2026-12-24T01:00:00+00:00").timestamp()

    def panel(self, *routes, **more):
        return {"routes": [{"id": route["route_id"], "kind": "working", "state": "working"} for route in routes], **more}

    def read(self, panel, **more):
        more.setdefault("tag_of", lambda harness, sid: {SID: "74", self.OTHER: "cf"}.get(sid))
        return G.panel_goals("claude", SID, str(self.root), panel, now=more.pop("now", self.now), **more)

    def names(self, goals):
        return [Path(goal["path"]).name for goal in (goals or {"mine": []})["mine"]]

    def test_the_task_s_own_words_come_first(self):
        named, bare, other = self.launch(f"목표 글: {self.one}"), self.launch("이름 없음"), self.launch(f"목표 글: {self.two}")
        panel = self.panel(named, bare, other, shells=[{"name": "make", "command": f"cat {self.two}", "state": "running"}],
                           scheduled=[{"name": "later", "source": str(self.one)}],
                           directions=[{"id": named["route_id"], "kind": "direction"}, {"id": "talk", "kind": "talk", "path": str(self.two)}])
        goals = self.read(panel)
        ids = {Path(goal["path"]).name: goal["id"] for goal in goals["mine"]}
        self.assertEqual(set(ids), {"GOAL-ONE.md", "GOAL-TWO.md"})
        one, two = ids["GOAL-ONE.md"], ids["GOAL-TWO.md"]
        self.assertEqual([row.get("goal") for row in panel["routes"]], [one, None, two])     # two goals: the one that names none is not guessed
        self.assertEqual([row.get("goal") for row in panel["directions"]], [one, None])
        self.assertFalse(any("goal" in row for row in [*panel["shells"], *panel["scheduled"]]))      # only routes stand under a goal
        self.assertEqual(self.names(self.read({**self.panel(), "shells": panel["shells"]}, now=self.now + 8 * 86400)), [])    # nor does a command make one

    def test_a_window_s_one_goal_takes_what_names_none(self):
        self.launch(f"목표 글: {self.one}")
        panel = self.panel(self.launch("이름 없음"), directions=[{"id": "rt-frame", "kind": "direction"}])
        goals = self.read(panel)
        self.assertEqual(self.names(goals), ["GOAL-ONE.md"])
        self.assertEqual({row["goal"] for row in [*panel["routes"], *panel["directions"]]}, {goals["mine"][0]["id"]})
        # Work for another window's goal brings that goal here: two of them, and one that names none is not guessed.
        panel = self.panel(self.launch(f"목표 글: {self.theirs}"), self.launch("이름 없음"))
        both = {Path(goal["path"]).name: goal["id"] for goal in self.read(panel)["mine"]}
        self.assertEqual(set(both), {"GOAL-ONE.md", "GOAL-THEIRS.md"})
        self.assertEqual([row.get("goal") for row in panel["routes"]], [both["GOAL-THEIRS.md"], None])

    def test_a_goal_is_the_window_s_that_set_it(self):
        """The number its title names, whoever launches work for it. One whose title names no number stands where work for it was
        launched: it neither moves to another window nor leaves the one that set it, however often or long ago either launched."""
        self.launch(f"목표 글: {self.one}", sid=self.OTHER)                                    # one it set, all its work launched elsewhere
        self.assertEqual(self.names(self.read(self.panel())), ["GOAL-ONE.md"])
        self.assertIsNone(self.read(self.panel(), tag_of=lambda _harness, _sid: None))         # a window with no number is no number's

        unnamed = self.launch(f"목표 글: {self.two}", sid=self.OTHER)
        self.assertEqual(self.names(self.read(self.panel())), ["GOAL-ONE.md"])                # another window's alone
        self.assertEqual(set(self.names(self.read(self.panel(unnamed)))), {"GOAL-ONE.md", "GOAL-TWO.md"})     # on this panel (its session went on under a new id)
        self.launch(f"목표 글: {self.two}")
        for _again in range(2):
            self.assertEqual(set(self.names(self.read(self.panel()))), {"GOAL-ONE.md", "GOAL-TWO.md"})
            self.launch(f"목표 글: {self.two}", sid=self.OTHER)

    def test_a_week_without_work_does_not_end_a_goal(self):
        """12-29 (the person: "애초에 목표는 명시적으로 닫는게 아닌이상 닫으면 안되지"): it stands among the still ones."""
        self.launch(f"목표 글: {self.one}")
        self.assertEqual(self.names(self.read(self.panel())), ["GOAL-ONE.md"])
        goals = self.read(self.panel(), now=self.now + 8 * 86400)
        self.assertEqual((goals["mine"], [Path(goal["path"]).name for goal in goals["still"]]), ([], ["GOAL-ONE.md"]))

    def test_a_window_that_launched_work_for_a_goal_has_it_for_a_day(self):
        """Nobody declares who works on a goal: launching work for it does, and it ends by itself a day after the last."""
        self.one.unlink()                                                         # (this window's own: it would stand here throughout)
        self.assertEqual(self.names(self.read(self.panel())), [])
        running = self.launch(f"목표 글: {self.theirs}")
        at = __import__("calendar").timegm(time.strptime(next(iter(G.week_launches(None, self.now).values()))["at"], "%Y-%m-%dT%H:%M:%S"))
        day = G.WORKED_SECONDS
        self.assertEqual(self.names(self.read(self.panel(), now=at + day - 1)), ["GOAL-THEIRS.md"])
        self.assertEqual(self.names(self.read(self.panel(), now=at + day + 1)), [])
        # Work of it still listed on this window's panel keeps the heading it stands under.
        self.assertEqual(self.names(self.read(self.panel(running), now=at + day + 1)), ["GOAL-THEIRS.md"])
        # A bare route of this window stands under its one goal.
        panel = self.panel(self.launch("이름 없음"))
        self.assertEqual(panel["routes"][0].get("goal"), None)
        goals = self.read(panel)
        self.assertEqual(panel["routes"][0]["goal"], goals["mine"][0]["id"])
        self.theirs.unlink()
        self.assertEqual(self.names(self.read(self.panel())), [])

    def test_a_heading_says_who_worked_on_it(self):
        """The windows that launched work for it in the last day, the latest first, each once; the one that set it is on the heading already."""
        third, gone = "33333333-aaaa-4bbb-8ccc-000000000003", "44444444-aaaa-4bbb-8ccc-000000000004"
        tags = {SID: "74", self.OTHER: "cf", third: "5a", gone: "99"}
        for sid in (third, self.OTHER, third, self.OTHER, SID, gone):
            self.launch(f"목표 글: {self.one}", sid=sid)
        rows = self.jobs.read_text(encoding="utf-8").splitlines(keepends=True)
        self.jobs.write_text("".join(f"2026-12-24T00:0{at}:00" + row[19:] for at, row in enumerate(rows)), encoding="utf-8")
        known = [("claude", SID), ("claude", self.OTHER), ("opencode", third)]
        read = lambda **more: self.read(self.panel(), tag_of=lambda _harness, sid: tags.get(sid), sessions=known, **more)["mine"][0]  # noqa: E731
        self.assertEqual(read()["worked"], [{"tag": "cf", "key": "hb_claude"}, {"tag": "5a", "key": "hb_opencode"}])      # (`gone` is no window now)
        # [cf]'s own goal: this window worked on it too, and is told apart.
        self.launch(f"목표 글: {self.theirs}")
        theirs = next(goal for goal in self.read(self.panel(), tag_of=lambda _harness, sid: tags.get(sid), sessions=known)["mine"] if goal["path"] == str(self.theirs))
        self.assertEqual(theirs["worked"], [{"tag": "74", "key": "hb_claude", "me": True}])
        # A day on, nobody.
        self.assertNotIn("worked", read(now=self.now + 2 * 86400))
        # A goal only its own window worked on has no such row.
        alone = self.read(self.panel(), tag_of=lambda _harness, sid: tags.get(sid), sessions=known[:1])["mine"]
        self.assertNotIn("worked", next(goal for goal in alone if goal["path"] == str(self.one)))

    def test_a_slow_first_reading_does_not_hold_the_panel(self):
        route, gate = self.launch(f"목표 글: {self.one}"), __import__("threading").Event()
        real = G._read_route
        with mock.patch.object(G, "_read_route", lambda name: (gate.wait(10), real(name))[1]), mock.patch.object(G, "_FIRST_READ_SECONDS", 0.05):
            panel = self.panel(route)
            self.assertIsNone(self.read(panel))
            self.assertNotIn("goal", panel["routes"][0])
            gate.set()
            deadline = time.time() + 10
            while G._asking and time.time() < deadline:
                time.sleep(0.01)
            self.assertTrue(self.read(panel))

    def test_a_stalled_drive_does_not_hold_a_later_drawing(self):
        route, gate = self.launch(f"목표 글: {self.one}"), __import__("threading").Event()
        self.launch(f"목표 글: {self.theirs}")
        first = self.read(self.panel(route))
        self.assertEqual(len(first["mine"]), 2)
        launches = G.week_launches(None, self.now)
        slow = lambda real: lambda *args, **kwargs: (gate.wait(20), real(*args, **kwargs))[1]  # noqa: E731
        with mock.patch.object(G.os, "stat", slow(os.stat)), mock.patch.object(G, "goal_paths", slow(G.goal_paths)), \
                mock.patch.object(G, "week_launches", return_value=launches), mock.patch.object(G, "_LOOK_WAIT", 0.05):
            began = time.monotonic()
            again = [self.read(self.panel(route)) for _ in range(5)]
            took = time.monotonic() - began
            gate.set()
        self.assertEqual(again, [first] * 5)
        self.assertLess(took, 2)

    def test_one_failed_read_of_a_document_does_not_hide_its_heading_for_good(self):
        route, real = self.launch(f"목표 글: {self.one}"), G.read_goal
        with mock.patch.object(G, "read_goal", return_value=None):
            self.assertIsNone(self.read(self.panel(route)))
        with mock.patch.object(G, "read_goal", side_effect=real) as again:
            self.assertEqual(self.names(self.read(self.panel(route))), ["GOAL-ONE.md"])
            self.read(self.panel(route))
        self.assertEqual(again.call_count, 1)

    def test_another_project_s_stalled_folder_does_not_hold_the_first_headings(self):
        route, far, gate = self.launch(f"목표 글: {self.one}"), "/stalled/project/.agent_reports", __import__("threading").Event()
        self.launch("이름 없음", sid=self.OTHER)
        rows = self.jobs.read_text(encoding="utf-8").splitlines(keepends=True)
        self.jobs.write_text("".join([*rows[:-1], rows[-1].replace(f"artifact_root={self.root}", f"artifact_root={far}")]), encoding="utf-8")
        self.assertIn(far, [row["root"] for row in G.week_launches(None, self.now).values()])
        real, goals, deadline = os.path.realpath, None, time.time() + 10
        self.addCleanup(gate.set)
        with mock.patch.object(G.os.path, "realpath", lambda path, **more: (str(path) == far and gate.wait(20), real(path, **more))[1]), \
                mock.patch.object(G, "_FIRST_READ_SECONDS", 0.2):
            while goals is None and time.time() < deadline:
                goals = self.read(self.panel(route))
            self.assertFalse(gate.is_set())
            self.assertNotIn(("real", far), G._reads)
            gate.set()
        self.assertEqual(self.names(goals), ["GOAL-ONE.md"])

    def test_a_route_file_no_reader_can_take_is_no_goal_and_ends_the_first_reading(self):
        broken = self.launch("이름 없음")
        (self.root / ".runtime/routes" / (broken["route_id"] + ".json")).write_text("[" * 200_000, encoding="utf-8")
        goals = self.read(self.panel(broken, self.launch(f"목표 글: {self.one}")))
        self.assertEqual(self.names(goals), ["GOAL-ONE.md"])

    def test_the_panel_hands_over_what_it_read(self):
        """The projection's own values: the windows the shared cache knows, this folder's artifact root."""
        import session_shell
        session_shell.registry_root()
        panel = self.panel(self.launch("이름 없음"))
        self.launch(f"목표 글: {self.theirs}")
        view = {"session_doers": {"claude\0" + SID: {}, "claude\0" + self.OTHER: {}}}
        def read(value):
            return session_shell._panel_goals("claude", SID, panel, value, str(self.repo))
        with mock.patch.object(G.time, "time", return_value=self.now):
            goals = read(view)
            self.assertEqual((self.names(goals), panel["routes"][0]["goal"]), (["GOAL-THEIRS.md"], goals["mine"][0]["id"]))
            self.assertEqual(self.names(read({})), ["GOAL-THEIRS.md"])
        with mock.patch.object(G, "panel_goals", side_effect=RuntimeError):
            self.assertIsNone(read(view))

    def test_the_popup_reads_the_document_and_its_finished_work(self):
        done, _open = self.launch(f"의도: 끝난 일의 뜻\n목표 글: {self.one}"), self.launch(f"의도: 도는 일\n목표 글: {self.one}")
        lines = self.jobs.read_text(encoding="utf-8").splitlines(keepends=True)
        lines[0] = lines[0].replace("\topen\t", "\tdone\t").rstrip("\n") + ",failure_class=pass\n"
        self.jobs.write_text("".join(lines), encoding="utf-8")
        with mock.patch.object(G.time, "time", return_value=self.now):
            rows = ["".join(part[0] for part in row) for row in G.popup_rows(str(self.one), 60)]
        text = "\n".join(rows)
        self.assertRegex(text, r"✓ 끝난 일의 뜻  12-2\d \d\d:\d\d")
        self.assertNotIn("도는 일", text)
        self.assertIn(END.split()[0], text)
        self.assertIn("둘째 전제.", text)
        self.assertIsNone(G.popup_rows("/etc/passwd", 60))
        self.assertIsNone(G.popup_rows(str(self.one) + ".gone/GOAL-x.md", 60))

    def direct(self, request, at, intensity="direct", passed=True, root=None):
        """Work a window did itself, ended at ``at``: a route file and its outcome, no registry row."""
        route = {**self.route(request), **({"artifact_root": root} if root else {})}
        path = self.root / ".runtime/routes" / (route["route_id"] + ".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(route, ensure_ascii=False), encoding="utf-8")
        outcome = path.with_suffix(".outcome.json")
        outcome.write_text(json.dumps({"effective_intensity": intensity, "closed_at": G._stamp(at) + ".123456Z", "terminal_gate_proven": passed}))
        os.utime(outcome, (at, at))
        return path

    def finished(self, path=None):
        with mock.patch.object(G.time, "time", return_value=self.now):
            rows = ["".join(part[0] for part in row) for row in G.popup_rows(str(path or self.one), 60)]
        return [row.split("  ")[0] for row in rows if row[:2] in ("✓ ", "✕ ")]

    def test_the_popup_shows_the_work_a_window_did_itself(self):
        """12-31 (the person: "direct도 기록이 남게 하팅에 개선 요청해"): among the launched work, by the time it ended, each once."""
        for hours, name in ((3, "맡긴 일 하나"), (1, "맡긴 일 둘")):
            self.launch(f"의도: {name}\n목표 글: {self.one}", at=self.now - hours * 3600, status="done", more=",failure_class=pass")
        self.assertEqual(self.finished(), ["✓ 맡긴 일 둘", "✓ 맡긴 일 하나"])
        self.direct(f"의도: 직접 한 일\n목표 글: {self.one}", self.now - 2 * 3600)
        # Its request may name the folder as another server does.
        self.direct(f"의도: 다른 서버의 일\n목표 글: /far/.agent_reports/{self.one.relative_to(self.root)}", self.now - 4 * 3600, passed=False,
                    root="/far/.agent_reports")
        self.direct(f"의도: 다른 목표의 일\n목표 글: {self.two}", self.now - 3600)
        self.direct(f"의도: 오래된 일\n목표 글: {self.one}", self.now - 8 * 86400)
        self.direct(f"의도: 등록부가 잊은 맡긴 일\n목표 글: {self.one}", self.now - 3600, intensity="quick")
        both = self.direct(f"의도: 등록부에도 있는 일\n목표 글: {self.one}", self.now - 5 * 3600)
        with self.jobs.open("a", encoding="utf-8") as jobs:
            jobs.write(f"{G._stamp(self.now - 5 * 3600)}Z\tdone\t/w\t/w\tslug\tdispatch_depth=1,parent_sid={SID},route_file={both},"
                       f"artifact_root={self.root},failure_class=pass\n")
        shown = ["✓ 맡긴 일 둘", "✓ 직접 한 일", "✓ 맡긴 일 하나", "✕ 다른 서버의 일", "✓ 등록부에도 있는 일"]
        G._launches.clear()                                                        # (rows are added in the order of their times)
        self.assertEqual(self.finished(), shown)
        with mock.patch.object(G, "_read_ended", side_effect=AssertionError), mock.patch.object(G, "_read_route", side_effect=AssertionError):
            self.assertEqual(self.finished(), shown)                               # nothing is read again
        self.direct(f"의도: 방금 한 일\n목표 글: {self.one}", self.now - 60)
        G._reads["own work", str(self.root), str(self.jobs)] = G._reads["own work", str(self.root), str(self.jobs)][0], 0
        self.assertEqual(self.finished(), ["✓ 방금 한 일", *shown])


WORDS = ("- (12-24 14:4x) 「창고 문이 저녁마다 다시 열려 있어. 왜 그런지부터 봐줘」\n"
         "- (12-24 14:5x) 「열쇠를 늘리지는 말고」 · 「한 번에  고쳐」\n\n  - 들여 쓴 줄과 **굵은 글**도 그대로")
WORDS_DOC = DOC.replace("- 「그만」\n", WORDS + "\n")


class OwnGoalTest(CardBase):
    """Another project's goal that work launched here only read is not this window's (12-29)."""

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.repo / "state")})
        env.start()
        self.addCleanup(env.stop)
        self.number("5f")
        self.mine = self.goal("GOAL-MINE.md", DOC.replace("감독)", "감독 [74])"))

    def number(self, tag):
        rows = [{"harness": "claude", "session_id": SID, "tag": tag, "first_seen": 1.0, "started_at": 1.0}]
        path = self.repo / "state/agent-fleet/tag-assignments.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"version": 1, "assignments": rows}), encoding="utf-8")

    def theirs(self, owner="62"):
        path = self.repo / "other/.agent_reports/inputs/GOAL-THEIRS.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(DOC.replace("감독)", f"감독 [{owner}])" if owner else "감독)"), encoding="utf-8")
        return path

    def shown(self):
        """The goal documents of the saved card and of the steward check."""
        saved = st.take_goal_lines(self.save(BODY))[1]
        check = SC.goal_lines([SID, "sid-origin"])
        return [[G.written_name(line) for line in lines] for lines in (saved, check)]

    def test_another_projects_goal_gives_way_to_this_projects_earlier_one(self):
        self.launch(f"목표 글: {self.theirs()}")
        self.assertEqual(self.shown(), [[], []])
        self.jobs.write_text("", encoding="utf-8")
        self.launch(f"목표 글: {self.mine}")                              # its number is not this window's (a hand-over)
        self.launch(f"목표 글: {self.theirs()}")
        self.assertEqual(self.shown(), [["GOAL-MINE.md"], ["GOAL-MINE.md"]])

    def test_another_projects_goal_stands_only_for_the_window_its_title_names(self):
        self.launch(f"목표 글: {self.theirs('5f')}")
        self.assertEqual(self.shown(), [["GOAL-THEIRS.md"], ["GOAL-THEIRS.md"]])
        (self.repo / "state/agent-fleet/tag-assignments.json").unlink()    # a number that cannot be known
        self.assertEqual(self.shown(), [[], []])
        self.theirs("")                                                   # and a title that names none
        self.number("5f")
        self.assertEqual(self.shown(), [[], []])

    def test_a_linked_artifact_folder_is_judged_by_where_it_leads(self):
        moved = self.repo / "moved"
        self.root.rename(moved)
        self.root.symlink_to(moved, target_is_directory=True)
        real = moved / self.mine.relative_to(self.root)
        for written in (self.mine, real):
            self.jobs.write_text("", encoding="utf-8")
            self.launch(f"목표 글: {written}")
            self.launch(f"목표 글: {self.theirs()}")
            self.assertEqual(self.shown(), [["GOAL-MINE.md"], ["GOAL-MINE.md"]], written)

    def test_a_carried_line_of_another_project_leaves_at_the_next_save(self):
        theirs = self.theirs()
        foreign = G.line(G.read_goal(theirs), str(self.root), korean())
        self.assertEqual(self.save(self.on_top(BODY, foreign)), BODY)
        own = self.on_top(BODY, self.expected(self.mine))
        self.assertEqual(self.save(own), own)
        whole = G.line(G.read_goal(self.mine), None, korean())             # a whole path inside the card's folder
        self.assertEqual(self.save(self.on_top(BODY, whole)), self.on_top(BODY, whole))
        self.theirs("5f")
        kept = self.on_top(BODY, G.line(G.read_goal(theirs), str(self.root), korean()))
        self.assertEqual(self.save(kept), kept)


class HandedOnWordsTest(CardBase):
    """A card handed on after a compaction carries the person's own words, read then and never stored."""

    HEAD, RECORD = "사용자 말씀 (원문 · 목표 글):", "사용자 말씀 (원문 · 이 세션의 말 기록에서 최근):"
    END = "(사용자 말씀 끝)"

    def setUp(self):
        super().setUp()
        env = mock.patch.dict(os.environ, {"XDG_STATE_HOME": str(self.repo / "state")})     # each test its own cards and record
        env.start()
        self.addCleanup(env.stop)
        for patch in (mock.patch("human_wait_state._ensure_producer"),       # no background refresh outlives a test
                      mock.patch.object(st, "_window_process", return_value=None),    # not the window these tests are run from
                      mock.patch.object(st, "_ago", return_value="방금")):   # two hand-overs may straddle a day's edge
            patch.start()
            self.addCleanup(patch.stop)
        self.now = st.now_epoch() + 86_400

    def sid(self, harness):
        return SID.replace("1111", {"claude": "2222", "codex": "3333", "opencode": "4444"}[harness], 1)

    def say(self, *prompts, harness="claude", sid=SID):
        """Prompts through the hook that keeps the record; a new session's first one opens its window."""
        for number, text in enumerate(prompts):
            st.run_hook(harness, "prompt", sid, cwd=str(self.repo), env={}, now=1_798_000_000.0 + 60 * number,
                        prompt_text=text, render_context=False)

    def open(self, harness, sid, source):
        self.now += 3_600
        st.run_hook(harness, "start", sid, source=source, cwd=str(self.repo), env={}, now=self.now, render_context=False)

    def timeline(self, harness="claude", sid=SID):
        from fleet import titles
        return [row for row in titles.read_timeline(sid, harness=harness) if row["kind"] == "prompt"]

    def hand_on(self, harness="claude", sid=SID):
        """What the compacted session is given, through the one hook function all three adapters run."""
        cwd = str(self.repo)
        self.now += 3_600
        st.run_hook(harness, "start", sid, source="compact", cwd=cwd, env={}, now=self.now, render_context=False)
        return st.run_hook(harness, "prompt", sid, cwd=cwd, env={}, now=self.now, startup_context={}, deferred=[])

    def stored(self, harness="claude", sid=SID):
        seat = st.session_seat(st.resolve_seat(harness, str(self.repo), env={}, sid=sid), harness, sid)
        return st.card_json_path(seat).read_text(encoding="utf-8") + st.card_text_path(seat).read_text(encoding="utf-8")

    def test_the_goal_documents_words_stand_right_under_its_line_on_every_harness(self):
        path = self.goal(text=WORDS_DOC)
        for harness in st.HARNESSES:
            with self.subTest(harness=harness):
                sid = self.sid(harness)
                self.launch(f"목표 글: {path}", sid=sid, harness=harness)
                self.say("말 기록에만 있는 말", harness=harness, sid=sid)
                self.save(BODY, harness, sid)
                got = self.hand_on(harness, sid)
                self.assertIn(f"## 원래 목표\n{self.expected(path)}\n{self.HEAD}\n{WORDS}\n{self.END}\n"
                              "- 하팅 백로그를 처리한다.\n", got)
                self.assertNotIn("말 기록에만 있는 말", got)
                self.assertNotIn("창고 문이", self.stored(harness, sid))      # pointed at, not copied
                printed = subprocess.run(                                     # and the command form of the same hook
                    [sys.executable, str(HERE / "session_tidy.py"), "hook", "--harness", harness, "--event", "prompt",
                     "--session-id", sid, "--cwd", str(self.repo)], stdin=subprocess.DEVNULL, text=True, capture_output=True,
                    timeout=20).stdout
                self.assertIn(f"{self.expected(path)}\n{self.HEAD}\n{WORDS}\n{self.END}\n- 하팅 백로그", printed)

    def test_the_words_are_read_when_the_card_is_handed_on(self):
        path = self.goal(text=WORDS_DOC)
        self.launch(f"목표 글: {path}")
        self.save(BODY)
        self.goal(text=WORDS_DOC.replace("한 번에  고쳐", "문틀까지 봐줘"))
        self.assertIn("「문틀까지 봐줘」", self.hand_on())

    def test_long_words_are_cut_from_the_end_with_the_documents_path_on_top_of_the_limit(self):
        long = "\n".join(f"- 「지어낸 긴 말씀 {n:03d} 번째 줄」" for n in range(120))
        path = self.goal(text=DOC.replace("- 「그만」\n", long + "\n"))
        self.launch(f"목표 글: {path}")
        self.save(full_card(8_190))
        got = self.hand_on()
        said = got.split(self.HEAD + "\n", 1)[1].split("\n…(사용자 말씀이 더 있음", 1)[0]
        self.assertTrue(long.startswith(said + "\n"))
        self.assertTrue(G.WORDS_BYTES - 60 < len(said.encode()) <= G.WORDS_BYTES, len(said.encode()))
        self.assertIn(said + "\n…(사용자 말씀이 더 있음 · 목표 글: research/topic/inputs/GOAL-SAY-1224.md)\n- 하팅", got)
        with mock.patch.object(st, "card_tool_lines", side_effect=lambda card: (st.take_goal_lines(card["body"])[0], [])):
            plain = self.hand_on()                                          # the writer's lines are cut as without the words
        self.assertLessEqual(len(plain.encode()), st.INJECTION_MAX_BYTES)
        tool = got[got.index("목표: "):got.index("- 하팅 백로그")]
        self.assertEqual(got.replace(tool, "", 1), plain)
        one = self.goal("GOAL-ONE-LINE.md", text=DOC.replace("- 「그만」\n", "가" * 3_000 + "\n"))
        lines = G.document_words(one, "x/GOAL-ONE-LINE.md", korean())
        self.assertEqual(lines[1:], ["가" * (G.WORDS_BYTES // 3), "…(사용자 말씀이 더 있음 · 목표 글: x/GOAL-ONE-LINE.md)"])

    def words(self, got):
        """The recorded words a card shows, without their dates."""
        if self.RECORD not in got:
            return []
        block = got.split(self.RECORD + "\n", 1)[1].split("\n" + self.END, 1)[0].splitlines()
        return [line.split(") 「", 1)[1].removesuffix("」") for line in block]

    def test_without_a_document_the_latest_words_the_person_typed_on_every_harness(self):
        prompts = ["창을 연 글", "첫 말", "둘째 말", "셋째 말", "진행해", "넷째 말\n둘째 줄", "다섯째 말",
                   '<pasted_content id="a1">\n붙여 넣은 글\n</pasted_content id="a1">',
                   '<pasted_content id="a2">\n붙인 글\n</pasted_content id="a2">\n그리고 이 말',
                   "<task-notification>\n<summary>끝난 일</summary>\n</task-notification>",
                   "Your claude.ai usage limit has reset. Continue the task you were working on.",
                   "Needs attention: rt-0000000000000000/execute attempt att-0 is stopped."]
        for harness in st.HARNESSES:
            with self.subTest(harness=harness):
                sid = self.sid(harness)
                self.say(*prompts, harness=harness, sid=sid)
                self.save(BODY, harness, sid)
                got = self.hand_on(harness, sid)
                self.assertIn(f"## 원래 목표\n{self.RECORD}\n- (", got)
                self.assertIn(f"\n{self.END}\n- 하팅 백로그를 처리한다.\n", got)
                self.assertEqual(self.words(got), ["셋째 말", "넷째 말 …", "다섯째 말"])
                self.assertNotIn("다섯째 말", self.stored(harness, sid))

    def test_a_launch_brief_is_not_the_persons_words_on_every_harness(self):
        brief = "인계 글을 읽고 이어받으세요: /tmp/x/HANDOVER.md — 앞 창의 후임입니다."
        for harness in st.HARNESSES:
            with self.subTest(harness=harness):
                sid = self.sid(harness)
                self.open(harness, sid, "startup")
                self.say(brief, harness=harness, sid=sid)
                self.save(BODY, harness, sid)
                self.assertNotIn("사용자 말씀", self.hand_on(harness, sid))
                self.say("사람이 친 말", harness=harness, sid=sid)
                self.assertEqual(self.words(self.hand_on(harness, sid)), ["사람이 친 말"])
                self.open(harness, sid, "resume")                           # a resume can carry a brief too
                self.say("이어 열며 준 지시문", "그다음 사람이 친 말", harness=harness, sid=sid)
                self.assertEqual(self.words(self.hand_on(harness, sid)), ["사람이 친 말", "그다음 사람이 친 말"])

    def test_the_first_prompt_after_a_clear_or_a_compaction_is_typed_in_the_window(self):
        for source in ("clear", "compact"):
            sid = self.sid("claude" if source == "clear" else "codex")
            self.open("claude", sid, "startup")
            self.open("claude", sid, source)
            self.say(f"{source} 뒤에 친 말", sid=sid)
            self.save(BODY, sid=sid)
            self.assertEqual(self.words(self.hand_on(sid=sid)), [f"{source} 뒤에 친 말"])

    def test_another_sessions_and_the_runtimes_lines_are_judged_on_the_whole_prompt(self):
        ref = "0123456789abcdef" * 2
        others = ["요청 rq-00aa11 닫힘: 확인 1 (받을 창이 끝남)\n\n— opencode wB:pDN",
                  f"담당입니다. 사용자 지시로 이 세션이 맡습니다.\n\n(peer-from: claude [62] ; ref={ref})",
                  f"[요청 rq-00aa11] [74] → [wB:pE1] │ 자리 인계 │ 본문 7줄\n\n(peer-from: claude [74] ; ref={ref})",
                  "[알람, 11:00] [9e] 10:30 지시: 점검을 이어 돌린다", "[d7] 급한 일 인계입니다",
                  "/hearting-claude:session-tidy", "/compact"]
        self.say("창을 연 글", "[d7]는 닫아", "[Image #1] 이 그림처럼", *others)
        self.save(BODY)
        self.assertEqual(self.words(self.hand_on()), ["[d7]는 닫아", "[Image #1] 이 그림처럼"])
        said = {row["text"]: row["said"] for row in self.timeline() if row["text"]}
        self.assertEqual([text for text, own in said.items() if own], ["[d7]는 닫아", "[Image #1] 이 그림처럼"])
        self.assertEqual(len(said), len(others) + 3)                        # Fleet's record keeps every row

    def test_an_answer_typed_to_a_secret_question_is_said_nowhere(self):
        """12-27: such words match no secret's form, so the question alone says it, closed before the record is written or not."""
        import human_wait_state as state
        from fleet.explorer import timeline

        def ask(harness, sid, text, **more):
            seat = st.session_seat(st.resolve_seat(harness, str(self.repo), env={}, sid=sid), harness, sid)
            return state.register_message(harness, sid, seat, text, sequence=st.read_json(st._prompt_seq_path(seat))["seq"], **more)

        for harness in st.HARNESSES:
            with self.subTest(harness=harness):
                sid = self.sid(harness)
                self.say("창을 연 글", "사람이 친 말", harness=harness, sid=sid)
                self.assertIsNotNone(ask(harness, sid, "보여도 되는 물음?"))
                self.say("보라빛 산", harness=harness, sid=sid)
                self.assertIsNotNone(ask(harness, sid, "숨길 물음?", secret=True))
                self.say("보라빛 바다\n둘째 줄", harness=harness, sid=sid)
                self.assertEqual({row["lifecycle"] for row in state.message_questions(harness, sid)[0].values()}, {"answered"})
                self.assertIsNotNone(ask(harness, sid, "또 숨길 물음?", secret=True))
                with mock.patch.object(state, "close_signal", return_value=False):          # the record comes before the close
                    self.say("보라빛 하늘", harness=harness, sid=sid)
                self.assertIsNotNone(ask(harness, sid, "고르며 숨길 물음?", secret=True, choices=("하나", "둘")))
                with mock.patch.object(state, "message_questions", return_value=({}, "unreadable")):    # it may be an answer
                    self.say("모르는 말", harness=harness, sid=sid)
                self.assertCountEqual([row["text"] for row in timeline.said(harness, sid, most=20, whole=True)], ["보라빛 산", "사람이 친 말"])
                self.save(BODY, harness, sid)
                self.assertEqual(self.words(self.hand_on(harness, sid)), ["사람이 친 말", "보라빛 산"])

    def test_a_delivery_its_record_does_not_prove_is_not_the_persons_words(self):
        mark = "HEARTING_RECEIPT_V1 delivery-" + "a" * 64 + " " + "b" * 64
        for harness in st.HARNESSES:
            with self.subTest(harness=harness):
                sid = self.sid(harness)
                self.say("창을 연 글", "사람이 친 말", f"compute run: 실행 x1 · 종료 코드 1\n{mark}",
                         "작업이 끊겼습니다: 하던 일을 이어 가세요. " + "가" * 900 + f"\n{mark}",
                         "결과가 도착했습니다.\n\n(runtime-from: Hearting runtime ; ref=" + "c" * 32 + ")", harness=harness, sid=sid)
                self.save(BODY, harness, sid)
                self.assertEqual(self.words(self.hand_on(harness, sid)), ["사람이 친 말"])

    def test_a_row_without_a_verdict_counts_only_when_it_is_surely_the_persons(self):
        from fleet import titles
        old = [(1, "인계 글을 읽고 이어받으세요: x.md", 1), (2, "사람이 친 옛말", 1), (3, "여러 줄의 첫 줄", 3),
               (4, "[d7] 급한 일 인계입니다", 1), (5, "요청 rq-00aa11 만료: 답이 없음", 1), (6, "[요청 rq-00aa11] 할 일", 1),
               (7, "[알람, 11:00] 점검", 1), (8, "잘린 말" + "가" * 380 + "…", 1), (9, "/plugin:tidy now", 1),
               (None, "차례를 모르는 말", 1)]
        for seq, text, lines in old:
            titles.append_timeline(SID, {"kind": "prompt", "at": 1_798_000_000.0, "text": text, "lines": lines,
                                         "paste": False, **({"seq": seq} if seq else {})})
        self.save(BODY)
        self.assertEqual(self.words(self.hand_on()), ["사람이 친 옛말"])

    def test_a_document_without_words_gives_its_line_and_the_record(self):
        path = self.goal(text=DOC.replace("## 사용자 말씀 (원문)\n- 「그만」\n", ""))
        self.launch(f"목표 글: {path}")
        self.say("창을 연 글", "사람이 친 말")
        self.save(BODY)
        got = self.hand_on()
        self.assertIn(f"{self.expected(path)}\n{self.RECORD}\n- (", got)
        self.assertEqual(self.words(got), ["사람이 친 말"])

    def test_a_document_the_card_does_not_name_yet_and_one_the_writer_named(self):
        path = self.goal(text=WORDS_DOC)
        self.save(BODY)                                                     # saved before the first launch
        self.launch(f"목표 글: {path}")
        self.assertIn(f"## 원래 목표\n{self.expected(path)}\n{self.HEAD}\n{WORDS}\n", self.hand_on())
        named = BODY.replace("- 하팅", "- 목표 글 `research/topic/inputs/GOAL-SAY-1224.md` — 하팅")
        self.save(named)
        self.assertIn(f"## 원래 목표\n{self.HEAD}\n{WORDS}\n{self.END}\n- 목표 글 `research", self.hand_on())

    def test_words_a_writer_copied_are_not_stored_or_shown_twice(self):
        path = self.goal(text=WORDS_DOC)
        self.launch(f"목표 글: {path}")
        self.save(BODY)
        got = self.hand_on()
        copied = got[got.index("## 원래 목표"):got.index("1. 시험") + len("1. 시험")]
        self.assertIn("창고 문이", copied)
        self.assertEqual(self.save(copied), self.on_top(BODY, self.expected(path)))
        open_only = self.on_top(BODY, self.HEAD, "- 「끝줄 없이 옮긴 줄」")
        self.assertEqual(G.drop_words(open_only), open_only)                # an unfinished copy is the writer's text
        whole = f"{self.RECORD}\n- 말\n{self.END}"
        for between in ("## 진행 중\n- 중간 작업 줄", "진행 중: 중간 작업 줄"):   # and never reaches the end of a later one
            text = f"## 원래 목표\n{self.HEAD}\n- 말\n{between}\n"
            self.assertEqual(G.drop_words(text + whole + "\n- 끝 줄"), text + "- 끝 줄")
        english = G.document_words(path, "x/GOAL-SAY-1224.md", WI._ui_text().translator("en"))
        self.assertEqual(G.drop_words("앞\n" + "\n".join(english) + "\n뒤"), "앞\n뒤")

    def test_a_card_without_the_field_shows_the_words_above_it_and_no_words_change_nothing(self):
        self.save("그냥 적은 카드")
        with mock.patch.object(st, "card_tool_lines", side_effect=lambda card: (card["body"], [])):
            plain = self.hand_on()
        self.assertEqual(self.hand_on(), plain)                             # nobody said anything, nothing is shown
        self.say("사람이 친 말")
        got = self.hand_on()
        self.assertRegex(got, r"\n사용자 말씀 \(원문 · 이 세션[^\n]+\n- \([^\n]+「사람이 친 말」\n\(사용자 말씀 끝\)\n그냥 적은 카드\n")


if __name__ == "__main__":
    unittest.main()
