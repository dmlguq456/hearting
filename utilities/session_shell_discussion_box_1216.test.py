"""12-16: the discussions between sessions in the panel's second tab, renamed `소통` (`Talk`): one DISCUSSION box each at its top
(the person: "세션간 토론은 꽤나 중요한 기능으로서 활용이 가능할것 같은데 그것과 관련해서 패널에서도 독립된 형식으로 띄워여할것 같아.",
"요청 탭의 이름도 고치는게 좋겠어.", "연 / 나 는 좀 이상한데? PEERS 같은 형식을 참고하자(깃발을 쓰라는 소리는 아니고).", then the picked sketch).

1. a discussion's records stand in its box alone, never in REQUESTS (the bottom layout keeps them as request rows);
2. a three-session discussion's two records are one box, in the opener's window and in the window of a session in it;
3. the number row is `[74]  ─ [c2] [d4]` (the opener, two cells, a dim dash, the sessions in it), this window's number bold, the others in their
   harness's PEERS color; no word says who is who and no flag stands there;
4. `다음:` follows peer_request's turns: the first answers, the opener's follow-up, the final answers, the opener's synthesis;
5. once it ended `결론:` · `남은 이견:` · `근거:` (a `[name]` the records write read as its number), from the written summary else the answers,
   and it stays as a request does (15 minutes; the opener's longer while its last answer is not seen);
6. the tab reads `소통` (`Talk`), `⇄N` after its count to answer counting the discussions still open;
7. the box reads the same in the three harnesses' windows (only the bold number moves to that window's own);
8. short of cells the tab row gives up the work count, the dots, then `⇄N` (the count to answer stays) and the box cuts its title and texts
   and drops the turn words before their marks; short of rows the evidence, turns, numbers, extra boxes and next turn go, then
   REQUESTS and the last discussion box. At height 11 the received discussion can keep its title.
9. the MESSAGES popup reads each discussion by time at its top and does not repeat its request rows.
10. (12-16, the review of #2533) a three-session discussion its opener ended with a new revision (`--rev`) reads ended in the opener's window
    and in the window of the session still on the opening (`끝`, the saved summary's conclusion, no `다음:`), its `⇄N` not counting it; that
    session's record, still open, stands in REQUESTS (the tab's count to answer and the rows agree), and an answer that came after it ended
    reads `늦은 답` in the popup's timeline and the request's details; past the deadline the conclusion still stands;
11. a synthesis the opener wrote is `✕` only where it says its conclusion is none (`결론: -`), as an automatic one does; only what it
    begins with is read (`session_panel._summary_parts`): its label lines, else `종합: <its first sentence>`, else nothing; the popup
    carries it whole under `종합` and its timeline has the synthesis step with what the box reads;
12. in a low window the open box whose next turn is this window's stays when the others fold;
13. the MESSAGES popup opens past the discussions on the requests (with no request row, at the top), and a press on a discussion's box opens
    it on that one;
14. a window with discussion boxes alone still has the MESSAGES section (`←→`, `Ctrl+]`);
15. a direction check's box in the work tab and a discussion's box in the requests tab stand in one window, each with its own press.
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
import re
import subprocess
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "utilities")]
RENDERER = ROOT / "utilities/session-shell/panel-view.cjs"

from fleet import session_panel  # noqa: E402

NOW = 1_800_000_000.0
AT = lambda minutes: NOW + minutes * 60  # noqa: E731
E = {"74": {"harness": "claude", "session_id": "s-74", "name": "claude"},
     "c2": {"harness": "claude", "session_id": "s-c2", "name": "claude"},
     "d4": {"harness": "codex", "session_id": "s-d4", "name": "codex"},
     "f1": {"harness": "opencode", "session_id": "s-f1", "name": "opencode"},
     "da": {"harness": "codex", "session_id": "s-da", "name": "codex"}}
TAGS = {e["session_id"]: "[%s]" % tag for tag, e in E.items()}
TITLE = "패널 토론 표시 정하기"


def tag_of(harness, sid):
    return TAGS.get(sid)


def report(rid, n, kind, at, result="", remaining="", artifact=""):
    return {"n": n, "revision": 1, "kind": kind, "result": result, "remaining": remaining, "artifact": artifact,
            "transfer_ref": "tr-%s-r%d" % (rid, n), "reporter": None, "at": at, "elapsed": 0, "late": False}


def record(rid, opener, member, steps=(), *, title=TITLE, parent=None, pair=None, cancel=None, deadline=AT(30)):
    """A discussion record at the steps its session took: `partial`, `followup` (the opener's), `final`, `reject`."""
    reports, events, followups, n = [], [{"event": "opened", "at": AT(0), "revision": 1}], [], 0
    for i, step in enumerate(steps):
        when = AT(4 + 2 * i)
        if step == "followup":
            followups.append("tr-%s-f" % rid)
            events.append({"event": "followup", "at": when, "revision": 1})
            continue
        n += 1
        reports.append(report(rid, n, step, when, "%s-%s" % (member, step), "남은-%s" % member if step == "final" else ""))
    state = ("final" if any(r["kind"] == "final" for r in reports) else "rejected" if any(r["kind"] == "reject" for r in reports)
             else "cancelled" if cancel else "partial" if reports else "open")
    out = {"schema": "peer-request-v1", "id": rid, "title": title, "created": AT(0),
           "updated": max([AT(0), *(r["at"] for r in reports), *(e["at"] for e in events), (cancel or {}).get("at") or 0]),
           "requester": E[opener], "recipient": E[member], "address": member, "state": state,
           "revisions": [{"n": 1, "label": "", "transfer_ref": "tr-%s-1" % rid, "created": AT(0), "state": "current",
                          "followups": followups}],
           "reports": reports, "cancel": cancel, "events": events, "sending": [], "discussion_deadline": deadline}
    if parent:
        out["discussion_parent"] = parent
    if pair:
        out["discussion_pair"] = pair
    return out


def three(c2=(), d4=(), *, summary=None, opener="74", members=("c2", "d4")):
    pair = {"recipient": E[members[1]], "address": members[1], "id": "rq-4d5e6f", "label": "", "digest": "x",
            **({"summary": summary} if summary is not None else {})}
    root = record("rq-1a2b3c", opener, members[0], c2, pair=pair)
    second = record("rq-4d5e6f", opener, members[1], d4, parent="rq-1a2b3c")
    return [root, second]


def two(steps=(), *, cancel=None):
    return [record("rq-77aa01", "74", "d4", steps, title="재시도 횟수 정하기", cancel=cancel)]


def seen(records, received=True):
    rows = {}
    for item in records:
        refs = [r["transfer_ref"] for r in item["revisions"]] + [r["transfer_ref"] for r in item["reports"]]
        refs.append((item.get("cancel") or {}).get("notice_ref"))
        rows.update({ref: {"state": "received" if received else "queued"} for ref in refs if ref})
    return rows


def views_for(who, records, *, group=True, received=True):
    out = []
    for item in records:
        side = "out" if item["requester"] is E[who] else "in" if item["recipient"] is E[who] else None
        if side is None:
            continue
        view = {"record": item, "side": side, "rows": seen(records, received), "gone": False,
                "body": "여는 글 본문" if item["state"] in ("open", "partial") else ""}
        if group and ("discussion_parent" in item or "discussion_pair" in item):
            view["group"] = list(records)
        out.append(view)
    return out


def revised(c2=("partial",), d4=(), *, late=False, cancel=None):
    """A three-session discussion its opener ended with a new revision of the root (`request <root> "…" --rev v2`): the root's opening revision
    superseded by revision 2 (an ordinary request again, `open`), the summary `peer_request.settle_discussion` wrote of the answers secured that
    moment; the second record still on its opening (open until the deadline), with a late answer if `late`, cancelled at its deadline if `cancel`."""
    summary = "결론: c2-partial\n남은 이견: [claude] 최종 답 · [codex] 최종 답\n근거: rq-1a2b3c 판 1 답 1"
    root, second = three(list(c2), list(d4), summary=summary)
    root["revisions"][0]["state"] = "superseded"
    root["revisions"].append({"n": 2, "label": "v2", "transfer_ref": "tr-rq-1a2b3c-2", "created": AT(8), "state": "current", "followups": []})
    root.update(state="open", updated=AT(8))
    if late:
        second["reports"].append({**report("rq-4d5e6f", len(second["reports"]) + 1, "partial", AT(9), "d4-late"), "late": True})
        second["updated"] = AT(9)
    if cancel:
        second["revisions"][0]["state"] = "cancelled"
        second.update(state="cancelled", updated=AT(30), cancel={
            "at": AT(30), "reason": "discussion-deadline", "notice_ref": "tr-cancel", "deadline": True,
            "summary": "결론: -\n남은 이견: [codex] 최종 답\n근거: -"})
    return [root, second]


def plain():
    item = record("rq-aaaaaa", "da", "74", ["partial"], title="케언 전달부 구현과 감독")
    del item["discussion_deadline"]
    return {"record": item, "side": "in", "rows": seen([item]), "gone": False, "body": "전달부"}


def boxes(who, views, now=NOW):
    return session_panel.discussion_rows(views, now, tag_of, own=(E[who]["harness"], E[who]["session_id"]))


STYLES = {"dim": {"dim": True}, "plain": {}, "loc_repo": {"foreground": 253}, "lvl_g": {"foreground": 150}, "lvl_y": {"foreground": 186},
          "lvl_r": {"foreground": 217, "bold": True}, "g_blocked": {"foreground": 217}, "g_idle": {"foreground": 250},
          "zone_request": {"foreground": 43}, "zoned_request": {"foreground": 43, "dim": True},
          "hb_claude": {"foreground": 209}, "hb_codex": {"foreground": 147}, "hb_opencode": {"foreground": 153}}


def model_for(who, views, now=NOW, **extra):
    requests = session_panel.request_rows(views, now, tag_of)
    return {"styles": STYLES, "colors": 256, "tag": TAGS[E[who]["session_id"]], "repo_side": [{"text": "hearting"}],
            "selected": [{"text": "Opus high"}], "session_title": "Panel", "now": "Comparing",
            "requests": requests, "discussions": boxes(who, views, now), "messages": [], **extra}


SCRIPT = r"""
const pv=require(process.argv.at(-1));
const cases=JSON.parse(require('fs').readFileSync(0,'utf8'));
process.stdout.write(JSON.stringify(cases.map(c=>{
  const v=pv.render({width:c.width??40,height:c.height??44,side:c.side??true,fill:true,harness:c.harness??'claude',model:c.model,state:'idle',frame:1,
    background:'dark',configuration:{theme:'terminal',rule_motion:'off'},folded:false,tab:c.tab??'requests'});
  return {rows:v.rows.map(r=>r.map(p=>p.text).join('')),parts:v.rows,hits:v.hits,
    popup:c.popup?pv.messagesEntries({model:c.model,columns:c.popup,open:{has:()=>true}}).flatMap(e=>[...e.rows,...(e.more||[])]).map(r=>r.map(p=>p.text).join('')):null};
})));
"""


def render(*cases):
    done = subprocess.run(["node", "-e", SCRIPT, str(RENDERER)], input=json.dumps(list(cases), ensure_ascii=False),
                          check=True, capture_output=True, text=True, timeout=300)
    return json.loads(done.stdout)


def inside(row):
    """A box row's text without the panel's and the box's sides."""
    return row.strip("│ ").strip("│ ").rstrip()


def box_rows(rows, head):
    """The rows of the first box whose top line names `head`, its top and bottom lines included."""
    start = next(i for i, row in enumerate(rows) if "╭" in row and head in row)
    end = next(i for i in range(start, len(rows)) if "╰" in rows[i])
    return rows[start:end + 1]


def tab_row(rows):
    return next(row for row in rows if re.search(r"(작업|Work)( \d+)?( ⇄\d+)? │ ", row)).strip("│ ").rstrip()


class Case(unittest.TestCase):
    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "ko"})
        patcher.start()
        self.addCleanup(patcher.stop)


class RecordsInTheBoxAlone(Case):
    def test_1_a_discussion_stands_in_its_box_and_never_in_requests(self):
        views = views_for("74", three(["partial"], ["partial"])) + [plain()]
        model = model_for("74", views)
        self.assertEqual(sorted(r.get("discussion", "") for r in model["requests"]), ["", "rq-1a2b3c", "rq-1a2b3c"])
        side, bottom, work = render({"model": model}, {"model": model, "side": False, "height": 16}, {"model": model, "tab": "work"})
        whole = "\n".join(side["rows"])
        self.assertEqual(whole.count(TITLE), 1, whole)
        self.assertIn(TITLE, "\n".join(box_rows(side["rows"], "DISCUSSION")))
        requests = box_rows(side["rows"], "REQUESTS")
        self.assertIn("1 REQUESTS", requests[0])
        self.assertNotIn(TITLE, "\n".join(requests))
        self.assertIn("케언 전달부", "\n".join(requests))
        # The bottom layout has no tab: the discussion's records stay request rows there; the work tab shows neither.
        self.assertNotIn("DISCUSSION", "\n".join(bottom["rows"]))
        self.assertNotIn("DISCUSSION", "\n".join(work["rows"]))


class ThreeSessionsOneBox(Case):
    def test_2_two_records_one_box_in_every_window(self):
        records = three(["partial"], ["partial"])
        opener = boxes("74", views_for("74", records))
        self.assertEqual(len(opener), 1)
        self.assertEqual(opener[0]["id"], "rq-1a2b3c")
        self.assertEqual([m["tag"] for m in opener[0]["members"]], ["c2", "d4"])
        # The session [c2] lists its own record alone; the host reads the second record and the root with it (`group`).
        member = boxes("c2", views_for("c2", records))
        self.assertEqual(len(member), 1)
        self.assertEqual([[t["mark"] for t in m["turns"]] for m in member[0]["members"]], [["✓", "·", "·"], ["✓", "·", "·"]])
        # (An older host that read no second record: the session in it still stands, its turns not known yet.)
        alone = boxes("c2", views_for("c2", records[:1], group=False))
        self.assertEqual([m["tag"] for m in alone[0]["members"]], ["c2", "d4"])
        view, = render({"model": model_for("c2", views_for("c2", records))})
        self.assertEqual(sum("DISCUSSION" in row for row in view["rows"]), 1, view["rows"])


class NumberRow(Case):
    def test_3_peers_drawing_without_flag_or_words(self):
        records = three(["partial", "followup"], ["partial"])
        for who in ("74", "c2", "d4"):
            view, = render({"model": model_for(who, views_for(who, records))})
            rows = box_rows(view["rows"], "DISCUSSION")
            self.assertEqual(inside(rows[2]), "[74]  ─ [c2] [d4]", who)
            at = view["rows"].index(rows[2])
            numbers = {p["text"]: p for p in view["parts"][at] if re.fullmatch(r"\[[0-9a-z]+\]", p["text"])}
            for tag, harness in (("74", "claude"), ("c2", "claude"), ("d4", "codex")):
                part = numbers["[%s]" % tag]
                if tag == who:
                    self.assertTrue(part.get("bold"), (who, tag))
                    self.assertEqual(part.get("role"), "peer")
                else:
                    self.assertFalse(part.get("bold"), (who, tag))
                    self.assertEqual((part.get("role"), part.get("harness"), part.get("peer")), ("harness-name", harness, True))
            dash = next(p for p in view["parts"][at] if p["text"] == "─")
            self.assertTrue(dash.get("dim"), dash)
            text = "\n".join(rows)
            for word in ("연 ", " 나 ", "함께", "⚑"):
                self.assertNotIn(word, text, who)


class NextTurn(Case):
    def next_of(self, records, who="74", now=NOW):
        box, = boxes(who, views_for(who, records), now)
        nxt = box["next"]
        return None if nxt is None else ([e["tag"] for e in nxt["who"]], nxt["word"])

    def test_4_the_turns_of_peer_request(self):
        self.assertEqual(self.next_of(three()), (["c2", "d4"], "일부 답"))
        self.assertEqual(self.next_of(three(["partial"])), (["d4"], "일부 답"))
        self.assertEqual(self.next_of(three(["partial"], ["partial"])), (["74"], "추가 확인"))
        # The session that has its follow-up is named before the opener's next follow-up.
        self.assertEqual(self.next_of(three(["partial", "followup"], ["partial"])), (["c2"], "최종 답"))
        self.assertEqual(self.next_of(three(["partial", "followup"], ["partial", "followup"])), (["c2", "d4"], "최종 답"))
        self.assertEqual(self.next_of(three(["partial", "followup", "final"], ["partial"])), (["74"], "추가 확인"))
        # Both answered finally and no synthesis yet: the opener's synthesis; a session that refused before answering: the same.
        self.assertEqual(self.next_of(three(["partial", "followup", "final"], ["partial", "followup", "final"])), (["74"], "종합"))
        self.assertEqual(self.next_of(three(["partial"], ["reject"])), (["74"], "종합"))
        # Two sessions.
        self.assertEqual(self.next_of(two()), (["d4"], "일부 답"))
        self.assertEqual(self.next_of(two(["partial"])), (["74"], "추가 확인"))
        self.assertEqual(self.next_of(two(["partial", "followup"])), (["d4"], "최종 답"))
        box, = boxes("74", views_for("74", two(["partial", "followup", "final"])), AT(13))
        self.assertTrue(box["done"])
        self.assertIsNone(box["next"])
        # The marks: done ✓, not yet ·, refused ✕.
        box, = boxes("74", views_for("74", three(["partial", "followup"], ["reject"])))
        self.assertEqual([[t["mark"] for t in m["turns"]] for m in box["members"]], [["✓", "✓", "·"], ["·", "·", "✕"]])
        self.assertEqual([t["word"] for t in box["members"][0]["turns"]], ["일부", "확인", "최종"])
        view, = render({"model": model_for("74", views_for("74", three(["partial"], ["partial"])))})
        rows = [inside(row) for row in box_rows(view["rows"], "DISCUSSION")]
        self.assertEqual(rows[3:6], ["[c2]         일부✓ 확인· 최종·", "[d4]         일부✓ 확인· 최종·", "다음: [74] 추가 확인"])


class Ended(Case):
    def test_5_conclusion_dissent_and_evidence(self):
        records = three(["partial", "followup", "final"], ["partial", "followup", "final"],
                        summary="결론: 소통 탭 위 상자로 짓는다\n남은 이견: [codex] 좁은 폭에서 접기\n근거: rq-1a2b3c · 답 2")
        box, = boxes("74", views_for("74", records), AT(12))
        self.assertTrue(box["done"])
        self.assertEqual((box["mark"], box["note"]), ("✓", "끝"))
        self.assertEqual([(l["label"], l["text"], l.get("evidence", False)) for l in box["lines"]],
                         [("결론:", "소통 탭 위 상자로 짓는다", False), ("남은 이견:", "[d4] 좁은 폭에서 접기", False),
                          ("근거:", "rq-1a2b3c · 답 2", True)])
        view, = render({"model": model_for("74", views_for("74", records), AT(12))})
        rows = box_rows(view["rows"], "DISCUSSION")
        self.assertIn("끝", rows[0])
        self.assertEqual([inside(r) for r in rows[1:-1]],
                         ["✓ 패널 토론 표시 정하기", "[74]  ─ [c2] [d4]", "결론: 소통 탭 위 상자로 짓는다", "남은 이견: [d4] 좁은 폭에서 …",
                          "근거: rq-1a2b3c · 답 2"])
        at = view["rows"].index(rows[4])
        self.assertTrue(any(p["text"] == "[d4]" and p.get("role") == "harness-name" for p in view["parts"][at]))
        # Two sessions, closed by a final answer: its result, what remains and the evidence (the answers and the artifact).
        box, = boxes("74", views_for("74", two(["partial", "followup", "final"])), AT(12))
        self.assertEqual([l["text"] for l in box["lines"]],
                         ["d4-final", "남은-d4", "rq-77aa01 판 1 답 1 · rq-77aa01 판 1 답 2"])
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "en"}):
            generated, = boxes("74", views_for("74", two(["partial", "followup", "final"])), AT(12))
            written, = boxes("74", views_for("74", records), AT(12))
        self.assertEqual((generated["lines"][-1]["label"], generated["lines"][-1]["text"]),
                         ("basis:", "rq-77aa01 rev 1 report 1 · rq-77aa01 rev 1 report 2"))
        self.assertEqual(written["lines"][-1]["text"], "rq-1a2b3c · 답 2")
        # Cancelled at its deadline: the automatic summary the record keeps.
        cancel = {"at": AT(30), "reason": "", "notice_ref": "tr-cancel", "deadline": True,
                  "summary": "결론: d4-partial\n남은 이견: [codex] 최종 답\n근거: rq-77aa01 판 1 답 1"}
        box, = boxes("74", views_for("74", two(["partial"], cancel=cancel)), AT(31))
        self.assertEqual([l["text"] for l in box["lines"]], ["d4-partial", "[d4] 최종 답", "rq-77aa01 판 1 답 1"])
        # Both answered finally, the deadline passed and nobody wrote the synthesis: the answers, each with its number.
        finals = three(["partial", "followup", "final"], ["partial", "followup", "final"])
        box, = boxes("74", views_for("74", finals), AT(31))
        self.assertTrue(box["done"])
        # (It ended at its deadline, not at its last answer: it stays its 15 minutes from there.)
        self.assertTrue(boxes("74", views_for("74", finals), AT(44)))
        self.assertFalse(boxes("74", views_for("74", finals), AT(46)))
        self.assertEqual(box["lines"][0]["text"], "[c2] c2-final · [d4] d4-final")

    def test_5_it_stays_as_a_request_does(self):
        records = two(["partial", "followup", "final"])
        closed = max(r["updated"] for r in records)
        self.assertTrue(boxes("74", views_for("74", records), closed + 14 * 60))
        self.assertFalse(boxes("74", views_for("74", records), closed + 16 * 60))
        self.assertFalse(boxes("d4", views_for("d4", records), closed + 16 * 60))
        # The opener's stays while its last answer is not seen.
        self.assertTrue(boxes("74", views_for("74", records, received=False), closed + 60 * 60))


class TabRow(Case):
    def test_6_the_tab_is_named_and_counts_open_discussions(self):
        open_ = views_for("74", three(["partial"], ["partial"]))
        member = views_for("c2", three(["partial"], ["partial"]))
        ended = views_for("74", three(["partial", "followup", "final"], ["partial", "followup", "final"], summary="결론: x"))
        both = open_ + views_for("74", two(["partial"]))
        views = render({"model": model_for("74", open_)}, {"model": model_for("c2", member)}, {"model": model_for("74", ended, AT(12))},
                       {"model": model_for("74", both)})
        self.assertEqual([tab_row(v["rows"]) for v in views],
                         ["작업 │ 소통 ⇄1 │ 기록", "작업 │ 소통 1 ⇄1 │ 기록", "작업 │ 소통 │ 기록", "작업 │ 소통 ⇄2 │ 기록"])
        at = views[1]["rows"].index(next(r for r in views[1]["rows"] if "소통 1 ⇄1" in r))
        parts = [p["text"] for p in views[1]["parts"][at]]
        self.assertIn("⇄1", parts)
        # The catalog: `소통`, and in English `Talk` (never PEERS' word).
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "en"}):
            en = session_panel.presentation({"harness": "codex"}, {}, "codex", "s", 40)["labels"]
        ko = session_panel.presentation({"harness": "codex"}, {}, "codex", "s", 40)["labels"]
        self.assertEqual((ko["tab_requests"], en["tab_requests"]), ("소통", "Talk"))
        view, = render({"model": {**model_for("74", open_), "labels": {"tab_work": en["tab_work"], "tab_requests": en["tab_requests"],
                                                                         "tab_records": en["tab_records"]}}})
        self.assertEqual(tab_row(view["rows"]), "Work │ Talk ⇄1 │ Records")


class ThreeHarnesses(Case):
    def test_7_the_box_reads_the_same_in_every_harness(self):
        # [74] (Claude) opened it with [d4] (Codex) and [f1] (OpenCode): each window reads the box from its own records.
        records = three(["partial", "followup"], ["partial"], members=("d4", "f1"))
        shown = []
        for who in ("74", "d4", "f1"):
            view, = render({"model": model_for(who, views_for(who, records)), "harness": E[who]["harness"]})
            rows = box_rows(view["rows"], "DISCUSSION")
            shown.append(rows)
            at = view["rows"].index(rows[2])
            bold = [p["text"] for p in view["parts"][at] if p.get("bold")]
            self.assertEqual(bold, ["[%s]" % who], who)
        self.assertEqual(shown[0], shown[1])
        self.assertEqual(shown[0], shown[2])
        self.assertEqual(inside(shown[0][2]), "[74]  ─ [d4] [f1]")
        self.assertEqual(inside(shown[0][-2]), "다음: [d4] 최종 답")


class Narrow(Case):
    def test_8_short_of_cells(self):
        # The tab row: the work count first, then the records dot, the requests dot, then `⇄N`; the count to answer stays.
        member = views_for("c2", three(["partial"], ["partial"]))
        model = {**model_for("c2", member), "routes": [{"id": "rt-1", "title": "route", "state": "working", "kind": "working"}],
                 "route_count": 1, "route_total": 12345, "messages_new": 1, "memory_new": 1}
        seen_forms = []
        for width in range(44, 24, -1):    # (narrower, the row itself is cut with `…`, as before)
            view, = render({"model": model, "width": width})
            row = tab_row(view["rows"])
            form = ("12345" in row, row.count("•") >= 2, "•" in row, "⇄1" in row, "소통 1" in row)
            if not seen_forms or seen_forms[-1] != form:
                seen_forms.append(form)
        self.assertEqual(seen_forms[0], (True, True, True, True, True))
        for before, after in zip(seen_forms, seen_forms[1:]):
            # Each step gives up one more, in the order of the tuple, and the count to answer never goes.
            self.assertEqual(after[-1], True)
            self.assertEqual(sum(after[:4]), sum(before[:4]) - 1, seen_forms)
            self.assertEqual(after[:4], tuple(sorted(after[:4])), seen_forms)
        self.assertEqual(seen_forms[-1], (False, False, False, False, True))
        # The box: 40 and 32 cells hold the words; narrower the turn words go before their marks, and the title is cut.
        records = three(["partial", "followup"], ["partial"])
        model = model_for("74", views_for("74", records))
        forty, thirty_two, thirty, twenty_six = render(*({"model": model, "width": w} for w in (40, 32, 30, 26)))
        self.assertIn("[c2]         일부✓ 확인✓ 최종·", "\n".join(forty["rows"]))
        self.assertIn("[c2] 일부✓ 확인✓ 최종·", "\n".join(thirty_two["rows"]))
        self.assertIn("⇄ 패널 토론 표시 정하기", "\n".join(thirty_two["rows"]))
        narrow = [inside(r) for r in box_rows(thirty["rows"], "DISCUSSION")]
        self.assertIn("[c2]           ✓ ✓ ·", narrow)
        self.assertNotIn("일부", "\n".join(narrow))
        self.assertTrue(any(inside(r).startswith("⇄ 패널 토론") and inside(r).endswith("…") for r in twenty_six["rows"]), twenty_six["rows"])
        self.assertNotIn("⇄ 패널 토론 표시 정하기", "\n".join(twenty_six["rows"]))

    def test_8_short_of_rows(self):
        # An open three-session discussion, an ended two-session one, an ordinary request: from a tall window to a low one, what goes and when.
        views = (views_for("74", three(["partial"], ["partial"])) + views_for("74", two(["partial", "followup", "final"]))
                 + [plain()])
        model = model_for("74", views, AT(12))
        gone = {}
        for height in range(44, 9, -1):
            view, = render({"model": model, "height": height})
            text = "\n".join(view["rows"])
            flags = {"evidence": "근거:" in text, "turns": "일부✓" in text, "numbers": "─ [c2] [d4]" in text,
                     "second box": text.count("DISCUSSION") >= 2, "next": "다음:" in text,
                     "requests": "REQUESTS" in text, "discussion": "DISCUSSION" in text}
            for key, shown in flags.items():
                if not shown:
                    gone.setdefault(key, height)
            # (REQUESTS never stands where the discussion box does not.)
            self.assertTrue(flags["discussion"] or not flags["requests"], (height, text))
            if height == 44:
                self.assertTrue(all(flags.values()), text)
        order = ["evidence", "turns", "numbers", "second box", "next", "requests", "discussion"]
        self.assertEqual(set(gone), set(order), gone)
        heights = [gone[k] for k in order]
        self.assertEqual(heights, sorted(set(heights), reverse=True), gone)

    def test_8_the_next_turn_outlives_messages_and_request_rows(self):
        # This window's own turn, five messages and three ordinary requests below the box: while the box can stand whole,
        # the row that says whose turn it is stays, and MESSAGES and REQUESTS' extra rows give way first.
        messages = [{"way": "←", "who": "[da]", "harness": "codex", "when": "14:%02d" % n, "kind": "message",
                     "text": "메시지 %d" % n, "body": "메시지 %d" % n} for n in range(5)]
        turn = views_for("c2", three(["partial", "followup"], ["partial", "followup"]))
        for name, model, last in (("messages", model_for("c2", turn, messages=messages), 11),
                                  ("requests and messages",
                                   model_for("c2", turn + [plain(), plain(), plain()], messages=messages), None)):
            gone = {}
            for height in range(30, 9, -1):
                view, = render({"model": model, "height": height})
                text = "\n".join(view["rows"])
                shown = {"messages": "MESSAGES" in text, "next": "다음:" in text, "discussion": "DISCUSSION" in text}
                for key, there in shown.items():
                    if not there:
                        gone.setdefault(key, height)
                # (While the box stands, no message row stands in the place of its next turn.)
                self.assertTrue(shown["next"] or not (shown["messages"] and shown["discussion"]), (name, height, text))
            with self.subTest(model=name):
                self.assertGreater(gone["messages"], gone["next"], gone)
                self.assertGreater(gone["next"], gone["discussion"], gone)
                if last is not None:
                    # (12 rows hold the box with its next turn; at 11 only the short box stands.)
                    self.assertEqual(gone["next"], last, gone)

    def test_8_received_discussion_is_visible_at_height_11(self):
        model = model_for("c2", views_for("c2", three(["partial"], ["partial"])))
        for width in (40, 32):
            with self.subTest(width=width):
                short, threshold, taller = render(*({"model": model, "width": width, "height": h} for h in (10, 11, 12)))
                rows = box_rows(threshold["rows"], "DISCUSSION")
                self.assertEqual(len(rows), 3, rows)
                self.assertEqual(inside(rows[1]), "⇄ " + TITLE)
                self.assertIn("소통 1 ⇄1", tab_row(threshold["rows"]))
                self.assertNotIn("REQUESTS", "\n".join(threshold["rows"]))
                self.assertNotIn("DISCUSSION", "\n".join(short["rows"]))
                self.assertIn("다음: [74] 추가 확인", "\n".join(taller["rows"]))


class Popup(Case):
    def test_delivery_concerns_belong_to_each_member_and_only_the_opener_sees_them(self):
        records = three()
        mine = views_for("74", records)
        root, second = (view["record"]["revisions"][0]["transfer_ref"] for view in mine)
        mine[0]["rows"][root] = {"state": "pending", "held": {"reason": "draft"}}
        mine[1]["rows"][second] = {"state": "pending"}
        mine[1]["gone"] = True
        received = views_for("c2", records)
        received[0]["rows"][root] = mine[0]["rows"][root]
        preparing = views_for("74", two())
        preparing[0]["record"].update(state="preparing", revisions=[], sending=[{"what": "revision"}])
        for lang, waiting, gone, reason, prep in (
            ("ko", "전달 대기", "상대 끝남", "입력창에 글 있음", "확정 안 됨 1"),
            ("en", "awaiting delivery", "peer ended", "text stands in its input", "not confirmed 1"),
        ):
            with self.subTest(lang=lang), mock.patch.dict(os.environ, {"FLEET_NOW_LANG": lang}):
                opener, member, reserved = render(*({"model": model_for(who, views), "width": 32, "popup": 72}
                                                    for who, views in (("74", mine), ("c2", received), ("74", preparing))))
                panel = [inside(r) for r in box_rows(opener["rows"], "DISCUSSION")]
                self.assertIn("[c2] " + waiting, panel)
                self.assertIn("[d4] " + gone, panel)
                self.assertIn("[d4] " + gone, opener["popup"])
                self.assertTrue(any(row.startswith("[c2] " + waiting + " · " + reason) for row in opener["popup"]),
                                opener["popup"])
                self.assertIn("[d4] " + prep, reserved["popup"])
                self.assertIn("[d4] " + prep, "\n".join(reserved["rows"]))
                member_text = "\n".join(member["rows"] + member["popup"])
                self.assertNotIn(waiting, member_text)
                self.assertNotIn(gone, member_text)

    def test_the_followups_delivery_is_the_one_read(self):
        records = two(["partial", "followup"])
        views = views_for("74", records)
        views[0]["rows"]["tr-rq-77aa01-f"] = {"state": "pending", "held": {"reason": "draft"}}
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "ko"}):
            opener, = render({"model": model_for("74", views), "width": 32, "popup": 72})
        panel = "\n".join(inside(r) for r in box_rows(opener["rows"], "DISCUSSION"))
        self.assertIn("[d4] 전달 대기", panel)
        self.assertNotIn("최종 답", panel)
        box, = boxes("74", views)
        self.assertIsNone(box["next"])
        views[0]["rows"]["tr-rq-77aa01-f"] = {"state": "received"}
        box, = boxes("74", views)
        self.assertNotIn("delivery", box["members"][0])
        self.assertEqual(([e["tag"] for e in box["next"]["who"]], box["next"]["word"]), (["d4"], "최종 답"))

    def test_9_the_popup_reads_it_by_time(self):
        views = views_for("74", three(["partial", "followup", "final"], ["partial"])) + [plain()]
        model = model_for("74", views)
        view, = render({"model": model, "popup": 72})
        popup = view["popup"]
        self.assertEqual(popup[0], "⇄ 패널 토론 표시 정하기")
        self.assertTrue(popup[1].startswith("토론 rq-1a2b3c · 마감 "), popup)
        self.assertEqual(popup[2], "[74]  ─ [c2] [d4]")
        steps = [row for row in popup[3:] if re.match(r"^(\d\d:\d\d|\d\d-\d\d) \[", row)]
        self.assertEqual([re.sub(r"^\S+ ", "", row) for row in steps],
                         ["[74] 여는 글 → [c2] [d4]", "[c2] 일부 답 · c2-partial", "[d4] 일부 답 · d4-partial",
                          "[74] 추가 확인 → [c2]", "[c2] 최종 답 · c2-final · 남은 이견: 남은-c2"])
        self.assertIn("다음: [74] 추가 확인", popup)
        # Its request rows are not read again below; the ordinary request is.
        self.assertFalse(any(row.startswith(("→ [c2]", "→ [d4]", "✓ → [c2]")) for row in popup), popup)
        self.assertTrue(any("케언 전달부" in row for row in popup), popup)


class NewRevisionEndsIt(Case):
    """10: the review of #2533's first finding, on the records the real commands leave (see `peer_request_discussion_panel_1216`)."""

    def test_10_the_opener_and_the_session_left_on_the_opening_read_it_ended(self):
        records = revised()
        for who in ("74", "d4"):
            box, = boxes(who, views_for(who, records), AT(10))
            self.assertTrue(box["done"], who)
            self.assertEqual((box["mark"], box["note"], box["next"]), ("✓", "끝", None), who)
            self.assertEqual([(l["label"], l["text"]) for l in box["lines"]],
                             [("결론:", "c2-partial"), ("남은 이견:", "[claude] 최종 답 · [d4] 최종 답"), ("근거:", "rq-1a2b3c 판 1 답 1")], who)
            self.assertEqual([m["tag"] for m in box["members"]], ["c2", "d4"], who)
        opener, member = render({"model": model_for("74", views_for("74", records), AT(10))},
                                {"model": model_for("d4", views_for("d4", records), AT(10))})
        for view, tab in ((opener, "작업 │ 소통 │ 기록"), (member, "작업 │ 소통 1 │ 기록")):
            rows = [inside(r) for r in box_rows(view["rows"], "DISCUSSION")]
            self.assertIn("끝", box_rows(view["rows"], "DISCUSSION")[0])
            self.assertEqual(rows[1:4], ["✓ " + TITLE, "[74]  ─ [c2] [d4]", "결론: c2-partial"])
            self.assertNotIn("다음:", "\n".join(view["rows"]))
            self.assertEqual(tab_row(view["rows"]), tab)
        # The record still open on its opening stands in REQUESTS: the session's to answer (`소통 1`), the opener's sent one.
        received = "\n".join(box_rows(member["rows"], "REQUESTS"))
        self.assertIn("1 REQUESTS", received)
        self.assertIn("← [74]", received)
        sent = "\n".join(box_rows(opener["rows"], "REQUESTS"))
        self.assertIn("2 REQUESTS", sent)
        self.assertIn("→ [d4]", sent)
        self.assertIn("→ [c2]", sent)

    def test_10_the_late_answer_and_the_deadline(self):
        box, = boxes("74", views_for("74", revised(late=True)), AT(10))
        steps = [(s["who"]["tag"], s["text"]) for s in box["popup"]["timeline"]]
        self.assertEqual(steps, [("74", "여는 글"), ("c2", "일부 답 · c2-partial"), ("74", "종합 · c2-partial"),
                                 ("d4", "늦은 답 · 일부 답 · d4-late")])
        model = model_for("74", views_for("74", revised(late=True)), AT(10))
        sent = next(q for q in model["requests"] if q["id"] == "rq-4d5e6f")
        self.assertIn("1 일부 · 1(늦은 답) · d4-late", [value for _label, value, _tone in sent["details"]])
        view, = render({"model": model, "popup": 72})
        self.assertTrue(any(re.search(r"\[d4\] 늦은 답 · 일부 답 · d4-late$", row) for row in view["popup"]), view["popup"])
        # Past the deadline (the second record cancelled at it): still ended with the saved conclusion, never `✕`.
        for who in ("74", "d4"):
            box, = boxes(who, views_for(who, revised(cancel=True)), AT(31))
            self.assertEqual((box["mark"], box["lines"][0]["text"]), ("✓", "c2-partial"), who)
            self.assertEqual(box["popup"]["timeline"][-1]["text"], "마감 · discussion-deadline", who)
        # The record closed at its deadline is the box's again (not in REQUESTS).
        view, = render({"model": model_for("d4", views_for("d4", revised(cancel=True)), AT(31))})
        self.assertNotIn("REQUESTS", "\n".join(view["rows"]))


SYNTHESES = (
    # (the synthesis written, the box's lines)
    ("결론:\n재시도는 한 번만 한다.\n남은 이견: 없음", [("결론:", "재시도는 한 번만 한다."), ("남은 이견:", "없음")]),
    ("## 종합\n\n**결론:** 재시도는 한 번만 한다.\n- **남은 이견**: 없음", [("결론:", "재시도는 한 번만 한다."), ("남은 이견:", "없음")]),
    # (12-16, the head alone: a list item without a label ends it, so the dissent and the evidence below are the body's)
    ("결론: 재시도는 한 번\n- 단, 충돌이면 두 번\n남은 이견: 없음\n근거: log", [("결론:", "재시도는 한 번")]),
    ("Conclusion: retry once\nDissent: crash path\nBasis: log.md", [("결론:", "retry once"), ("남은 이견:", "crash path"), ("근거:", "log.md")]),
    ("# 종합\n\n재시도는 한 번만 한다.\n\n근거:\n- rq-1a2b3c 답 2", [("종합:", "재시도는 한 번만 한다.")]),
    ("# 종합", []),
)


class WrittenSynthesis(Case):
    """11: the review of #2533's second finding."""

    def test_11_any_form_of_a_written_synthesis(self):
        for summary, lines in SYNTHESES:
            with self.subTest(summary=summary):
                records = three(["partial", "followup", "final"], ["partial", "followup", "final"], summary=summary)
                box, = boxes("74", views_for("74", records), AT(12))
                self.assertEqual(box["mark"], "✓")
                self.assertEqual([(l["label"], l["text"]) for l in box["lines"]], lines)
        # The labels of every language: an English window reads a Korean synthesis, a Korean window an English one (above).
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "en"}):
            records = three(["partial", "followup", "final"], ["partial", "followup", "final"], summary=SYNTHESES[0][0])
            box, = boxes("74", views_for("74", records), AT(12))
        self.assertEqual([(l["label"], l["text"]) for l in box["lines"]], [("conclusion:", "재시도는 한 번만 한다."), ("dissent:", "없음")])
        # `✕` is an automatic summary's without a conclusion alone.
        auto = three(["reject"], ["reject"], summary="결론: -\n남은 이견: [claude] 최종 답 · [codex] 최종 답\n근거: -")
        box, = boxes("74", views_for("74", auto), AT(12))
        self.assertEqual(box["mark"], "✕")

    def test_11_the_popup_carries_it_whole(self):
        summary = SYNTHESES[4][0]
        records = three(["partial", "followup", "final"], ["partial", "followup", "final"], summary=summary)
        box, = boxes("74", views_for("74", records), AT(12))
        self.assertEqual(box["popup"]["synthesis"], summary.splitlines())
        self.assertEqual((box["popup"]["timeline"][-1]["who"]["tag"], box["popup"]["timeline"][-1]["text"]), ("74", "종합 · 재시도는 한 번만 한다."))
        view, = render({"model": model_for("74", views_for("74", records), AT(12)), "popup": 72})
        popup = view["popup"]
        at = popup.index("종합")
        # (one empty row where it has a blank line between paragraphs)
        self.assertEqual(popup[at + 1:at + 7], ["  # 종합", "", "  재시도는 한 번만 한다.", "", "  근거:", "  - rq-1a2b3c 답 2"])
        self.assertTrue(any(re.search(r"\[74\] 종합 · 재시도는 한 번만 한다\.$", row) for row in popup), popup)
        # (The box's lines are not read again over the whole text.)
        self.assertNotIn("결론: 재시도는 한 번만 한다.", popup)


class LowWindowOrder(Case):
    def test_12_the_box_whose_turn_is_this_windows_stays(self):
        # [c2] answered [74]'s older discussion in part (it waits for [74]); [d4]'s newer one waits for [c2]'s first answer.
        older = record("rq-000001", "74", "c2", ["partial"], title="OLD waiting on the opener")
        newer = record("rq-000002", "d4", "c2", [], title="NEW my turn")
        newer["created"] = AT(1)
        model = model_for("c2", views_for("c2", [older], group=False) + views_for("c2", [newer], group=False))
        self.assertEqual([d["title"] for d in model["discussions"]], ["NEW my turn", "OLD waiting on the opener"])
        for height in (11, 13, 15):
            view, = render({"model": model, "height": height})
            text = "\n".join(view["rows"])
            self.assertIn("NEW my turn", text, height)
            self.assertNotIn("OLD waiting", text, height)


# (the synthesis written, the box's lines, the synthesis step's words after `종합 · `, the mark): the supervisor's rule (only what a
# synthesis begins with is read) on the forms of the three reviews of #2537.
ONCE = "재시도는 한 번만 한다."
LABELLED = (
    # The first review's six forms.
    ("## 배경\n재시도 정책이 두 갈래였다.\n\n## 결론\n" + ONCE, [], None),
    ("## 근거\n- 로그에 충돌 2건\n## 결론\n" + ONCE, [("결론:", ONCE), ("근거:", "로그에 충돌 2건")], ONCE),
    ("**결론**\n" + ONCE + "\n\n**남은 이견**\n없음", [("결론:", ONCE), ("남은 이견:", "없음")], ONCE),
    ("결론\n" + ONCE, [("결론:", ONCE)], ONCE),
    ("## 1. 결론\n" + ONCE, [("결론:", ONCE)], ONCE),
    ("***\n" + ONCE, [("종합:", ONCE)], ONCE),
    ("```\n" + ONCE + "\n```", [], None),
    ("---\n" + ONCE, [("종합:", ONCE)], ONCE),
    # (a heading that is no label begins it: nothing is looked for under it)
    ("## 결론 (요약)\n" + ONCE, [], None),
    ("## 최종 결론\n" + ONCE, [], None),
    ("## 결론\n## 배경\n재시도 정책이 두 갈래였다.", [], None),
    ("## 결론\n## 배경\n재시도 정책이 두 갈래였다.\n## 결론\n" + ONCE, [], None),
    ("결론: 첫째 안\n\n결론: 둘째 안", [("결론:", "첫째 안")], "첫째 안"),
    ("## Conclusion\nretry once\n## Dissent\ncrash path", [("결론:", "retry once"), ("남은 이견:", "crash path")], "retry once"),
    ("토론을 마칩니다.\n최종 결론: " + ONCE, [("종합:", "토론을 마칩니다.")], "토론을 마칩니다."),
    ("## 결론\n\n---", [], None),
    # (a value keeps its own marks; only a pair around it all comes off; one list mark off a value under its label)
    ("결론: 2) B안", [("결론:", "2) B안")], "2) B안"),
    ("결론: `a()` 뒤에 `b()`", [("결론:", "`a()` 뒤에 `b()`")], "`a()` 뒤에 `b()`"),
    ("결론: **한 번만**", [("결론:", "한 번만")], "한 번만"),
    ("결론: 한 번\n근거:\n- rq-1a2b3c 판 1 답 2\n- rq-4d5e6f 판 1 답 2", [("결론:", "한 번"), ("근거:", "rq-1a2b3c 판 1 답 2")], "한 번"),
    # The second review's must-fix forms.
    ("> 결론: 세 번 재시도한다. (dd의 주장, 채택 안 함)\n\n## 결론\n" + ONCE, [], None),
    ("## 배경\n```\n결론: PASS\n```\n## 결론\n합의하지 못했다.", [], None),
    ("합의에 이르지 못했다.\n```\n결론: PASS\n```", [("종합:", "합의에 이르지 못했다.")], "합의에 이르지 못했다."),
    ("합의 못 함. 템플릿:\n```\n## 결론\n<여기에 적기>\n```", [("종합:", "합의 못 함. 템플릿:")], "합의 못 함. 템플릿:"),
    ("합의 전\n```\n결론: PASS", [("종합:", "합의 전")], "합의 전"),
    # Its smaller points.
    ("## 각 입장\n- 결론: 세 번\n- 근거: bb\n\n## 결론\n" + ONCE, [], None),
    ("## 결론\n\n**참고 자료**\n- log.md", [("결론:", "참고 자료")], "참고 자료"),
    ("결론: **\n배경 문장", [("결론:", "배경 문장")], "배경 문장"),
    ("**종합:** " + ONCE, [("종합:", ONCE)], ONCE),
    ("출력:\n\n    결론: PASS\n\n결론은 아직 없다.", [("종합:", "출력:")], "출력:"),
    ("    결론: PASS\n\n결론은 아직 없다.", [], None),
    ("결론: " + ONCE + "\n\n## 배경\n재시도 정책이 두 갈래였다.\n\n> 결론: 세 번 (dd)", [("결론:", ONCE)], ONCE),
    ("> dd: 세 번 재시도하자.\n\n" + ONCE, [], None),
    # The third review: a participant's section, a title or a section begins it (nothing stands); `종합` alone is passed by.
    ("## dd의 입장\n결론: 세 번 재시도한다.\n\n## 종합\n결론: 합의하지 못했다.", [], None),
    ("## dd의 입장\n세 번 재시도해야 한다.", [], None),
    ("# 재시도 정책 토론\n결론: 한 번만 한다.", [], None),
    ("## 종합\n결론: 한 번만 한다.", [("결론:", "한 번만 한다.")], "한 번만 한다."),
    ("**종합**\n\n결론: " + ONCE, [("결론:", ONCE)], ONCE),
    ("종합:\n결론: 재시도는 한 번", [("결론:", "재시도는 한 번")], "재시도는 한 번"),
    ("\ufeff## 종합\n결론: " + ONCE, [("결론:", ONCE)], ONCE),
    ("## 결론\n한 번만 한다.", [("결론:", "한 번만 한다.")], "한 번만 한다."),
    ("종합: 한 번만 재시도한다.", [("종합:", "한 번만 재시도한다.")], "한 번만 재시도한다."),
    # (a dash says none and takes nothing: a conclusion so stated looks as the automatic one's does, `✕`)
    ("결론: -\n\ndd는 세 번을 주장했지만 채택하지 않았다.", [], None, "✕"),
    ("결론: —\n\ndd는 세 번을 주장했지만 채택하지 않았다.", [], None, "✕"),
    ("결론: 한 번\n남은 이견: -\n\n두 세션 모두 로그를 확인했다.", [("결론:", "한 번")], "한 번"),
    ("남은 이견: 있음\n근거: log\n\n그 밖의 문장", [("남은 이견:", "있음"), ("근거:", "log")], None),
    # (the `종합:` taken off only with its own pair of marks; indented code under a heading)
    ("종합: **한 번만** 한다.", [("종합:", "**한 번만** 한다.")], "**한 번만** 한다."),
    ("종합: *.log 는 지운다.", [("종합:", "*.log 는 지운다.")], "*.log 는 지운다."),
    ("## 종합\n    결론: PASS", [], None),
    ("## 출력 예시\n    결론: PASS\n\n결론은 아직 없다.", [], None),
    ("결론: 재시도를 늘린다는 안은\n채택하지 않는다.\n남은 이견: 있음", [("결론:", "재시도를 늘린다는 안은")], "재시도를 늘린다는 안은"),
)


class LabelledConclusionOnly(Case):
    """11 (the three reviews of #2537): only what a synthesis begins with is read."""

    def test_11_only_what_it_begins_with_is_read(self):
        for summary, lines, step, *mark in LABELLED:
            with self.subTest(summary=summary):
                records = three(["partial", "followup", "final"], ["partial", "followup", "final"], summary=summary)
                box, = boxes("74", views_for("74", records), AT(12))
                self.assertEqual(box["mark"], (mark or ["✓"])[0])
                self.assertEqual([(l["label"], l["text"]) for l in box["lines"]], lines)
                self.assertEqual(box["popup"]["timeline"][-1]["text"], "종합" + (" · " + step if step else ""))
        with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "en"}):
            records = three(["partial", "followup", "final"], ["partial", "followup", "final"], summary=LABELLED[5][0])
            box, = boxes("74", views_for("74", records), AT(12))
        self.assertEqual([(l["label"], l["text"]) for l in box["lines"]], [("synthesis:", "재시도는 한 번만 한다.")])
        # Drawn: `종합:` for a sentence first, no `결론:`; nothing under the numbers for a heading first; `✕` for `결론: -`.
        sentence, heading, none = (three(["partial", "followup", "final"], ["partial", "followup", "final"], summary=summary)
                                   for summary in ("정책이 두 갈래였다.", "## 배경\n정책이 두 갈래였다.", "결론: -\n\n정책이 두 갈래였다."))
        views = render(*({"model": model_for("74", views_for("74", records), AT(12))} for records in (sentence, heading, none)))
        rows = [[inside(r) for r in box_rows(view["rows"], "DISCUSSION")] for view in views]
        self.assertEqual(rows[0][1:4], ["✓ " + TITLE, "[74]  ─ [c2] [d4]", "종합: 정책이 두 갈래였다."])
        self.assertNotIn("결론:", "\n".join(views[0]["rows"]))
        self.assertEqual(rows[1][1:-1], ["✓ " + TITLE, "[74]  ─ [c2] [d4]"])
        self.assertEqual(rows[2][1:-1], ["✕ " + TITLE, "[74]  ─ [c2] [d4]"])
        self.assertNotIn("정책이", "\n".join(views[1]["rows"] + views[2]["rows"]))

    def test_11_the_popup_keeps_indents(self):
        summary = "결론: 한 번\n\n근거:\n- 로그\n    - 충돌 2건\n\n\n\n끝."
        records = three(["partial", "followup", "final"], ["partial", "followup", "final"], summary=summary)
        view, = render({"model": model_for("74", views_for("74", records), AT(12)), "popup": 72})
        at = view["popup"].index("종합")
        self.assertEqual(view["popup"][at + 1:at + 8], ["  결론: 한 번", "", "  근거:", "  - 로그", "      - 충돌 2건", "", "  끝."])


SOURCE = ROOT / "utilities/session-shell/host.cjs"


def host_run(script, *args):
    done = subprocess.run(["node", "-e", script, str(SOURCE), str(RENDERER), *args], capture_output=True, text=True, timeout=120)
    return done


class PopupPlace(Case):
    def test_13_the_popup_opens_past_the_discussions(self):
        # A long synthesis and a long opening above an ordinary request to answer: the popup opens on the request; a press on the box, on it.
        summary = "결론: 한 번\n" + "\n".join("근거 줄 %d" % n for n in range(60))
        ended = three(["partial", "followup", "final"], ["partial", "followup", "final"], summary=summary)
        model = model_for("74", views_for("74", ended) + [plain()], AT(12))
        script = r"""
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),pv=require(process.argv[2]);
const src=fs.readFileSync(process.argv[1],'utf8'),cut=(a,b)=>src.slice(src.indexOf(a),src.indexOf(b,src.indexOf(a)));
const model=JSON.parse(process.argv[3]),c={panelModel:model,panelView:pv,cellWidth:undefined,cols:120,epoch:0,empty:false,actionLines:[],table:null,
  block:{focused:false,leave(){}},statusPopup:null,statusGeneration:0,resetTableInput(){},heldStop(){},listed:k=>k==='MESSAGES',displayConfiguration:{},statusList:require(require('node:path').join(require('node:path').dirname(process.argv[1]),'status-list.cjs')),tableKind:k=>k,
  rankedRoutes:()=>[],routeFirst:()=>null,askTable(){},queueDisplay(){},blockAction(){},stewardTable(){},stewardAsk(){}};
vm.createContext(c);
vm.runInContext(cut('function messagesListing(','// The status popup is on its list screen')+cut('function openPopup(','// What a routes popup shows')+'this.openPopup=openPopup;this.at=()=>table;',c);
const columns=pv.popupWidth(120,'MESSAGES')-4,body=pv.messagesEntries({model,columns}),rows=body.flatMap(e=>e.rows).map(r=>r.map(p=>p.text).join(''));
const first=rows.findIndex(r=>r.startsWith('  ← [da]'));
assert(first>60,rows.join('\n'));
// (12-22: the popup is a list: its group's name stands on the first row, the request chosen under it)
c.openPopup('MESSAGES');assert.deepEqual([c.at().scroll,c.at().sel],[first-1,'i:rq-aaaaaa'],'a press on the section opens on the requests');
c.openPopup('MESSAGES','discussion:rq-1a2b3c');assert.deepEqual([c.at().scroll,c.at().sel],[0,'h:discussion:rq-1a2b3c'],'a press on the box opens on its discussion');
console.log('ok');
"""
        done = host_run(script, json.dumps(model, ensure_ascii=False))
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        # Every row of the box presses `popup:MESSAGES:discussion:<id>`; a request row `popup:MESSAGES:request:<id>` (12-22).
        view, = render({"model": model})
        rows = box_rows(view["rows"], "DISCUSSION")
        first = view["rows"].index(rows[0])
        for at in range(first, first + len(rows)):
            self.assertEqual({h["action"] for h in view["hits"] if h["row"] == at}, {"popup:MESSAGES:discussion:rq-1a2b3c"}, at)
        request = next(i for i, row in enumerate(view["rows"]) if "← [da]" in row)
        self.assertEqual({h["action"] for h in view["hits"] if h["row"] == request}, {"popup:MESSAGES:request:rq-aaaaaa"})

    def test_13_with_no_request_row_it_opens_at_the_top(self):
        # Messages and no request row: the discussions stay first on screen (one waits for this window's turn).
        messages = [{"way": "←", "who": "[da]", "harness": "codex", "when": "14:0%d" % n, "kind": "message", "text": "메시지 %d" % n,
                     "body": "메시지 %d" % n} for n in range(3)]
        model = {**model_for("c2", views_for("c2", three(["partial", "followup"], ["partial", "followup"]))), "messages": messages}
        model["requests"] = []
        script = r"""
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),pv=require(process.argv[2]);
const src=fs.readFileSync(process.argv[1],'utf8'),cut=(a,b)=>src.slice(src.indexOf(a),src.indexOf(b,src.indexOf(a)));
const model=JSON.parse(process.argv[3]),c={panelModel:model,panelView:pv,cellWidth:undefined,cols:120,epoch:0,empty:false,actionLines:[],table:null,
  block:{focused:false,leave(){}},statusPopup:null,statusGeneration:0,resetTableInput(){},heldStop(){},listed:k=>k==='MESSAGES',displayConfiguration:{},statusList:require(require('node:path').join(require('node:path').dirname(process.argv[1]),'status-list.cjs')),tableKind:k=>k,
  rankedRoutes:()=>[],routeFirst:()=>null,askTable(){},queueDisplay(){},blockAction(){},stewardTable(){},stewardAsk(){}};
vm.createContext(c);
vm.runInContext(cut('function messagesListing(','// The status popup is on its list screen')+cut('function openPopup(','// What a routes popup shows')+'this.openPopup=openPopup;this.at=()=>table;',c);
const body=pv.messagesEntries({model,columns:pv.popupWidth(120,'MESSAGES')-4});
assert(!body.some(e=>/^i:rq-/.test(e.key||'')));
assert(body.flatMap(e=>e.rows).map(r=>r.map(p=>p.text).join('')).some(r=>r.startsWith('  ← [da]')));
c.openPopup('MESSAGES');assert.deepEqual([c.at().scroll,c.at().sel],[0,'h:discussion:rq-1a2b3c'],'messages alone: the popup opens at the top, the discussions first');
console.log('ok');
"""
        done = host_run(script, json.dumps(model, ensure_ascii=False))
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)


class WithTheDirectionBox(Case):
    def test_15_a_direction_box_and_a_discussion_box_in_one_window(self):
        spec = importlib.util.spec_from_file_location("_box_1216_direction", ROOT / "utilities/session_shell_direction_box_1216.test.py")
        direction = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(direction)
        model = direction.model_for([direction.frame_row(direction.OPEN), direction.code_row()])
        mine = model_for("74", views_for("74", three(["partial"], ["partial"])))
        model.update(styles={**direction.STYLES, **STYLES}, discussions=mine["discussions"], requests=mine["requests"])
        work, talk = render({"model": model, "tab": "work"}, {"model": model, "tab": "requests"})
        for view in (work, talk):
            self.assertEqual(tab_row(view["rows"]), "작업 2 ⇄1 │ 소통 ⇄1 │ 기록")
        # The work tab: the direction check's box, pressing its route; no discussion between sessions.
        rows = box_rows(work["rows"], "DISCUSSION")
        self.assertEqual(inside(rows[1]), "⇄ " + direction.TITLE)
        self.assertNotIn(TITLE, "\n".join(work["rows"]))
        at = work["rows"].index(rows[0])
        self.assertEqual({h["action"] for h in work["hits"] if h["row"] == at}, {"popup:ROUTE:" + direction.FRAME})
        # The requests tab: the discussion's box, pressing MESSAGES on it; no direction check.
        rows = box_rows(talk["rows"], "DISCUSSION")
        self.assertEqual(inside(rows[1]), "⇄ " + TITLE)
        self.assertNotIn(direction.TITLE, "\n".join(talk["rows"]))
        at = talk["rows"].index(rows[0])
        self.assertEqual({h["action"] for h in talk["hits"] if h["row"] == at}, {"popup:MESSAGES:discussion:rq-1a2b3c"})


class BoxOnlySection(Case):
    def test_14_a_box_alone_is_the_messages_section(self):
        model = model_for("74", views_for("74", three(["partial", "followup", "final"], ["partial", "followup", "final"])), AT(31))
        # (Both records closed 17 minutes ago: their request rows are gone; the box stays 15 minutes from the deadline.)
        self.assertEqual((len(model["discussions"]), model["requests"], model["messages"]), (1, [], []))
        script = r"""
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),pv=require(process.argv[2]);
const src=fs.readFileSync(process.argv[1],'utf8'),cut=(a,b)=>src.slice(src.indexOf(a),src.indexOf(b,src.indexOf(a)));
const model=JSON.parse(process.argv[3]);
const c={panelModel:model,table:null,block:{summary:()=>null},listed:()=>false,statusDoc:()=>null,boardDoc:()=>null,backlogDoc:()=>null};
vm.createContext(c);
vm.runInContext(cut('const SECTIONS=','const POPUP_KIND')+cut('function sections(','function label(')+'this.sections=sections;',c);
assert.deepEqual([...c.sections()],['NOW','QUESTIONS','MESSAGES']);
c.panelModel={...model,discussions:[]};assert.deepEqual([...c.sections()],['NOW','QUESTIONS']);
console.log('ok');
"""
        done = host_run(script, json.dumps(model, ensure_ascii=False))
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)


if __name__ == "__main__":
    unittest.main()
