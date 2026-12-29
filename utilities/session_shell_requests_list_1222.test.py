"""12-22: the MESSAGES popup is a list (the person: "하팅 패널을 열어서 요청 히스토리가 잘 구분이 안되네", then the picked sketch "목록으로").

1. the groups stand in order (what waits for this session's answer, what it waits for, what is finished, the messages), each with its count; a
   group with nothing is not there, and with nothing at all the popup's one `·`;
2. a request is two rows: the way, the other session's number in its harness's color, its title (bold), its state (yellow only where this session
   still has to answer) and its age; then its latest answer, else the first words of its body. A message is one row;
3. ↑↓ move, Enter or a press opens and closes in place; opened, every value the popup showed before is there, behind a bar;
4. a request row pressed on the panel opens the popup on that request, chosen and open; a discussion's box on its discussion;
5. a request longer than the screen is read with PgDn before the choice goes on; the delivery reading under the messages is reached;
6. narrow (24 to 60 cells) no row passes the width and the number and state stay; with no hue the words and the `▶` say it all.

The rows come from the backend's own `request_rows` and `discussion_rows`; the popup, its list and its keys are the host's own functions, cut
from ``host.cjs`` and run in a ``vm`` over the real ``panel-view.cjs`` and ``status-list.cjs``.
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
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SHELL = ROOT / "utilities/session-shell"
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "utilities")]

from fleet import session_panel  # noqa: E402
from fleet.config import ui_text  # noqa: E402

_spec = importlib.util.spec_from_file_location("_list_1222_box", ROOT / "utilities/session_shell_discussion_box_1216.test.py")
box = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(box)

NOW = box.NOW + 40 * 60
WORDS = ("requests_answer requests_wait requests_done requests_messages request_row_open request_row_partial request_row_answered "
         "request_row_replied request_row_mine request_row_theirs request_label_revision request_label_delivery request_label_work "
         "request_label_last request_label_reports popup_status popup_keys popup_unfold popup_fold").split()
WHY = "전달 대기 · 입력창에 글 있음 · 보내거나 지우면 받음"


def request(rid, side, state, minutes, *, title, reports=(), body="", other="c2", delivery="received", **more):
    """One request's view, as `peer_request` hands it to `request_rows` (`minutes` before NOW it last changed)."""
    at = NOW - minutes * 60
    kept = [{"n": n + 1, "revision": 1, "kind": kind, "result": result, "remaining": remaining, "transfer_ref": "tr-%s-r%d" % (rid, n + 1),
             "at": at, "late": False} for n, (kind, result, remaining) in enumerate(reports)]
    record = {"id": rid, "title": title, "created": at, "updated": at, "state": state, "reports": kept, "cancel": None, "sending": [],
              "requester": {**box.E["74" if side == "out" else other], "name": "화면 묶음" if side == "out" else "백로그 감독"},
              "recipient": {**box.E[other if side == "out" else "74"], "name": "백로그 감독" if side == "out" else "화면 묶음"},
              "revisions": [{"n": 1, "label": "", "transfer_ref": "tr-" + rid, "created": at, "state": "current"}], **more}
    rows = {ref: {"state": "received"} for ref in ["tr-" + rid] + [r["transfer_ref"] for r in kept]}
    rows["tr-" + rid] = {"state": delivery}
    return {"record": record, "side": side, "rows": rows, "gone": False, "body": body}


def requests():
    return [
        request("rq-000001", "in", "open", 4, title="패널 간격 넣기", other="c2",
                body="[c2] 감독입니다.\n\n- NOW와 탭 줄 사이에 한 칸 간격을 둡니다.\n- 판정은 [c2]를 거쳐 주세요."),
        request("rq-000002", "in", "partial", 9, title="CI 실패 고치기", other="d4", body="CI가 떨어졌습니다.",
                reports=[("partial", "까닭을 찾음", ""), ("partial", "고쳐서 올림", "CI 확인")]),
        request("rq-000003", "out", "open", 2, title="출판 부탁", other="c2", delivery="unverified", body="출판을 부탁드립니다."),
        request("rq-000004", "out", "final", 11, title="부하 알림 부탁", other="c2", reports=[("final", "부하가 내려왔습니다", "")], body="알려 주세요."),
        request("rq-000005", "in", "final", 12, title="시안 만들기", other="d4", reports=[("final", "시안을 보임", "")], body="시안을 맡아 주세요."),
        request("rq-000006", "out", "rejected", 13, title="설치 부탁", other="f1", reports=[("reject", "범위 밖입니다", "")], body="설치해 주세요.")]


MESSAGES = [{"way": "→", "who": "[d4]", "harness": "codex", "when": "12:17", "kind": "steer", "at": 1, "text": "먼저 볼 것: 부하 값",
             "body": "먼저 볼 것: 부하 값", "delivery": [WHY, "dim", "전달 대기"]},
            {"way": "←", "who": "[c2]", "harness": "claude", "when": "12:26", "kind": "notice", "at": 2, "delivery": None,
             "text": "# 닫는 기준을 전합니다\n고침이 설치됐거나 접기로 정한 그 차례에 닫습니다. 그 밖에는 열어 둡니다. 끝 문장입니다.", "body": "닫는 기준을 전합니다"}]


def model_for(views=None, messages=MESSAGES, discussions=(), **extra):
    views = requests() if views is None else views
    rows = session_panel.request_rows(views, NOW, box.tag_of, doer_of=lambda harness, sid: {"repo": "other-repo" if sid == "s-f1" else "hearting"},
                                      own_repo="hearting")
    for row in rows:
        row["paint"] = {"harness": {"text": row["harness"]}}
    labels = {name: ui_text("fleet.session_panel." + name) for name in WORDS}
    return {"styles": box.STYLES, "colors": 256, "tag": "[74]", "labels": labels, "repo_side": [{"text": "hearting"}], "selected": [{"text": "Opus high"}],
            "session_title": "Panel", "now": "Comparing", "requests": rows, "discussions": list(discussions), "messages": list(messages), **extra}


def cells(text):
    return sum(2 if ord(c) > 0x2e7f else 1 for c in text)


def row(left, right="", width=72):
    """A row of an 80-cell window's popup (72 cells inside): what stands at its left, and at its right end."""
    return left + " " * (width - cells(left) - cells(right)) + right


def head(name, width=72):
    return name + " " + "─" * (width - cells(name) - 1)


HARNESS = r"""
const fs=require('node:fs'),vm=require('node:vm'),path=require('node:path'),assert=require('node:assert/strict');
const dir=process.argv.at(-1),input=JSON.parse(fs.readFileSync(0,'utf8')),src=fs.readFileSync(path.join(dir,'host.cjs'),'utf8'),model=input.model;
const cut=(from,to)=>{const a=src.indexOf(from),b=src.indexOf(to,a+1);assert(a>=0&&b>a,from);return src.slice(a,b);};
const code=[cut('const SECTIONS=','const POPUP_KIND'),cut('const listed=','// 11-18: the width kind'),cut('function tableGuide(kind){','// `as read at'),
  cut('function tableRows(inner){',"// The NOW popup's rows"),cut('function popupNow(){',"// The table's rows as painted parts"),
  cut('function openPopup(name,open','// What a routes popup shows before'),cut('function closePopup(){','// Enter in the NOW popup'),
  cut('function panelAction(action){','// Scroll the route box by'),cut('let popupPressed=false;','// 11-20: a native that does not read the mouse'),
  cut('let tableTail=','function exact(')].join('\n');
const view=require(path.join(dir,'panel-view.cjs')),cellWidth=s=>[...String(s)].reduce((n,c)=>n+(c.codePointAt(0)>0x2e7f?2:1),0);
const text=row=>row.map(p=>String(p.text)).join('');
function host({cols=80,rows=40,lines=[],configuration={},over={}}={}){
  const c={panelView:view,statusList:require(path.join(dir,'status-list.cjs')),backlogBoard:{},boardLine:{},cellAttr:()=>'',cellWidth,Buffer,setTimeout,clearTimeout,
    cols,rows,expanded:true,height:()=>0,selection:1,epoch:0,empty:false,panelModel:{...model,...over},displayConfiguration:configuration,panelBackground:()=>'dark',panelGroundColor:()=>'',
    POPUP_KIND:{ROUTE:'routes'},headed:()=>false,tableKind:()=>'table',sections:()=>['NOW','ROUTE','MESSAGES','MEM'],popupShown:()=>true,label:(n,f)=>model.labels[n]||f,
    statusValue:null,statusPopup:null,popupKeys:{},queueDisplay(){},resetTableInput(){},heldStop(){},boardNote:'',settings:null,popupLayer:null,picking:require(path.join(dir,'selection.cjs')),emit(){},process:{cwd:()=>'/p'},
    block:{focused:false,leave(){},escaped(){}},blockAction(){},askTable(){},schedulePolicyPoll(){},relay:false,fleetView:undefined};
  vm.createContext(c);
  vm.runInContext('let table=null,actionLines=[];'+code+';this.api={get table(){return table},set lines(v){actionLines=v},set layer(v){popupLayer=v},openPopup,closePopup,tableInput,popupNow,popupMouse,panelAction};',c);
  const api=c.api;
  // The popup as the terminal shows it: its rows of text inside the frame, painted parts beside them.
  const frame=()=>{const v=api.popupNow();api.layer=v;const from=v.frame.top-v.top;
    return v.rows.slice(from,from+v.frame.height).map(row=>({text:text(row).trim(),parts:row}));};
  const inside=()=>frame().map(r=>r.text).filter(s=>s.startsWith('│ ')).map(s=>s.slice(2,-1).trimEnd());
  const key=s=>{api.tableInput(Buffer.from(s));return inside();};
  // A press on the screen row a text stands in (SGR report: button 0, down).
  const press=needle=>{const v=api.popupNow();api.layer=v;const i=v.rows.findIndex(r=>text(r).includes(needle));assert(i>=0,needle);
    api.popupMouse(0,v.frame.left+20,v.top+i+1,false);api.popupMouse(0,v.frame.left+20,v.top+i+1,true);return inside();};
  return {c,api,frame,inside,key,press,open(what=''){api.openPopup('MESSAGES',what);api.lines=lines.map(t=>[{text:t,dim:true}]);return inside();}};
}
const DOWN='\x1b[B',UP='\x1b[A',PGDN='\x1b[6~',PGUP='\x1b[5~',out={};
SCENARIO
process.stdout.write(JSON.stringify(out));
"""


class Case(unittest.TestCase):
    maxDiff = None
    language = "ko"

    def setUp(self):
        patcher = mock.patch.dict(os.environ, {"FLEET_NOW_LANG": self.language})
        patcher.start()
        self.addCleanup(patcher.stop)

    def host(self, scenario, model=None):
        done = subprocess.run(["node", "-e", HARNESS.replace("SCENARIO", scenario), str(SHELL)], text=True, capture_output=True, timeout=120,
                              input=json.dumps({"model": model_for() if model is None else model}, ensure_ascii=False))
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)


class List(Case):
    def test_1_the_groups_their_counts_and_the_two_rows(self):
        out = self.host("out.rows=host().open();")["rows"]
        self.assertEqual(out[:21], [
            head("답할 것 2"),
            row("▶ ← [c2] 패널 간격 넣기", "답할 것   4m"),
            "        NOW와 탭 줄 사이에 한 칸 간격을 둡니다.",
            row("  ← [d4] CI 실패 고치기", "일부 답함   9m"),
            "        내 답: 고쳐서 올림",
            "",
            head("기다리는 것 1"),
            row("  → [c2] 출판 부탁", "보냄   2m"),
            "        출판을 부탁드립니다.",
            "",
            head("끝난 것 3"),
            row("  ✕ → [f1] other-repo 설치 부탁", "거절  13m"),
            "        답: 범위 밖입니다",
            row("  ✓ [c2] 부하 알림 부탁", "답 옴  11m"),
            "        답: 부하가 내려왔습니다",
            row("  ✓ [d4] 시안 만들기", "답함  12m"),
            "        내 답: 시안을 보임",
            "",
            head("메시지 2"),
            row("  ← [c2] 닫는 기준을 전합니다", "12:26"),
            row("  → [d4] 먼저 볼 것: 부하 값", "전달 대기  12:17")])

    def test_2_a_group_with_nothing_is_not_there(self):
        views = requests()
        out = self.host("out.rows=host().open();", model_for(views[2:3], messages=[]))["rows"]
        self.assertEqual([r for r in out if "──" in r], [head("기다리는 것 1")])
        out = self.host("out.rows=host().open();", model_for([], messages=MESSAGES[:1]))["rows"]
        self.assertEqual([r for r in out if "──" in r], [head("메시지 1")])
        out = self.host("out.rows=host().open();const h=host();h.open();for(const k of [DOWN,UP,PGDN,PGUP,'\\r'])h.key(k);out.keys=h.inside();",
                        model_for([], messages=[]))
        self.assertEqual((out["rows"][0], out["keys"]), ("·", out["rows"]))

    def test_3_the_looks(self):
        out = self.host(r"""
          const h=host();h.open();const row=needle=>h.frame().find(r=>r.text.includes(needle)).parts,part=(needle,t)=>{const p=row(needle).find(p=>p.text===t);assert(p,needle+' '+t);return [p.foreground,p.bold===true];};
          out.numbers=[part('패널 간격','c2'),part('CI 실패','d4'),part('설치 부탁','f1')].map(p=>p[0]);
          out.titles=[part('패널 간격','패널 간격 넣기'),part('부하 알림','부하 알림 부탁')].map(p=>p[1]);
          out.states=[part('패널 간격','답할 것'),part('CI 실패','일부 답함'),part('출판 부탁','보냄'),part('부하 알림','답 옴'),part('설치 부탁','거절')].map(p=>p[0]);
          const ground=r=>[...new Set(r.parts.filter(p=>p.text.trim()&&!/[│╭╰]/.test(p.text)).map(p=>p.background))];
          const rows=h.frame();out.chosen=rows.filter(r=>r.text.includes('│ ▶')).length;out.grounds=[2,3,4].map(i=>ground(rows[i]));""")
        self.assertEqual(out["numbers"], [209, 147, 153])
        self.assertEqual(out["titles"], [True, True])
        yellow = box.STYLES["lvl_y"]["foreground"]
        self.assertEqual([state == yellow for state in out["states"]], [True, True, False, False, False])
        self.assertEqual(out["states"][4], box.STYLES["lvl_r"]["foreground"])
        self.assertEqual(out["chosen"], 1)
        self.assertEqual(out["grounds"][0], out["grounds"][1])        # both rows of the chosen request stand on its ground
        self.assertNotEqual(out["grounds"][1], out["grounds"][2])

    def test_4_enter_or_a_press_opens_and_closes_in_place(self):
        out = self.host(r"""
          const h=host();out.closed=h.open();out.moved=h.key(DOWN);out.open=h.key('\r');out.again=h.key('\r');
          out.pressed=h.press('부하 알림 부탁');out.sel=h.api.table.sel;out.shut=h.press('부하 알림 부탁');
          h.open();h.key('\r');h.key(DOWN);out.two=h.key('\r').filter(s=>s.includes('│ ')).length;""")
        self.assertEqual(out["again"], out["moved"])
        self.assertEqual(out["moved"][3], row("▶ ← [d4] CI 실패 고치기", "일부 답함   9m"))
        at = out["open"].index("        내 답: 고쳐서 올림")
        self.assertEqual(out["open"][:at + 1], out["moved"][:at + 1])
        self.assertEqual(out["open"][at + 1:at + 8], [
            "    │ 백로그 감독 → 화면 묶음 · rq-000002 REV 1 · 보임",
            "    │ WORK: 일부 답 · LEFT CI 확인",
            "    │ 1 일부 · 까닭을 찾음",
            "    │ 2 일부 · 고쳐서 올림",
            "    │",
            "    │ CI가 떨어졌습니다.",
            ""])
        self.assertEqual(out["open"][at + 7:][:3], out["moved"][at + 1:][:3])        # what stood under it stands under it still
        self.assertEqual(out["sel"], "i:rq-000004")
        self.assertIn("    │ 화면 묶음 → 백로그 감독 · rq-000004 REV 1 · 보임", out["pressed"])
        self.assertFalse([r for r in out["shut"] if "    │" in r])
        self.assertGreater(out["two"], 8)                                             # (one opened stays open while another is)

    def test_5_nothing_the_popup_showed_is_lost(self):
        views = requests()
        views[0]["record"]["revisions"] = [{"n": 1, "label": "", "transfer_ref": "tr-0", "state": "superseded"},
                                           {"n": 2, "label": "간격 두 칸", "transfer_ref": "tr-rq-000001", "state": "current"}]
        views[0]["record"]["title"] = "아주 긴 제목이라서 한 줄에는 다 들어가지 못하고 잘려 나가지만 펼치면 끝까지 다 읽히는 요청의 제목입니다"
        views[0]["body"] += "\n\n| 이름 | 값 |\n|---|---|\n| 가 | 12 |\n\n" + "\n".join("본문 %d번째 줄" % n for n in range(230))
        views.append(request("rq-000007", "out", "cancelled", 5, title="인계 부탁", cancel={"at": NOW - 300, "reason": "일부 해 두고 인계 글로 넘김"}, body="인계해 주세요."))
        model = model_for(views)
        out = self.host(r"""
          for(const width of [36,72,112])out[width]=view.messagesEntries({model,columns:width,cellWidth,open:{has:()=>true}}).map(e=>({key:e.key||'',text:[...e.rows,...(e.more||[])].map(text).join('\n')}));""", model)
        flat = lambda text: "".join(text.replace("│", "").split())  # noqa: E731
        for width, entries in out.items():
            shown = {e["key"]: flat(e["text"]) for e in entries}
            for q in model["requests"]:
                mine = shown["i:" + q["id"]]
                for label, value, _tone in q["details"]:
                    # (a state this session reads in its own words, `답할 것` for `열림`, stands on the head row)
                    if value != q["status"]:
                        self.assertIn(flat(value), mine, (width, q["id"], label))
                self.assertIn(flat(q["title"]), mine)
                self.assertIn(q["age"], mine)
                self.assertIn(q["who"], mine)
                self.assertIn(flat(q.get("repo") or ""), mine)
                for line in q["body"]:
                    self.assertIn(flat(line), mine)
                self.assertEqual(q["body_more"], mine.endswith("…"))
            for m, key in zip(MESSAGES, ("i:m:1:→:[d4]", "i:m:2:←:[c2]")):
                for value in (m["who"], m["when"], m["kind"], m["text"], (m["delivery"] or [""])[0]):
                    self.assertIn(flat(value), shown[key], (width, key))

    def test_6_a_drawn_table_stands_behind_the_bar(self):
        model = model_for(requests()[:1])
        model["requests"][0]["body_parts"] = ["앞 줄", [{"text": "이름"}, {"text": "   값"}], [{"text": "가  "}, {"text": "   12"}], "끝 줄"]
        out = self.host("const h=host();h.open();out.rows=h.key('\\r');", model)["rows"]
        at = out.index("    │ 앞 줄")
        self.assertEqual(out[at:at + 4], ["    │ 앞 줄", "    │ 이름   값", "    │ 가     12", "    │ 끝 줄"])

    def test_6b_a_message_from_a_session_with_no_number(self):
        name = "번호가 없는 아주 긴 이름의 세션"
        model = model_for([], messages=[{**MESSAGES[1], "who": name}])
        out = self.host("const h=host();out.head=h.open()[1];out.open=h.key('\\r');", model)
        self.assertTrue(out["head"].startswith("▶ ← 번호가 없는 아… 닫는 기준을 전합니다"), out["head"])
        self.assertIn("    │ " + name + " · notice", out["open"])

    def test_7_only_an_opened_one_is_laid_out(self):
        out = self.host(r"""const entries=view.messagesEntries({model,columns:72,cellWidth,open:new Set(['i:rq-000002'])});
          out.more=entries.filter(e=>e.more).map(e=>e.key);out.lazy=entries.filter(e=>/^i:/.test(e.key||'')).every(e=>e.lazy===true);""")
        self.assertEqual(out, {"more": ["i:rq-000002"], "lazy": True})


class Opening(Case):
    def test_8_a_request_row_opens_on_its_request(self):
        out = self.host(r"""
          const h=host({rows:30});
          for(const side of [true,false]){
            const v=view.render({width:side?40:100,height:side?44:20,side,fill:side,harness:'claude',model,state:'idle',frame:1,background:'dark',configuration:{theme:'terminal',rule_motion:'off'},folded:false,tab:'requests'});
            const row=v.rows.findIndex(r=>text(r).includes(side?'부하 알림':'CI 실패')),hit=v.hits.filter(x=>x.row===row).map(x=>x.action);
            h.api.panelAction(hit[0]);const rows=h.inside();
            out[side]={hit:[...new Set(hit)],sel:h.api.table.sel,open:[...h.api.table.items],chosen:rows.find(s=>s.startsWith('▶')),bar:rows.filter(s=>s.startsWith('    │')).length};
          }
          h.api.panelAction('popup:MESSAGES');out.plain=[h.api.table.sel,h.api.table.items.size];
          out.gone=[h.open('request:rq-999999')[1],h.api.table.items.size];""")
        self.assertEqual(out["true"]["hit"], ["popup:MESSAGES:request:rq-000004"])
        self.assertEqual((out["true"]["sel"], out["true"]["open"]), ("i:rq-000004", ["i:rq-000004"]))
        self.assertTrue(out["true"]["chosen"].startswith("▶ ✓ [c2] 부하 알림 부탁"), out["true"]["chosen"])
        self.assertGreaterEqual(out["true"]["bar"], 4)
        self.assertEqual((out["false"]["hit"], out["false"]["sel"]), (["popup:MESSAGES:request:rq-000002"], "i:rq-000002"))
        self.assertEqual(out["plain"], ["i:rq-000001", 0])                         # the section's head: the first request, nothing opened
        self.assertTrue(out["gone"][0].startswith("▶ ← [c2]") and out["gone"][1] == 0)  # (a request gone meanwhile: the same)

    def test_9_the_discussion_screen_and_the_rows_under_the_list(self):
        summary = "결론: 한 번\n" + "\n".join("근거 줄 %d" % n for n in range(60))
        ended = box.three(["partial", "followup", "final"], ["partial", "followup", "final"], summary=summary)
        at = box.AT(12)
        shown = box.model_for("74", box.views_for("74", ended), at)
        model = model_for(discussions=shown["discussions"])
        model["requests"] += [r for r in shown["requests"] if r.get("discussion")]
        out = self.host(r"""
          const own=view.messagesEntries({model,columns:72,cellWidth}).find(e=>/^h:discussion:/.test(e.key||''));out.own=own.rows.map(text);out.key=own.key;
          const h=host({rows:22,lines:['미수신 1건 · [d4]','받지 않은 까닭: 입력창에 글 있음']});
          out.first=h.open();
          out.at=h.open('discussion:rq-1a2b3c');out.sel=h.api.table.sel;
          let seen=[...out.at];for(let i=0;i<12;i++)seen=seen.concat(h.key(PGDN));out.seen=seen;
          h.key(PGUP);out.bottom=h.frame().at(-1).text;
          h.open();for(let i=0;i<20;i++)h.key(DOWN);out.end=h.inside();h.key(UP);out.back=h.api.table.sel;
          // Under the native area no box draws the discussion: its request row there opens the popup on the discussion too.
          const v=view.render({width:110,height:24,side:false,fill:false,harness:'claude',model:{...model,requests:model.requests.slice(-2)},state:'idle',frame:1,background:'dark',configuration:{theme:'terminal',rule_motion:'off'},folded:false});
          out.below=[...new Set(v.hits.map(x=>x.action).filter(a=>a.startsWith('popup:MESSAGES:')))];""", model)
        # The popup opens on the first request, its group's name on the first row; the discussion's own request rows are not repeated.
        self.assertTrue(out["first"][0].startswith("답할 것 2 "), out["first"])
        self.assertTrue(out["first"][1].startswith("▶ ← [c2] 패널 간격 넣기"))
        self.assertEqual("\n".join(out["seen"]).count("케언"), 0)
        # A press on the box: the discussion whole from its first row, the list's mark before its title and nothing else changed.
        self.assertEqual((out["key"], out["sel"]), ("h:discussion:rq-1a2b3c",) * 2)
        self.assertEqual(out["at"][0], "▶ " + out["own"][0])
        self.assertEqual(out["at"][1:14], [line.rstrip() for line in out["own"][1:14]])
        # PgDn reads its long text to the end, then goes on through the list to the rows under it.
        for line in out["own"][1:]:
            self.assertIn(line.rstrip(), out["seen"])
        self.assertIn("받지 않은 까닭: 입력창에 글 있음", out["seen"])
        self.assertIn("NOW · ROUTE · MESSAGES · MEM", out["bottom"])
        self.assertIn("받지 않은 까닭: 입력창에 글 있음", out["end"])
        self.assertEqual(out["back"], "i:m:2:←:[c2]")
        self.assertEqual(out["below"], ["popup:MESSAGES:discussion:rq-1a2b3c"])

    def test_10_a_long_request_is_read_to_its_end(self):
        views = requests()
        views[0]["body"] = "\n".join("본문 %d번째 줄" % n for n in range(120))
        out = self.host(r"""
          const h=host({rows:24});h.open('request:rq-000001');let seen=[];const at=[];
          for(let i=0;i<12;i++){seen=seen.concat(h.inside());at.push(h.api.table.sel);h.key(PGDN);}
          out.seen=seen;out.at=at;
          h.open('request:rq-000001');for(let i=0;i<3;i++)h.key(PGDN);h.key(PGUP);h.key(PGUP);h.key(PGUP);out.top=h.inside()[0];
          h.key(PGDN);out.next=h.key(DOWN).find(s=>s.startsWith('▶'));""", model_for(views))
        for n in range(120):
            self.assertIn("    │ 본문 %d번째 줄" % n, out["seen"])
        self.assertGreater(out["at"].count("i:rq-000001"), 5)
        self.assertNotEqual(out["at"][-1], "i:rq-000001")
        self.assertTrue(out["top"].startswith("▶ ← [c2]"), out["top"])
        self.assertTrue(out["next"].startswith("▶ ← [d4]"), out["next"])               # ↓ goes to the next request wherever the reading is

    def test_10b_the_deliveries_own_records_are_read_by_their_key_alone(self):
        out = self.host(r"""
          const h=host();out.read=[];h.c.blockAction=k=>out.read.push(k);
          h.open();h.open('request:rq-000001');out.opened=[...out.read];h.key('r');""")
        self.assertEqual((out["opened"], out["read"]), ([], ["r"]))

    def test_11_an_answer_that_comes_keeps_the_request_chosen_and_open(self):
        later = requests()
        later[1] = request("rq-000002", "in", "final", 0, title="CI 실패 고치기", other="d4", body="CI가 떨어졌습니다.",
                           reports=[("partial", "까닭을 찾음", ""), ("final", "CI 통과", "")])
        model = model_for()
        model["later"] = model_for(later)["requests"]
        out = self.host(r"""const h=host();h.open();h.key(DOWN);h.key('\r');h.c.panelModel={...model,requests:model.later};out.rows=h.inside();out.sel=h.api.table.sel;""", model)
        self.assertEqual(out["sel"], "i:rq-000002")
        self.assertEqual([r.split(" ─")[0] for r in out["rows"] if "──" in r], ["답할 것 1", "기다리는 것 1", "끝난 것 4", "메시지 2"])
        self.assertIn("▶ ✓ [d4] CI 실패 고치기", "\n".join(out["rows"]))
        self.assertIn("    │ 2 최종 · CI 통과", out["rows"])


class Room(Case):
    def test_12_narrow(self):
        views = requests() + [request("rq-000008", "out", "open", 3, title="받지 않은 요청", other="c2", body="본문")]
        model = model_for(views)
        waiting = next(q for q in model["requests"] if q["id"] == "rq-000008")
        waiting.update(status=WHY, status_head="전달 대기", delivery="waiting")
        waiting["details"] = [d if d[0] != "DELIVERY" else [d[0], WHY, d[2]] for d in waiting["details"]]
        out = self.host(r"""
          for(const width of [24,30,36,40,48,56,60]){const entries=view.messagesEntries({model,columns:width,cellWidth,open:{has:()=>true}}),keyed=k=>entries.find(e=>e.key==='i:'+k);
            out[width]={wide:entries.flatMap(e=>[...e.rows,...(e.more||[])]).filter(r=>cellWidth(text(r))>width).map(text),heads:entries.filter(e=>/^i:rq/.test(e.key||'')).map(e=>text(e.rows[0])),
              why:keyed('rq-000008').more.map(text).join(' '),age:text(keyed('rq-000001').rows[0])+keyed('rq-000001').more.map(text).join(' ')};}
          for(const cols of [30,44,60]){const h=host({cols,rows:24});h.open();h.key('\r');out['host'+cols]=h.frame().map(r=>cellWidth(r.text));}""", model)
        for width in ("24", "30", "36", "40", "48", "56", "60"):
            self.assertEqual(out[width]["wide"], [], width)
            heads = "\n".join(out[width]["heads"])
            for word in ("[c2]", "[d4]", "[f1]", "답할 것", "일부 답함", "전달 대기", "보냄", "거절", "답 옴", "답함"):
                self.assertIn(word, heads, width)
            self.assertIn(WHY.replace(" ", ""), out[width]["why"].replace("│", "").replace(" ", ""), width)
            self.assertIn("4m", out[width]["age"], width)                           # (an age the head row had no room for is read opened)
        for cols in ("30", "44", "60"):
            self.assertEqual(len(set(out["host" + cols])), 1, cols)

    def test_13_with_no_hue(self):
        script = r"""
          for(const [name,options] of Object.entries({mono:{configuration:{theme:'mono'}},eight:{over:{colors:8}},none:{over:{colors:256,no_color:true}}})){
            const h=host(options);h.open();const rows=h.key('\r'),painted=h.frame();
            out[name]={rows,reverse:painted.filter(r=>r.text.includes('▶')||r.text.includes('    │ ')).every(r=>r.parts.some(p=>p.reverse)),hues:painted.flatMap(r=>r.parts).filter(p=>Number.isInteger(p.foreground)&&p.foreground>=0).length};}"""
        plain = {**model_for(), "styles": {name: {k: v for k, v in look.items() if k != "foreground"} for name, look in box.STYLES.items()}}
        for name, got in self.host(script, plain).items():
            self.assertTrue(got["rows"][1].startswith("▶ ← [c2] 패널 간격 넣기"), name)
            self.assertIn("답할 것   4m", got["rows"][1])
            self.assertIn("    │ 백로그 감독 → 화면 묶음 · rq-000001 REV 1 · 보임 · claude", got["rows"], name)
            self.assertTrue(got["reverse"], name)
            self.assertEqual(got["hues"], 0, name)


class English(Case):
    language = "en"

    def test_14_the_words_are_the_catalogs(self):
        out = self.host("out.rows=host().open();")["rows"]
        self.assertEqual([r.split(" ─")[0] for r in out if "──" in r], ["To answer 2", "Waiting 1", "Done 3", "Messages 2"])
        text = "\n".join(out)
        for word in ("to answer   4m", "partly answered   9m", "sent   2m", "replied  11m", "answered  12m", "rejected  13m", "My answer: 고쳐서 올림",
                     "Answer: 부하가 내려왔습니다"):
            self.assertIn(word, text)


if __name__ == "__main__":
    unittest.main()
