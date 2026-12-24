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

    def launch(self, request, sid=SID, depth="1", harness="claude", root=None):
        route = self.route(request)
        path = self.root / ".runtime/routes" / (route["route_id"] + ".json")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(route, ensure_ascii=False), encoding="utf-8")
        meta = (f"capability=x,dispatch_depth={depth},harness={harness},parent_sid={sid},"
                f"route_file={path},route_id={route['route_id']},artifact_root={root or self.root},attempt_id=att-{self.routes}")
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


class SavedCardTest(Base):
    def card(self, body, harness="claude", sid=SID):
        cwd = str(self.repo)
        seat = st.session_seat(st.resolve_seat(harness, cwd, env={}, sid=sid), harness, sid)
        return st.write_session_card(seat, harness, sid, body, cwd=cwd)

    def save(self, body, harness="claude", sid=SID):
        return self.card(body, harness, sid)["body"]

    def expected(self, path):
        return G.line(G.read_goal(path), str(self.root), korean())

    def on_top(self, body, *lines):
        return body.replace("## 원래 목표\n", "## 원래 목표\n" + "".join(line + "\n" for line in lines), 1)

    def test_the_latest_line_goes_first_in_the_original_goal_field_only(self):
        older, path = self.goal("GOAL-OLDER.md"), self.goal()
        for harness in ("claude", "codex", "opencode"):
            sid = SID.replace("1111", {"claude": "2222", "codex": "3333", "opencode": "4444"}[harness], 1)
            self.launch(f"목표 글: {older}", sid=sid, harness=harness)
            self.launch(f"목표 글: {path}", sid=sid, harness=harness)
            body = self.save(BODY, harness, sid)
            self.assertEqual(body, self.on_top(BODY, self.expected(path)), harness)
            self.assertEqual(self.save(body, harness, sid), body)              # saved again: not twice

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
        self.assertEqual(self.save(earlier), self.on_top(BODY, self.expected(three)))
        self.goal("GOAL-C.md", text=DOC.replace(END, "새 끝 문장."), day=(2026, 12, 30))
        renewed = self.save(self.on_top(BODY, self.expected(one)))
        self.assertEqual(renewed, self.on_top(BODY, self.expected(three)))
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
        for size in (900, 8_190):                                  # a card that fits the injection, a full one
            written = BODY if size == 900 else full_card(size)
            stored = self.save(written)
            without = st.take_goal_lines(stored)[0]
            self.assertEqual(without, written)
            for notice in (False, True):
                for memory in (False, True):
                    case = (size, notice, memory)
                    main, room = self.injected(without, notice, memory)    # no tool line: main's own text
                    got, got_room = self.injected(stored, notice, memory)
                    self.assertEqual(got_room, room, case)                 # the experiment names lose none
                    self.assertIn(line, got.split("\n"), case)
                    self.assertEqual(got.replace(line + "\n", "", 1), main, case)
                    self.assertEqual(len(got.encode()), len(main.encode()) + len((line + "\n").encode()), case)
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
        cached = {}
        for label, body in (("main", st.take_goal_lines(stored)[0]), ("got", stored)):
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
        self.assertGreater(len(cached["main"].encode()), 2 * st.INJECTION_MAX_BYTES - 4)   # it was cut there
        self.assertEqual(cached["got"].replace(line + "\n", ""), cached["main"])

    def test_a_field_edit_keeps_every_other_byte(self):
        text = "머리말\n\n```\n## 원래 목표\n```\n## 원래 목표\n값\n\n## 지금 상황\n\n  들여쓰기"
        edited = cards.edit_field(text, "original_goal", lambda lines: lines[:1] + ["새 줄"] + lines[1:])
        self.assertEqual(edited, text.replace("## 원래 목표\n값", "## 원래 목표\n새 줄\n값"))


class PanelGoalsTest(Base):
    """The work tab's headings: which goal each thing the window does stands under (12-24)."""

    OTHER = "22222222-aaaa-4bbb-8ccc-000000000002"

    def setUp(self):
        super().setUp()
        for held in (G._launches, G._route_goals, G._goal_reads, G._complete, G._real_roots):
            held.clear()
        self.one = self.goal("GOAL-ONE.md", DOC.replace("감독)", "감독 [74])"))
        self.two = self.goal("GOAL-TWO.md", "# 목표 — 기억이 닿게 (2026-12-23 정함, 백로그 감독 [cf])\n\n## 사용자 말씀(12-23, 원문)\n- 말씀 없이 적음\n")
        self.now = __import__("datetime").datetime.fromisoformat("2026-12-24T01:00:00+00:00").timestamp()

    def panel(self, *routes, **more):
        return {"routes": [{"id": route["route_id"], "kind": "working", "state": "working"} for route in routes], **more}

    def read(self, panel, **more):
        return G.panel_goals("claude", SID, str(self.root), panel, now=more.pop("now", self.now), **more)

    def names(self, goals, side):
        return [Path(goal["path"]).name for goal in goals[side]]

    def test_the_task_s_own_words_come_first(self):
        named, bare, other = self.launch(f"목표 글: {self.one}"), self.launch("이름 없음"), self.launch(f"목표 글: {self.two}")
        panel = self.panel(named, bare, other, shells=[{"name": "make", "command": f"cat {self.two}", "state": "running"}, {"name": "ls"}],
                           scheduled=[{"name": "later", "source": "GOAL-ONE.md"}],
                           directions=[{"id": named["route_id"], "kind": "direction"}, {"id": "talk", "kind": "talk"}])
        goals = self.read(panel, said=f"목표: {self.two}")
        ids = {Path(goal["path"]).name: goal["id"] for goal in goals["mine"]}
        self.assertEqual(set(ids), {"GOAL-ONE.md", "GOAL-TWO.md"})
        one, two = ids["GOAL-ONE.md"], ids["GOAL-TWO.md"]
        self.assertEqual([row.get("goal") for row in panel["routes"]], [one, None, two])     # two goals: the one that names none is not guessed
        self.assertEqual([row.get("goal") for row in panel["shells"]], [two, None])
        self.assertEqual([row.get("goal") for row in panel["scheduled"]], [None])
        self.assertEqual([row.get("goal") for row in panel["directions"]], [one, two])

    def test_a_window_s_one_goal_takes_what_names_none(self):
        self.launch(f"목표 글: {self.one}")
        panel = self.panel(self.launch("이름 없음"), shells=[{"name": "ls", "state": "running"}], scheduled=[{"name": "later"}], directions=[])
        goals = self.read(panel)
        self.assertEqual((self.names(goals, "mine"), goals["others"]), (["GOAL-ONE.md"], []))
        self.assertEqual({row["goal"] for row in [*panel["routes"], *panel["shells"], *panel["scheduled"]]}, {goals["mine"][0]["id"]})

    def test_a_received_request_s_goal_is_the_window_s_and_a_week_ends_it(self):
        day = 86400
        for used, there in ((self.now - 6 * day, True), (self.now - 8 * day, False)):
            goals = self.read(self.panel(), requests=[(used, f"목표 글: {self.one}")])
            self.assertEqual(bool(goals), there)
        self.launch(f"목표 글: {self.two}", sid=self.OTHER)
        self.assertEqual(self.names(self.read(self.panel()), "others"), ["GOAL-TWO.md"])
        self.assertIsNone(self.read(self.panel(), now=self.now + 8 * day))

    def test_other_windows_of_the_same_root_and_what_runs_there(self):
        running = self.launch(f"목표 글: {self.two}", sid=self.OTHER)
        self.launch(f"목표 글: {self.two}", sid=self.OTHER)
        self.launch(f"목표 글: {self.one}", sid=self.OTHER, root=self.repo / "elsewhere")
        goals = self.read(self.panel(), others={running["route_id"]}, tag_of=lambda h, sid: {"s-74": "74"}.get(sid), sessions=[("claude", "s-74")])
        self.assertEqual((goals["mine"], self.names(goals, "others"), goals["others"][0]["run"]), ([], ["GOAL-TWO.md"], 1))
        self.assertEqual(goals["others"][0]["own"], {"tag": "cf", "key": "hb_other"})
        # A goal this window holds too is a heading here, not a row among the others'.
        self.launch(f"목표 글: {self.two}")
        again = self.read(self.panel())
        self.assertEqual((self.names(again, "mine"), again["others"]), (["GOAL-TWO.md"], []))

    def test_the_heading_s_values(self):
        self.launch(f"목표 글: {self.one}")
        heading = self.read(self.panel(), tag_of=lambda h, sid: "74", sessions=[("claude", SID)])["mine"][0]
        self.assertEqual({key: heading[key] for key in ("end", "said", "own")},
                         {"end": END, "said": "그만", "own": {"tag": "74", "key": "hb_claude", "me": True}})
        self.assertEqual((G.read_goal(self.two)["said"], G.read_goal(self.two)["owner"]), ("말씀 없이 적음", "cf"))
        nested = self.goal("GOAL-N.md", "# Goal: x\n\n## The person's words\n- (12-24) 「안에 「또」 있음」 · 「둘째」\n")
        self.assertEqual((G.read_goal(nested)["said"], G.read_goal(nested)["owner"]), ("안에 「또」 있음", ""))

    def test_a_goal_document_that_is_gone_is_no_goal(self):
        self.launch(f"목표 글: {self.one}")
        panel = self.panel(self.launch("이름 없음"))
        self.assertTrue(self.read(panel))
        self.one.unlink()
        self.assertIsNone(self.read(self.panel(self.launch("이름 없음"))))

    def test_what_did_not_change_is_not_read_again(self):
        route = self.launch(f"목표 글: {self.one}")
        for number in range(40):
            self.launch("이름 없음", sid=self.OTHER)
        with mock.patch.object(G, "_CHUNK", 2048), mock.patch.object(G, "_TAIL", 512):
            self.read(self.panel(route))
            opened, real = [], open
            def watched(path, *args, **kwargs):
                opened.append(Path(str(path)).name)
                return real(path, *args, **kwargs)
            with mock.patch("builtins.open", watched):
                self.read(self.panel(route))
                self.assertEqual(opened, [])
                new = self.launch(f"목표 글: {self.two}")
                opened.clear()
                goals = self.read(self.panel(route, new))
                self.assertEqual(sorted(opened), sorted(["jobs.log", new["route_id"] + ".json", "GOAL-TWO.md"]))
                self.assertEqual(len(goals["mine"]), 2)
        # A changed document is read again.
        self.one.write_text(DOC.replace(END, "새 끝의 모습"), encoding="utf-8")
        self.assertIn("새 끝의 모습 둘째 문장.", [goal["end"] for goal in self.read(self.panel(route))["mine"]])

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

    def test_the_panel_hands_over_what_it_read(self):
        """The projection's own values: the open requests' text it holds, what runs in other windows, this folder's artifact root."""
        import session_shell
        session_shell.registry_root()
        running = self.launch(f"목표 글: {self.two}", sid=self.OTHER)
        view = {"route_panels": {"claude\0" + SID: [{"id": "rt-x", "marker": "working"}],
                                 "claude\0" + self.OTHER: [{"id": running["route_id"], "marker": "working"}, {"id": "rt-y", "marker": "done"}]},
                "session_doers": {"claude\0" + self.OTHER: {}}}
        def request(side, body, ref="tr-1"):
            return {"side": side, "body": body, "record": {"updated": time.time(), "revisions": [{"state": "current", "transfer_ref": ref}]}}
        text, panel = f"목표 글: {self.one}", {"routes": [], "shells": [{"name": "ls", "state": "running"}], "directions": []}
        def read(*requests):
            return session_shell._panel_goals("claude", SID, panel, view, str(self.repo), requests)
        with mock.patch.object(G.time, "time", return_value=self.now), mock.patch.object(session_shell, "_REQUEST_BODIES", {"tr-held": text}):
            goals = read(request("in", text), request("out", f"목표 글: {self.two}"))
            self.assertEqual((self.names(goals, "mine"), self.names(goals, "others"), goals["others"][0]["run"]), (["GOAL-ONE.md"], ["GOAL-TWO.md"], 1))
            self.assertEqual(panel["shells"][0]["goal"], goals["mine"][0]["id"])
            self.assertEqual(self.names(read(request("in", "", "tr-held")), "mine"), ["GOAL-ONE.md"])     # closed, its text still held
            self.assertEqual(self.names(read(request("in", "", "tr-gone")), "mine"), [])                  # closed: not read for the panel
        with mock.patch.object(G, "panel_goals", side_effect=RuntimeError):
            self.assertIsNone(read())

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


if __name__ == "__main__":
    unittest.main()
