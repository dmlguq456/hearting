#!/usr/bin/env python3
"""The goal document's one line: read from the path a task writes, shown on the launch card,
the steward check and the saved card, and nothing at all without such a document."""
from __future__ import annotations
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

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

    def launch(self, request, sid=SID, depth="1", harness="claude"):
        route = self.route(request)
        path = self.root / ".runtime/routes" / (route["route_id"] + ".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(route, ensure_ascii=False), encoding="utf-8")
        meta = (f"capability=x,dispatch_depth={depth},harness={harness},parent_sid={sid},"
                f"route_file={path},route_id={route['route_id']},attempt_id=att-{self.routes}")
        with self.jobs.open("a", encoding="utf-8") as handle:
            handle.write(f"2026-12-24T00:00:{self.routes:02d}Z\topen\t/w\t/w\tslug-{self.routes}\t{meta}\n")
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


class StewardCheckTest(Base):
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

    def check(self, harness="claude"):
        import peer_obligations
        store = peer_obligations.ObligationStore(Path(tempfile.mkdtemp(dir=self.repo)))   # each check is a first one
        out = io.StringIO()
        with mock.patch.object(SC, "_store", return_value=store):
            self.assertEqual(SC.cmd_check(harness, SID, now=1_000_000.0, out=out), 0)
        return out.getvalue().splitlines()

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


BODY = ("## 원래 목표\n- 하팅 백로그를 처리한다.\n\n## 지금 상황\n- 고치는 중\n\n"
        "## 다음 행동\n1. 시험")


class SavedCardTest(Base):
    def save(self, body, harness="claude", sid=SID):
        cwd = str(self.repo)
        seat = st.session_seat(st.resolve_seat(harness, cwd, env={}, sid=sid), harness, sid)
        return st.write_session_card(seat, harness, sid, body, cwd=cwd)["body"]

    def expected(self, path):
        return G.line(G.read_goal(path), str(self.root), korean())

    def test_the_line_goes_first_in_the_original_goal_field_only(self):
        path = self.goal()
        for harness in ("claude", "codex", "opencode"):
            sid = SID.replace("1111", {"claude": "2222", "codex": "3333", "opencode": "4444"}[harness], 1)
            self.launch(f"목표 글: {path}", sid=sid, harness=harness)
            body = self.save(BODY, harness, sid)
            self.assertEqual(body, BODY.replace("## 원래 목표\n", f"## 원래 목표\n{self.expected(path)}\n"), harness)
            self.assertEqual(self.save(body, harness, sid), body)              # saved again: not twice

    def test_an_inline_value_moves_under_the_line(self):
        path = self.goal()
        self.launch(f"목표 글: {path}")
        body = self.save("**원래 목표**: 백로그 처리\n지금 상황: 중")
        self.assertEqual(body, f"**원래 목표**:\n{self.expected(path)}\n백로그 처리\n지금 상황: 중")

    def test_a_path_the_writer_put_there_is_left_and_the_tools_own_line_is_renewed(self):
        path = self.goal()
        self.launch(f"목표 글: {path}")
        written = BODY.replace("- 하팅", f"- 목표 글 `{path}` — 하팅")
        self.assertEqual(self.save(written), written)
        first = self.save(BODY)
        self.goal(text=DOC.replace(END, "새 끝 문장."), day=(2026, 12, 30))
        renewed = self.save(first)
        self.assertEqual(renewed, BODY.replace("## 원래 목표\n", f"## 원래 목표\n{self.expected(path)}\n"))
        self.assertIn("목표 글 12-30 고침", renewed)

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

    def test_a_field_edit_keeps_every_other_byte(self):
        text = "머리말\n\n```\n## 원래 목표\n```\n## 원래 목표\n값\n\n## 지금 상황\n\n  들여쓰기\n"
        edited = cards.edit_field(text, "original_goal", lambda value: ["새 줄", *value])
        self.assertEqual(edited, text.rstrip("\n").replace("## 원래 목표\n값", "## 원래 목표\n새 줄\n값"))


if __name__ == "__main__":
    unittest.main()
