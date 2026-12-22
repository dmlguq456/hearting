"""12-22: what closed is read again in the MESSAGES popup (the person: "토론이 패널에서 닫혀있으면 내가 볼길이 없는데", then the picked sketch).

1. under the list one line, folded: `▸ 지난 것 6 · 최근 7일 · 토론 2 ───`; nothing past, no line;
2. unfolded, one row each, newest first: the mark, the other session's number, the title, how it ended and when (today the time, before that
   the day); a discussion's conclusion on a second row, and none is made up for one that ended without;
3. one opened reads as it did in the list above: a discussion by time with its conclusion, dissent and evidence, a request with its answers and
   its body; sent and received alike;
4. what still stands above (15 minutes) is not repeated below, and comes below once it has left; seven days, then no more;
5. it is read only as the person gets there: how many at the opening, thirty lines at a time once unfolded, one's content once opened; a drawing
   and a projection read nothing;
6. another process for the same session reads the same (nothing of it is the window's own);
7. at 60 and 80 cells no row passes the popup's inside.

The records are real files read by the backend's own `popup` step; the popup, its list and its keys are the host's own functions (as
``session_shell_requests_list_1222.test.py`` cuts them), its held backend answering with what the backend answered.
"""
import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [
        sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"),
        "--direct-run", sys.executable, *sys.orig_argv[1:],
    ])

import importlib.util
import json
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SHELL = ROOT / "utilities/session-shell"
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "utilities")]

import peer_request  # noqa: E402
import session_shell  # noqa: E402
from fleet import session_panel  # noqa: E402
from fleet.config import ui_text  # noqa: E402

peer_message = session_shell._peer_message()
_spec = importlib.util.spec_from_file_location("_past_1222_list", ROOT / "utilities/session_shell_requests_list_1222.test.py")
listed = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(listed)

NOW = time.mktime((2026, 12, 22, 16, 10, 0, 0, 0, -1))
MINUTE, DAY = 60, 86400
ME = {"harness": "claude", "session_id": "s-me", "name": "화면 묶음"}
WHO = {"cf": ("claude", "백로그 감독"), "74": ("claude", "셸 작업 현황"), "c2": ("codex", "코드 묶음"), "9e": ("claude", "견주기"), "5f": ("claude", "기억 묶음")}
TAGS = {"s-me": "[83]", **{"s-" + tag: "[%s]" % tag for tag in WHO}}
WORDS = [*listed.WORDS, "requests_past", "requests_past_days", "requests_past_talks", "popup_unread", "request_row_concluded"]


def day(month_day, clock="12:00"):
    month, date = map(int, month_day.split("-"))
    hour, minute = map(int, clock.split(":"))
    return time.mktime((2026, month, date, hour, minute, 0, 0, 0, -1))


def end(tag):
    return ME if tag == "me" else {"harness": WHO[tag][0], "session_id": "s-" + tag, "name": WHO[tag][1]}


def record(rid, sender, receiver, state, at, *, title, reports=(), talk=False, began=None, cancel=None, followups=(), pair=None, parent=None):
    """One request's record as its file holds it. ``reports``: ``(kind, at, result, remaining, artifact)``."""
    began = began or at - 30 * MINUTE
    kept = [{"n": n + 1, "revision": 1, "kind": kind, "result": result, "remaining": remaining, "artifact": artifact, "reporter": None,
             "transfer_ref": "tr-%s-r%d" % (rid, n + 1), "at": when, "elapsed": 0, "late": False}
            for n, (kind, when, result, remaining, artifact) in enumerate(reports)]
    return {"schema": peer_request.SCHEMA, "id": rid, "title": title, "created": began, "updated": at, "requester": end(sender),
            "recipient": end(receiver), "address": "", "state": state, "reports": kept, "sending": [],
            "revisions": [{"n": 1, "label": "", "transfer_ref": "tr-" + rid, "created": began, "state": "current", "followups": ["tr-%s-f" % rid for _ in followups]}],
            "events": [{"event": "opened", "at": began, "revision": 1}, *({"event": "followup", "at": when, "revision": 1} for when in followups)],
            "cancel": None if cancel is None else {"at": at, "reason": "", "notice_ref": "tr-%s-c" % rid, **cancel},
            **({"discussion_deadline": began + 30 * MINUTE} if talk else {}), **({"discussion_pair": pair} if pair else {}),
            **({"discussion_parent": parent} if parent else {})}


def sketch():
    """The picked sketch's six: two discussions and four requests, sent and received."""
    return [
        record("rq-00000b", "me", "cf", "final", day("12-22", "15:27"), title="PR #2597 출판 요청 — 판정 병합 가능",
               reports=[("final", day("12-22", "15:27"), "PR #2597 출판을 [74]에게 요청으로 넘김", "", "")]),
        record("rq-31d0aa", "me", "c2", "final", day("12-22", "14:35"), title="패널 기록을 서버가 바뀌어도 볼 수 있게 할까", talk=True, began=day("12-22", "14:09"),
               followups=[day("12-22", "14:21")], reports=[
                   ("partial", day("12-22", "14:16"), "두 벌이 어긋날 수 있으니 결론만 남기자", "", ""),
                   ("final", day("12-22", "14:35"), "결론만 산출물 폴더에 남기고 과정은 서버 기록에서 읽는다", "없음", "")]),
        record("rq-00000c", "74", "me", "final", day("12-22", "14:02"), title="패널: NOW와 탭 줄 사이 한 칸 간격",
               reports=[("final", day("12-22", "14:02"), "PR #2582에 넣음", "", "")]),
        record("rq-000077", "9e", "me", "final", day("12-20", "11:00"), title="작업자를 창으로 띄울지 견주기", talk=True,
               reports=[("final", day("12-20", "11:00"), "기본은 지금대로 두고, 이어 말할 일만 창으로", "", "")]),
        record("rq-00000e", "cf", "me", "final", day("12-19"), title="백로그 닫는 기준 확인", reports=[("final", day("12-19"), "확인함", "", "")]),
        record("rq-00000f", "me", "5f", "final", day("12-18"), title="기억 내보내기 결과 알림", reports=[("final", day("12-18"), "되돌림 끝", "", "")])]


BODIES = {"rq-00000c": "[74] 감독입니다.\n\n- NOW와 탭 줄 사이에 한 칸 간격을 둡니다.\n\n| 자리 | 칸 |\n| --- | --- |\n| 탭 줄 | 1 |\n\n끝 문장입니다.",
          "rq-31d0aa": "기록을 산출물 폴더에도 한 벌 남길지 정하자."}


class World(unittest.TestCase):
    """The records on disk, and what the backend answers to each of the popup's asks."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.reads = {"records": [], "deliveries": [], "bodies": []}
        self.now = NOW
        load = peer_request.load

        def note(name, answer):
            def call(ref):
                self.reads[name].append(ref)
                return answer(ref)
            return call
        for patch in (mock.patch.dict(os.environ, {"AGENT_PEER_LEDGER_ROOT": folder.name, "FLEET_NOW_LANG": "ko"}),
                      mock.patch("time.time", lambda: self.now),
                      mock.patch("fleet.session_tags.assigned_tags", lambda: lambda harness, sid: TAGS.get(sid)),
                      mock.patch("human_wait_state.cached_view", lambda **_kw: None),
                      mock.patch.object(peer_request, "load", note("records", load)),
                      mock.patch.object(peer_message, "_read_pending", note("deliveries", lambda ref: {"state": "received"})),
                      mock.patch.object(peer_message, "_pending_path", lambda ref: Path(folder.name) / ref),
                      mock.patch.object(peer_message, "read_peer_payload", note("bodies", lambda ref: {"body": BODIES.get(ref[3:], "글 " + ref)}))):
            patch.start()
            self.addCleanup(patch.stop)
        session_shell._REQUEST_BODIES.clear()

    def write(self, records):
        where = peer_request.requests_dir(create=True)
        for item in records:
            peer_request._atomic_write(where / (item["id"] + ".json"), item)

    def ask(self, part, *ids, sid="s-me", columns=72):
        for kept in self.reads.values():
            kept.clear()
        return session_shell._panel_popup({"harness": "claude", "sid": sid, "native_pid": None, "native_start": None},
                                          {"kind": "past", "part": part, "columns": columns, **({"ids": list(ids)} if ids else {})})

    def panel(self, **extra):
        """The panel's own values of these records now, as `panel_projection` makes them."""
        tag_of = lambda harness, sid: TAGS.get(sid)  # noqa: E731
        views, _watched = session_shell._request_views("claude", "s-me", self.now)
        rows = session_panel.request_rows(views, self.now, tag_of)
        talks = session_panel.discussion_rows(views, self.now, tag_of, own=("claude", "s-me"))
        labels = {name: ui_text("fleet.output.unreadable" if name == "popup_unread" else "fleet.session_panel." + name) for name in WORDS}
        return {"styles": listed.box.STYLES, "colors": 256, "tag": "[83]", "labels": {**labels, "requests_past_more": ui_text("fleet.board.more")},
                "requests": rows, "discussions": talks, "messages": [], "requests_past": session_shell._past_sign(views, rows, talks), **extra}

    def answers(self, columns=72):
        """Every answer the backend can give the popup of these records."""
        items = self.ask("count")["items"]
        ids = [item.get("of", item["id"]) for item in items]
        lines = [line for i in range(0, len(ids), 30) for line in self.ask("rows", *ids[i:i + 30])["rows"]]
        return {"count": {"ok": True, "items": items}, "lines": {i: line for i, line in zip(ids, lines)},
                "details": {i: self.ask("detail", i, columns=columns) for i in ids[:40]}}

    def play(self, scenario, *, panels=None, answers=None):
        """The host's popup over these answers; a scenario's `await come()` lets the asked answers arrive."""
        source = listed.HARNESS.replace("SCENARIO\nprocess.stdout.write(JSON.stringify(out));", PLAY + "(async()=>{SCENARIO\nprocess.stdout.write(JSON.stringify(out));})();")
        source = source.replace("popupMouse,panelAction}", "popupMouse,panelAction,askPast:()=>askPast(table)}")
        self.assertIn("(async", source)
        done = subprocess.run(["node", "-e", source.replace("SCENARIO", scenario), str(SHELL)], text=True, capture_output=True, timeout=120,
                              input=json.dumps({"model": (panels or [self.panel()])[0], "panels": panels or [], "answers": answers or self.answers()}))
        self.assertEqual(done.returncode, 0, done.stderr[-3000:])
        return json.loads(done.stdout)


PLAY = r"""
const asks=[],arrive=[];
function past(options={}){
  const p=host(options);
  p.c.heldRead=(kind,ask)=>new Promise(resolve=>{asks.push([ask.part,...(ask.ids||[])]);arrive.push(()=>{const a=input.answers;
    resolve(p.broken?null:ask.part==='count'?a.count:ask.part==='rows'?{ok:true,rows:ask.ids.map(i=>a.lines[i]).filter(Boolean)}:a.details[ask.ids[0]]);});});
  p.come=async()=>{while(arrive.length){arrive.splice(0).forEach(f=>f());await new Promise(r=>setImmediate(r));}return p.inside();};
  p.project=panel=>{p.c.panelModel={...panel};p.api.askPast();return p.inside();};
  return p;
}
"""


class Backend(World):
    def test_1_the_three_reads(self):
        self.write(sketch())
        count = self.ask("count")
        self.assertEqual([(item["id"], item.get("talk", False)) for item in count["items"]], [
            ("rq-00000b", False), ("rq-31d0aa", True), ("rq-00000c", False), ("rq-000077", True), ("rq-00000e", False), ("rq-00000f", False)])
        self.assertEqual((self.reads["deliveries"], self.reads["bodies"]), ([], []))
        rows = self.ask("rows", "rq-31d0aa", "rq-00000c")["rows"]
        self.assertEqual(sorted(self.reads["records"]), ["rq-00000c", "rq-31d0aa"])
        self.assertEqual((self.reads["deliveries"], self.reads["bodies"]), ([], []))
        talk, request = rows
        self.assertEqual({key: talk[key] for key in ("title", "who", "state", "when", "said")}, {
            "title": "패널 기록을 서버가 바뀌어도 볼 수 있게 할까", "who": [{"tag": "c2", "key": "hb_codex"}], "state": "결론 남", "when": "14:35",
            "said": "결론: 결론만 산출물 폴더에 남기고 과정은 서버 기록에서 읽는다"})
        self.assertEqual((request["who"], request["side"], request["age"]), ("[74]", "in", "14:02"))
        self.assertNotIn("details", request)
        doers = {"claude\0s-74": {"repo": "other-repo"}, "claude\0s-me": {"repo": "hearting"}}
        with mock.patch("human_wait_state.cached_view", lambda **_kw: {"session_doers": doers}):      # another repository's is named, as above
            self.assertEqual(self.ask("rows", "rq-00000c")["rows"][0]["repo"], "other-repo")
        item = self.ask("detail", "rq-00000c")["item"]
        self.assertEqual((self.reads["records"], self.reads["bodies"]), (["rq-00000c"], ["tr-rq-00000c"]))
        self.assertIn("NOW와 탭 줄 사이에 한 칸 간격을 둡니다.", "\n".join(item["body"]))
        self.assertTrue(any(isinstance(row, list) for row in item["body_parts"]))      # its table, drawn

    def test_2_seven_days_and_no_more(self):
        old = [record("rq-0000a%d" % n, "me", "cf", "final", NOW - 7 * DAY + edge, title="경계 %d" % n, reports=[("final", NOW - 7 * DAY + edge, "끝", "", "")])
               for n, edge in enumerate((60, -60))]
        self.write(old)
        self.assertEqual([item["id"] for item in self.ask("count")["items"]], ["rq-0000a0"])
        self.assertEqual(self.ask("rows", "rq-0000a1")["rows"], [])

    def test_3_how_one_ended(self):
        at = NOW - DAY
        partial = [("partial", at, "하나로 두자", "", "")]
        self.write([
            record("rq-0000b1", "me", "cf", "rejected", at, title="거절된 것", reports=[("reject", at, "범위 밖", "", "")]),
            record("rq-0000b2", "cf", "me", "cancelled", at - 1, title="거둔 것", cancel={"reason": "사정이 바뀜"}),
            record("rq-0000b3", "me", "c2", "cancelled", at - 2, title="마감이 지난 토론", talk=True, reports=partial, cancel={"deadline": True, "summary": {
                "result": ["하나로 두자"], "remaining": [], "evidence": []}}),
            record("rq-0000b4", "c2", "me", "cancelled", at - 3, title="거둔 토론", talk=True, cancel={}),
            record("rq-0000b5", "me", "c2", "rejected", at - 4, title="거절된 토론", talk=True, reports=[("reject", at, "맡지 않음", "", "")])])
        rows = {row["id"]: row for row in self.ask("rows", *("rq-0000b%d" % n for n in range(1, 6)))["rows"]}
        self.assertEqual([rows["rq-0000b%d" % n].get("state") for n in (3, 4, 5)], ["마감", "취소됨", "거절"])
        self.assertEqual([rows["rq-0000b%d" % n]["said"] for n in (3, 4, 5)], ["", "", ""])      # no conclusion is made up
        self.assertEqual([rows["rq-0000b%d" % n]["status"] for n in (1, 2)], ["거절", "취소됨"])

    def test_4_three_sessions(self):
        began, at = NOW - 2 * DAY, NOW - 2 * DAY + 20 * MINUTE
        pair = {"recipient": end("me"), "address": "", "id": "rq-0000c2", "label": "", "digest": "x", "summary": "결론: 두 곳에 둔다\n남은 이견: 없음\n근거: 코드"}
        root = record("rq-0000c1", "9e", "c2", "final", at, title="셋이 정하기", talk=True, began=began, pair=pair, reports=[("final", at, "좋다", "", "")])
        second = record("rq-0000c2", "9e", "me", "final", at - 60, title="셋이 정하기", talk=True, began=began, parent="rq-0000c1",
                        reports=[("final", at - 60, "나도 좋다", "", "")])
        self.write([root, second])
        item, = self.ask("count")["items"]
        self.assertEqual((item["id"], item["of"], item["talk"]), ("rq-0000c1", "rq-0000c2", True))      # this session's own record of it
        row, = self.ask("rows", item["of"])["rows"]
        self.assertEqual((row["id"], [who["tag"] for who in row["who"]], row["said"]), ("rq-0000c1", ["9e", "c2"], "결론: 두 곳에 둔다"))
        # A discussion one session is done with is not past while the other's turn stands.
        del root["discussion_pair"]["summary"]
        root.update(state="open", reports=[], discussion_deadline=NOW + 600)
        second["discussion_deadline"] = NOW + 600
        self.write([root, second])
        self.assertEqual(self.ask("count")["items"], [])

    def test_5_another_window_of_the_same_session(self):
        self.write(sketch())
        first = self.ask("count")
        program = ("import json,sys,time;time.time=lambda:%r;sys.path[:0]=%r\nimport session_shell\n"
                   "print(json.dumps(session_shell._panel_popup({'harness':'claude','sid':'s-me','native_pid':None,'native_start':None},"
                   "{'kind':'past','part':'count','columns':72})))" % (NOW, [str(ROOT / "tools"), str(ROOT / "utilities")]))
        again = subprocess.run([sys.executable, "-c", program], text=True, capture_output=True, timeout=120)
        self.assertEqual(again.returncode, 0, again.stderr[-2000:])
        self.assertEqual(json.loads(again.stdout), first)
        self.assertEqual(self.ask("count", sid="s-other")["items"], [])

    def test_6_what_is_asked_is_checked(self):
        for request in ({"part": "all"}, {"part": "rows"}, {"part": "rows", "ids": ["rq-00000b"] * 31}, {"part": "detail", "ids": ["a", "b"]}, {"part": "detail", "ids": [1]}):
            answer = session_shell._panel_popup({"harness": "claude", "sid": "s-me"}, {"kind": "past", "columns": 72, **request})
            self.assertEqual(answer, {"ok": False, "reason": "invalid-past"})


class Popup(World):
    maxDiff = None

    def test_7_folded_unfolded_opened(self):
        self.write(sketch())
        got = self.play(r"""
          const p=past();out.asking=p.open();out.folded=await p.come();out.first=asks.splice(0);
          p.key('\r');out.reading=p.inside();out.unfolded=await p.come();out.rows=asks.splice(0);
          p.key(DOWN);p.key(DOWN);p.key('\r');out.openedReading=p.inside();out.opened=await p.come();out.detail=asks.splice(0);
          out.closed=p.key('\r');p.key(DOWN);p.key('\r');out.request=await p.come();
          asks.splice(0);for(let i=0;i<50;i++){p.inside();p.project(model);}out.idle=asks.length;
          out.pressed=p.press('지난 것');""")
        line = lambda mark: mark + " 지난 것 6 · 최근 7일 · 토론 2 "  # noqa: E731
        self.assertTrue(got["asking"][0].startswith("▶ ▸ 지난 것 ⠏ ─"), got["asking"])
        self.assertTrue(got["folded"][0].startswith(line("▶ ▸") + "─"), got["folded"])
        self.assertNotIn("rq-", "".join(got["folded"]))
        self.assertEqual(got["first"], [["count"]])
        self.assertEqual(got["reading"][1].strip(), "⠏")
        self.assertEqual(got["rows"], [["rows", "rq-00000b", "rq-31d0aa", "rq-00000c", "rq-000077", "rq-00000e", "rq-00000f"]])
        row = listed.row
        self.assertEqual(got["unfolded"][1:9], [
            row("  ✓ [cf] PR #2597 출판 요청 — 판정 병합 가능", "답 옴  15:27"),
            row("  ⇄ [c2] 패널 기록을 서버가 바뀌어도 볼 수 있게 할까", "결론 남  14:35"),
            "        결론: 결론만 산출물 폴더에 남기고 과정은 서버 기록에서 읽는다",
            row("  ✓ [74] 패널: NOW와 탭 줄 사이 한 칸 간격", "답함  14:02"),
            row("  ⇄ [9e] 작업자를 창으로 띄울지 견주기", "결론 남  12-20"),
            "        결론: 기본은 지금대로 두고, 이어 말할 일만 창으로",
            row("  ✓ [cf] 백로그 닫는 기준 확인", "답함  12-19"),
            row("  ✓ [5f] 기억 내보내기 결과 알림", "답 옴  12-18")])
        self.assertEqual(got["openedReading"][4].strip(), "│ ⠏")
        self.assertEqual(got["detail"], [["detail", "rq-31d0aa"]])
        opened = [text.strip() for text in got["opened"][4:16]]
        self.assertEqual(opened[0], "│ 토론 rq-31d0aa · 마감 14:39")
        self.assertIn("│ 14:16 [c2] 일부 답 · 두 벌이 어긋날 수 있으니 결론만 남기자", opened)
        self.assertIn("│ 결론: 결론만 산출물 폴더에 남기고 과정은 서버 기록에서 읽는다", opened)
        self.assertIn("│ 남은 이견: 없음", opened)
        self.assertTrue(any(text.startswith("│ 근거: ") for text in opened), opened)
        self.assertEqual(len(got["closed"]), len(got["unfolded"]))
        request = "\n".join(got["request"])
        for words in ("셸 작업 현황 → 화면 묶음 · rq-00000c", "1 최종 · PR #2582에 넣음", "- NOW와 탭 줄 사이에 한 칸 간격을 둡니다.", "끝 문장입니다."):
            self.assertIn(words, request)
        self.assertEqual(got["idle"], 0)
        self.assertTrue(got["pressed"][0].startswith(line("▶ ▸")), got["pressed"][:2])      # folded again

    def test_8_nothing_past_no_line_and_no_read(self):
        self.write([record("rq-0000d1", "me", "cf", "open", NOW - 60, title="열린 것")])
        got = self.play("const p=past();out.shown=p.open();out.asks=asks;out.after=await p.come();")
        self.assertEqual((got["asks"], "지난 것" in "".join(got["shown"] + got["after"])), ([], False))

    def test_9_what_stands_above_is_not_below(self):
        self.write([record("rq-0000e1", "cf", "me", "final", NOW - 5 * MINUTE, title="방금 답한 것", reports=[("final", NOW - 5 * MINUTE, "끝", "", "")]),
                    record("rq-0000e2", "c2", "me", "final", NOW - 6 * MINUTE, title="방금 끝난 토론", talk=True, reports=[("final", NOW - 6 * MINUTE, "하나로", "", "")]),
                    record("rq-0000e3", "cf", "me", "final", NOW - 60 * MINUTE, title="한 시간 전 것", reports=[("final", NOW - 60 * MINUTE, "끝", "", "")])])
        panels = [self.panel()]
        self.now = NOW + 20 * MINUTE      # both have left the list above
        panels.append(self.panel())
        self.assertNotEqual(panels[0]["requests_past"], panels[1]["requests_past"])
        got = self.play(r"""
          const p=past();p.open();await p.come();p.api.table.sel='h:past';out.before=p.key('\r');out.before=await p.come();asks.splice(0);
          p.project(input.panels[1]);out.after=await p.come();out.asks=asks;""", panels=panels)
        count = lambda rows, words: sum(words in text for text in rows)  # noqa: E731
        for words in ("방금 답한 것", "방금 끝난 토론", "한 시간 전 것"):
            self.assertEqual((count(got["before"], words), count(got["after"], words)), (1, 1), words)
        self.assertTrue(any("지난 것 1 · 최근 7일 ─" in text for text in got["before"]), got["before"])
        self.assertTrue(any("지난 것 3 · 최근 7일 · 토론 1 ─" in text for text in got["after"]), got["after"])
        self.assertEqual(got["asks"], [["count"], ["rows", "rq-0000e1", "rq-0000e2"]])      # only the two that came down

    def test_10_two_hundred(self):
        self.write([record("rq-%06x" % n, "me" if n % 2 else "cf", "cf" if n % 2 else "me", "final", NOW - 3600 - n * 600, title="요청 %d" % n,
                           reports=[("final", NOW - 3600 - n * 600, "끝", "", "")]) for n in range(200)])
        self.ask("count")
        self.ask("rows", *("rq-%06x" % n for n in range(30)))
        self.assertEqual(len(self.reads["records"]), 30)
        got = self.play(r"""
          const p=past({rows:30});p.open();await p.come();const head=p.inside()[0];p.key('\r');await p.come();const all=()=>p.api.table.listing.filter(e=>/^i:past/.test(e.key||'')).length;
          const last=()=>text(p.api.table.listing.at(-1).rows[0]).trim();
          out.head=head;out.shown=[all(),last()];out.asks=asks.splice(0).map(a=>[a[0],a.length-1]);
          p.api.table.sel='a:past';p.key('\r');out.standing=p.api.table.sel;await p.come();out.more=[all(),last(),p.api.table.sel];out.moreAsks=asks.splice(0).map(a=>[a[0],a.length-1]);
          for(let i=0;i<5;i++){p.api.table.sel='a:past';p.key('\r');await p.come();}out.end=[all(),last()];""")
        self.assertIn("지난 것 200 · 최근 7일 ─", got["head"])
        self.assertEqual(got["shown"], [30, "+170 더 ▸"])
        self.assertEqual(got["asks"], [["count", 0], ["rows", 30]])
        self.assertEqual((got["standing"], got["more"]), ("a:past", [60, "+140 더 ▸", "i:past:rq-%06x" % 30]))
        self.assertEqual(got["moreAsks"], [["rows", 30]])
        self.assertEqual(got["end"][0], 200)
        self.assertIn("요청 199", got["end"][1])

    def test_11_what_does_not_come_says_so_and_a_press_asks_again(self):
        self.write(sketch())
        got = self.play(r"""
          const p=past();p.broken=true;p.open();out.count=await p.come();for(let i=0;i<20;i++)p.project(model);out.asks=asks.splice(0).length;
          p.broken=false;p.key('\r');out.again=await p.come();
          p.broken=true;p.key(DOWN);p.key('\r');out.detail=await p.come();p.broken=false;p.key('\r');p.key('\r');out.detailAgain=await p.come();""")
        self.assertTrue(got["count"][0].startswith("▶ ▸ 지난 것 · 읽지 못함 ─"), got["count"])
        self.assertEqual(got["asks"], 1)
        self.assertIn("PR #2597", "".join(got["again"]))
        self.assertIn("│ 읽지 못함", "".join(got["detail"]))
        self.assertIn("넘김", "".join(got["detailAgain"]))

    def test_12_sixty_and_eighty_cells(self):
        self.write(sketch())
        for cols in (60, 80):
            answers = self.answers(columns=cols - 8)
            got = self.play(r"""
              const p=past({cols:%d,rows:60});p.open();await p.come();p.key('\r');await p.come();const list=p.api.table;
              for(const id of Object.keys(input.answers.details))list.items.add('i:past:'+id);p.api.askPast();await p.come();
              out.rows=list.listing.flatMap(e=>[...e.rows,...(e.more||[])]).map(text);out.head=p.frame().map(r=>cellWidth(r.text));""" % cols, answers=answers)
            wide = [text for text in got["rows"] if listed.cells(text) > cols - 8]
            self.assertEqual(wide, [], cols)
            self.assertEqual(len(set(got["head"])), 1, cols)      # the frame's right side stands in one column
            for tag in ("[cf]", "[c2]", "[74]", "[9e]", "[5f]"):
                self.assertTrue(any(tag in text for text in got["rows"]), (cols, tag))

    def test_13_the_panel_says_that_something_is_past(self):
        self.write(sketch())
        with mock.patch("human_wait_state._request_producer", lambda *_a, **_k: None):      # (no shared producer is started from here)
            panel = session_shell.panel_projection("claude", "s-me")["panel"]
        self.assertEqual((panel["requests"], panel["discussions"], panel["requests_past"].split(":")[0]), ([], [], "6"))
        self.assertEqual([panel["labels"][name] for name in ("requests_past", "requests_past_days", "requests_past_talks", "requests_past_more")],
                         ["지난 것", "최근 7일", "토론 {n}", "+{n} 더"])
        self.assertEqual(self.reads["bodies"], [])      # none of it is read whole for the panel
        # MESSAGES is a section of the popup board then, also where the panel shows no request or message.
        source = (SHELL / "host.cjs").read_text(encoding="utf-8")
        cut = source[source.index("function sections(){"):source.index("function label(name,fallback)")]
        got = subprocess.run(["node", "-e", "const SECTIONS=['NOW','MESSAGES','MEM'],statusDoc=()=>null,boardDoc=statusDoc,backlogDoc=statusDoc,block={summary:()=>null},"
                              "table={kind:'NOW'};let panelModel;" + cut + "console.log(JSON.stringify(['','6:1'].map(p=>{panelModel={requests_past:p};return sections();})));"],
                             text=True, capture_output=True, timeout=60)
        self.assertEqual(json.loads(got.stdout or "null"), [["NOW"], ["NOW", "MESSAGES"]], got.stderr)

    def test_14_with_nothing_else_there_the_panel_keeps_a_row_to_press(self):
        self.write(sketch())
        message = listed.MESSAGES[:1]
        drawn = subprocess.run(["node", "-e", """
          const fs=require('fs'),input=JSON.parse(fs.readFileSync(0,'utf8')),view=require(process.argv[1]+'/panel-view.cjs');
          console.log(JSON.stringify(input.map(([tab,width,side,model])=>{
            const v=view.render({width,height:side?22:12,side,fill:side,harness:'claude',model,state:'idle',frame:1,background:'dark',configuration:{theme:'terminal',rule_motion:'off'},folded:false,tab});
            return v.hits.filter(a=>String(a.action).startsWith('popup:MESSAGES')).map(a=>v.rows[a.row].map(p=>p.text).join('').replace(/[│\\s]+/g,' ').trim());})));""",
                                str(SHELL)], text=True, capture_output=True, timeout=60, input=json.dumps([
            ["requests", 54, True, self.panel()], ["requests", 40, True, self.panel()], ["requests", 54, True, self.panel(requests_past="")],
            ["requests", 54, True, self.panel(messages=message)], ["work", 54, True, self.panel()], ["records", 54, True, self.panel()],
            # (a round of this session's topic stands in the work tab's box: beside it this tab has nothing else to press either)
            ["requests", 54, True, self.panel(requests=[{"id": "rq-0a0a0a", "discussion": "rq-0a0a0a", "state": "open", "topic": True}])]]))
        self.assertEqual(drawn.returncode, 0, drawn.stderr[-2000:])
        alone, narrow, nothing, with_message, work, records, topic = json.loads(drawn.stdout)
        self.assertEqual((alone, narrow, nothing, work, records, topic), (["MESSAGES 지난 것"], ["MESSAGES 지난 것"], [], [], [], ["MESSAGES 지난 것"]))
        self.assertEqual(with_message[0], "MESSAGES", "a message's row opens the popup already: the head says no more")


if __name__ == "__main__":
    unittest.main()
