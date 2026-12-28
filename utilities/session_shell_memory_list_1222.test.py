"""12-22: the MEM popup is a list (the person: "팝업 보드쪽 가독성을 높이는 작업은 계속 필요하겠어", then the picked sketch).

1. the records stand by day (today, yesterday, then the date), each day with its count;
2. a record is two rows: its mark, its kind in its group's color, its title, `모든 프로젝트` at the right end of a global one; then what a
   decision chose (green), else how its title goes on, else its body's start;
3. Enter or a press opens one in place: its body in its own line breaks, nothing the head row said said again;
4. the newest 90, read when the popup opens (a panel redraw reads its five as before, no body); until they come the panel's own five stand;
   a store that cannot be read says so;
5. a record pressed on the panel opens the popup on that record, open; the MEM head opens it at the top;
6. at 24 to 80 cells no row passes the width, and what the head row leaves out the opened rows say.

The answers are the backend's own (``session_shell._memory_popup``) over a private store; the popup, its reading, its list and its keys are the
host's own functions, cut from ``host.cjs`` and run in a ``vm`` over the real ``panel-view.cjs`` and ``status-list.cjs``.
"""
import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [
        sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"),
        "--direct-run", sys.executable, *sys.orig_argv[1:],
    ])

import datetime
import json
import sqlite3
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SHELL = ROOT / "utilities/session-shell"
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "utilities")]

import session_shell  # noqa: E402
import tidy_decisions  # noqa: E402
from fleet import session_panel, session_work  # noqa: E402
from fleet.collectors import memory  # noqa: E402
from fleet.config import ui_text  # noqa: E402
from fleet.palette import style_components  # noqa: E402

CWD, HERE, OTHER = "/home/demo/repo", "git:github.com/team/repo", "git:github.com/team/other"
TODAY = datetime.date.today()
COLUMNS = "id tier scope cwd_origin type body headline topics status created injection_flag".split()
STYLES = {key: style_components(key, colors=256, no_color=False) for key in session_shell.PANEL_STYLE_KEYS}
WORDS = "popup_status popup_keys popup_unfold popup_fold mem_today mem_yesterday mem_global mem_answer".split()


def day(back):
    return (TODAY - datetime.timedelta(days=back)).isoformat()


def shown_day(back):
    value = day(back)
    return value[5:] if value[:4] == str(TODAY.year) else value[2:]


def decision(question, answer, options=("켜기", "켜지 않기")):
    return tidy_decisions.decision_body(tidy_decisions.make_payload(
        question, [answer], options=[{"label": option} for option in options], origin={"kind": "message-question"}, asked_at=day(0)))


def cells(text):
    return sum(2 if ord(c) > 0x2e7f else 1 for c in text)


def row(left, right="", width=72):
    return left + " " * (width - cells(left) - cells(right)) + right


def head(name, width=72):
    return name + " " + "─" * (width - cells(name) - 1)


LONG = "창의 화면 내용도 되살아나게 설정을 켤까요? 서버가 재부팅되면 창에 보이던 내용은 사라집니다."
RECORDS = [
    {"id": "d-long", "type": "decision", "tier": "working", "created": day(0),
     "headline": "결정: " + LONG, "body": decision(LONG + "\n\n- 지금: 사라집니다.\n- 켜면: 복원됩니다.", "켜기")},
    {"id": "d-short", "type": "decision", "tier": "durable", "created": day(0), "headline": "결정: 실제 이동을 할까요? → 이동",
     "body": decision("실제 이동을 할까요?", "이동")},
    {"id": "p-named", "type": "preference", "scope": "global", "cwd_origin": OTHER, "created": day(0), "topics": '["field:code"]',
     "headline": "세부 연산은 블록으로 풀어 그리지 말고 간단한 블록과 본문 수식으로 그린다", "body": "사용자 원문: 「간소화해서 그리자」\n\n    들여 쓴 줄"},
    {"id": "f-repeat", "type": "fact", "tier": "working", "created": day(1), "headline": "시험용 서버는 재부팅 뒤 저절로 켜지지 않는다. 손으로…",
     "body": "시험용 서버는 재부팅 뒤 저절로 켜지지 않는다. 손으로 켜고 창 배치를 확인한다.\n둘째 줄도 있다."},
    {"id": "l-one", "type": "lesson", "tier": "", "created": day(3), "headline": "한 줄 기억", "body": "한 줄 기억"}]


HARNESS = r"""
const fs=require('node:fs'),vm=require('node:vm'),path=require('node:path'),assert=require('node:assert/strict');
const dir=process.argv.at(-1),input=JSON.parse(fs.readFileSync(0,'utf8')),src=fs.readFileSync(path.join(dir,'host.cjs'),'utf8'),{model,answer}=input;
const cut=(from,to)=>{const a=src.indexOf(from),b=src.indexOf(to,a+1);assert(a>=0&&b>a,from);return src.slice(a,b);};
const code=[cut('const SECTIONS=','const headed='),cut('function tableGuide(kind){','// `as read at'),
  cut('function tableRows(inner){',"// The NOW popup's rows"),cut('function popupNow(){',"// The table's rows as painted parts"),cut('let fleetAsking=false,','// What the status popup has read'),
  cut('function openPopup(name,open','// What a routes popup shows before'),cut('function closePopup(){','// Enter in the NOW popup'),cut('let popupKeys={};','async function projection()'),
  cut('function panelAction(action){','// Scroll the route box by'),cut('let popupPressed=false;','// 11-20: a native that does not read the mouse'),
  cut('let tableTail=','function exact(')].join('\n');
const view=require(path.join(dir,'panel-view.cjs')),cellWidth=s=>[...String(s)].reduce((n,c)=>n+(c.codePointAt(0)>0x2e7f?2:1),0);
const text=row=>row.map(p=>String(p.text)).join('');
function host({cols=80,rows=60}={}){
  const asked=[],c={panelView:view,statusList:require(path.join(dir,'status-list.cjs')),backlogBoard:{},boardLine:{},cellAttr:()=>'',cellWidth,Buffer,setTimeout,clearTimeout,setImmediate,
    cols,rows,expanded:true,height:()=>0,selection:1,epoch:0,empty:false,panelModel:{...model},displayConfiguration:{},panelBackground:()=>'dark',panelGroundColor:()=>'',
    headed:k=>k==='STATUS'||k==='BOARD',tableKind:()=>'table',sections:()=>['NOW','ROUTE','MESSAGES','MEM'],popupShown:()=>true,label:(n,f)=>model.labels[n]||f,
    statusValue:null,statusPopup:null,statusGeneration:1,statusRoutes:()=>[],statusHeld:()=>null,ownFolder:()=>'',queueDisplay(){},resetTableInput(){},heldStop(){},boardNote:'',settings:null,popupLayer:null,picking:require(path.join(dir,'selection.cjs')),emit(){},
    process:{cwd:()=>input.cwd},readAction:(extra,op)=>new Promise(done=>asked.push({op,...extra,done})),
    block:{focused:false,leave(){},escaped(){}},blockAction(){},schedulePolicyPoll(){},relay:false,fleetView:undefined};
  vm.createContext(c);
  vm.runInContext('let table=null,actionLines=[],tableAsking=false,tableAgain=false;'+code+';this.api={get table(){return table},set layer(v){popupLayer=v},openPopup,closePopup,tableInput,popupNow,popupMouse,panelAction,refreshPopups};',c);
  const api=c.api;
  const frame=()=>{const v=api.popupNow();api.layer=v;const from=v.frame.top-v.top;
    return v.rows.slice(from,from+v.frame.height).map(row=>({text:text(row).trim(),parts:row}));};
  const inside=()=>frame().map(r=>r.text).filter(s=>s.startsWith('│ ')).map(s=>s.slice(2,-1).trimEnd());
  const key=s=>{api.tableInput(Buffer.from(s));return inside();};
  const press=needle=>{const v=api.popupNow();api.layer=v;const i=v.rows.findIndex(r=>text(r).includes(needle));assert(i>=0,needle);
    api.popupMouse(0,v.frame.left+20,v.top+i+1,false);api.popupMouse(0,v.frame.left+20,v.top+i+1,true);return inside();};
  const reply=async(value=answer)=>{asked.at(-1).done(JSON.parse(JSON.stringify(value)));await new Promise(r=>setTimeout(r,5));return inside();};
  return {c,api,asked,frame,inside,key,press,reply,async open(what=''){api.openPopup('MEM',what);return reply();}};
}
const DOWN='\x1b[B',END='\x1b[6~',out={};
(async()=>{
SCENARIO
process.stdout.write(JSON.stringify(out));
})().catch(e=>{console.error(e.stack);process.exit(1);});
"""


class Case(unittest.TestCase):
    maxDiff = None
    language = "ko"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(prefix="mem-list-")
        self.addCleanup(self.tmp.cleanup)
        self.store = Path(self.tmp.name) / "memory"
        self.store.mkdir()
        patcher = mock.patch.dict(os.environ, {"FLEET_NOW_LANG": self.language, "MEM_STORE": str(self.store),
                                               "MEM_WRITE_EVENTS": str(self.store / "write-events.jsonl")})
        patcher.start()
        self.addCleanup(patcher.stop)

    def keep(self, rows):
        """The records of a private store, the first the newest."""
        db = self.store / "memory.db"
        db.unlink(missing_ok=True)
        con = sqlite3.connect(str(db))
        con.execute("CREATE TABLE records (%s)" % ", ".join(COLUMNS))
        base = {"tier": "durable", "scope": "project", "cwd_origin": HERE, "status": "active", "injection_flag": 0, "topics": "[]", "headline": ""}
        con.executemany("INSERT INTO records VALUES (%s)" % ", ".join("?" * len(COLUMNS)),
                        [[{**base, **row}.get(name) for name in COLUMNS] for row in reversed(rows)])
        con.commit()
        con.close()
        memory._newest_cache.clear()
        memory._latest_cache.clear()

    def answer(self):
        return session_shell._memory_popup({"cwd": CWD, "routes": []})

    def panel_items(self):
        rows, _paths = session_work.recent_memory(CWD, session_panel.MEMORY_ITEMS)
        return session_panel.session_memory_items({"memory_recent": [{**row, "headline": row["snippet"]} for row in rows]})

    def host(self, scenario, rows=RECORDS):
        self.keep(rows)
        labels = {name: ui_text("fleet.session_panel." + name) for name in WORDS}
        labels.update(popup_loading=ui_text("fleet.loading"), popup_unread=ui_text("fleet.output.unreadable"))
        given = {"cwd": CWD, "answer": self.answer(), "model": {"styles": STYLES, "colors": 256, "labels": labels, "memory_items": self.panel_items()}}
        done = subprocess.run(["node", "-e", HARNESS.replace("SCENARIO", scenario), str(SHELL)], text=True, capture_output=True, timeout=120,
                              input=json.dumps(given, ensure_ascii=False))
        self.assertEqual(done.returncode, 0, done.stderr)
        return json.loads(done.stdout)


class Reading(Case):
    def test_1_a_decision_as_it_is_kept_gives_its_question_and_its_choice(self):
        self.keep(RECORDS)
        records = {record["id"]: record for record in self.answer()["records"]}
        chosen = records["d-long"]
        self.assertEqual((chosen["lines"][0], chosen["answer"], chosen["lines"][chosen["answer_at"]]), (LONG, "켜기", "고른 답: 켜기"))
        self.assertEqual(chosen["lines"][1:7], ["", "- 지금: 사라집니다.", "- 켜면: 복원됩니다.", "선택지:", "  1. 켜기", "  2. 켜지 않기"])
        self.assertNotIn("answer", records["f-repeat"])
        # A headline that only repeats the body's start is not a second title; one of its own is the title over the body.
        self.assertEqual(len(records["f-repeat"]["lines"]), 2)
        self.assertEqual(records["p-named"]["lines"], [RECORDS[2]["headline"], "사용자 원문: 「간소화해서 그리자」", "", "    들여 쓴 줄"])
        self.assertEqual([(records[key]["group"], records[key]["scope"], records[key]["tier"]) for key in ("p-named", "d-long", "l-one")],
                         [("work", "global", "durable"), ("guide", "project", "working"), ("", "project", "")])

    def test_2_the_newest_ninety_without_a_machines_own(self):
        many = [{"id": "r%03d" % n, "type": "fact", "created": day(n // 40), "body": "기억 %d\n둘째 줄" % n} for n in range(200)]
        machine = {"id": "machine", "type": "herdr-recovery-record", "scope": "global", "created": day(0), "body": "기계 기록"}
        for count in (90, 200):
            self.keep([machine, *many[:count]])
            self.assertEqual([record["id"] for record in self.answer()["records"]], ["r%03d" % n for n in range(90)])

    def test_3_a_redraw_of_the_panel_reads_what_it_read(self):
        self.keep([{"id": "r%d" % n, "type": "fact", "created": day(0), "headline": "머리글", "body": "긴 본문 " * 900} for n in range(120)])
        asked, connect = [], sqlite3.connect

        def watched(*args, **kw):
            con = connect(*args, **kw)
            con.set_trace_callback(asked.append)
            return con
        with mock.patch.object(memory.sqlite3, "connect", watched):
            items = self.panel_items()
        read = [sql for sql in asked if "ORDER BY created" in sql]
        self.assertEqual(len(read), 1, asked)
        self.assertIn("substr(body, 1, %d), id FROM" % (4 * memory.SNIPPET), read[0])   # (no headline, no topics, no whole body)
        self.assertTrue(read[0].rstrip().endswith("LIMIT 5"), read[0])
        self.assertEqual((len(items), "body" in items[0], items[0]["id"], items[0]["day"]), (5, False, "r0", day(0)))
        self.assertLess(len(json.dumps(items, ensure_ascii=False)), 2000)

    def test_3b_a_text_that_is_not_utf8_hides_no_other_record(self):
        self.keep([{"id": "r%d" % n, "type": "fact", "created": day(0), "body": "기억 %d\n둘째 줄" % n} for n in range(3)])
        con = sqlite3.connect(str(self.store / "memory.db"))
        con.execute("UPDATE records SET body=CAST(x'6162ff63640a6566' AS TEXT) WHERE id='r1'")
        con.commit()
        con.close()
        records = self.answer()["records"]
        self.assertEqual([(record["id"], record["lines"]) for record in records],
                         [("r0", ["기억 0", "둘째 줄"]), ("r1", ["ab\ufffdcd", "ef"]), ("r2", ["기억 2", "둘째 줄"])])

    def test_4_long_bodies_fit_the_answer_and_say_where_they_were_cut(self):
        self.keep([{"id": "r%d" % n, "type": "fact", "created": day(0), "body": ("가" * 60 + "\n") * (400 if n % 9 == 0 else 3)} for n in range(90)])
        answer = self.answer()
        self.assertLessEqual(len(json.dumps(answer, ensure_ascii=False).encode()), session_shell.BACKLOG_ANSWER_BYTES)
        self.assertEqual(len(answer["records"]), 90)
        self.assertEqual({len(record["lines"]) for n, record in enumerate(answer["records"]) if n % 9}, {3})     # the short ones are whole
        self.assertTrue(answer["records"][0]["lines"][-1].endswith("…") and len(answer["records"][0]["lines"]) > 50)

    def test_5_a_store_that_cannot_be_read(self):
        (self.store / "memory.db").write_bytes(b"not a database")
        memory._newest_cache.clear()
        self.assertEqual(self.answer(), {"ok": False, "reason": "memory-unreadable"})
        self.assertFalse(session_shell._memory_popup({"cwd": "relative", "routes": []})["ok"])


class List(Case):
    def test_6_the_days_and_the_two_rows(self):
        out = self.host("out.rows=await host().open();")["rows"]
        self.assertEqual(out[:16], [
            head("오늘 3"),
            "▶ ◇ decision    창의 화면 내용도 되살아나게 설정을 켤까요? 서버가 재부…",
            "        고른 답: 켜기",
            "  ◆ decision    실제 이동을 할까요?",
            "        고른 답: 이동",
            row("  ◆ preference  세부 연산은 블록으로 풀어 그리지 말고", "모든 프로젝트"),
            "        간단한 블록과 본문 수식으로 그린다",
            "",
            head("어제 1"),
            "  ◇ fact        시험용 서버는 재부팅 뒤 저절로 켜지지 않는다. 손으로",
            "        켜고 창 배치를 확인한다.",
            "",
            head(shown_day(3) + " 1"),
            "  · lesson      한 줄 기억",
            "↑↓ · Enter 열기 · ←→ 구획 · PgUp/PgDn 읽기 · p 패널 접기 · f Fleet",
            "Esc/Ctrl+] 돌아가기"])

    def test_7_the_looks(self):
        out = self.host(r"""
          const h=host();await h.open();const part=(needle,t)=>{const p=h.frame().find(r=>r.text.includes(needle)).parts.find(p=>p.text===t);assert(p,needle+' '+t);return [p.foreground,p.bold===true];};
          out.kinds=[part('세부 연산','preference'),part('실제 이동','decision'),part('시험용 서버','fact')].map(p=>p[0]);
          out.title=part('실제 이동','실제 이동을 할까요?');out.answer=part('고른 답: 이동','이동')[0];
          out.dim=[part('고른 답: 이동','고른 답: '),part('세부 연산','  모든 프로젝트')].map(p=>p[0]);
          const ground=r=>[...new Set(r.parts.filter(p=>p.text.trim()&&!/[│╭╰]/.test(p.text)).map(p=>p.background))];out.grounds=h.frame().slice(2,5).map(ground);""")
        dim = out["kinds"][2]
        self.assertEqual(out["kinds"], [STYLES["zone_request"]["foreground"], STYLES["zone_dispatch"]["foreground"], dim])
        self.assertEqual((out["title"][1], out["answer"], out["dim"]), (True, STYLES["lvl_g"]["foreground"], [dim, dim]))
        self.assertEqual(out["grounds"][0], out["grounds"][1])        # both rows of the chosen record stand on its ground
        self.assertNotEqual(out["grounds"][1], out["grounds"][2])

    def test_8_enter_or_a_press_opens_and_closes_in_place(self):
        out = self.host(r"""
          const h=host();out.closed=await h.open();out.open=h.key('\r');out.again=h.key('\r');
          out.short=h.press('실제 이동을');out.sel=h.api.table.sel;h.press('실제 이동을');out.named=h.press('세부 연산은');h.press('세부 연산은');out.repeat=h.press('시험용 서버는');""")
        self.assertEqual(out["again"], out["closed"])
        self.assertEqual(out["open"][:3], out["closed"][:3])
        # A title the head row cut stands whole; then the body in its own line breaks and indents.
        self.assertEqual(out["open"][3:15], [
            "    │ 창의 화면 내용도 되살아나게 설정을 켤까요? 서버가 재부팅되면 창에",
            "    │ 보이던 내용은 사라집니다.", "    │", "    │ - 지금: 사라집니다.", "    │ - 켜면: 복원됩니다.", "    │ 선택지:",
            "    │   1. 켜기", "    │   2. 켜지 않기", "    │ 고른 답: 켜기", "    │ 출처: message-question · " + day(0),
            "  ◆ decision    실제 이동을 할까요?", "        고른 답: 이동"])
        # A title the head row says whole is not said again; one it broke goes on behind the bar.
        self.assertEqual(sum("실제 이동을 할까요?" in line for line in out["short"]), 1)
        self.assertEqual((out["sel"], out["short"][5]), ("i:mem:d-short", "    │ 선택지:"))
        at = next(n for n, line in enumerate(out["named"]) if "세부 연산은" in line)
        self.assertEqual(out["named"][at + 1:at + 5], ["    │ 간단한 블록과 본문 수식으로 그린다", "    │ 사용자 원문: 「간소화해서 그리자」", "    │", "    │     들여 쓴 줄"])
        at = next(n for n, line in enumerate(out["repeat"]) if "시험용 서버는" in line)
        self.assertEqual(out["repeat"][at + 1:at + 4], ["    │ 켜고 창 배치를 확인한다.", "    │ 둘째 줄도 있다.", ""])

    def test_9_ninety_are_walked_to_the_end_and_only_an_opened_one_is_laid_out(self):
        many = [{"id": "r%03d" % n, "type": "fact", "created": day(n // 40), "body": "기억 %03d\n둘째 줄" % n} for n in range(200)]
        out = self.host(r"""
          const h=host({rows:36});out.first=(await h.open())[0];for(let i=0;i<40;i++)h.key(END);out.end=h.api.table.sel;out.tail=h.inside();
          const entries=view.memoryEntries({model,records:answer.records,columns:72,cellWidth,open:new Set(['i:mem:r005'])});out.more=entries.filter(e=>e.more).map(e=>e.key);out.count=entries.filter(e=>e.key).length;""", many)
        self.assertEqual((out["first"], out["end"], out["count"], out["more"]), (head("오늘 40"), "i:mem:r089", 90, ["i:mem:r005"]))
        self.assertTrue(any(line.startswith("▶ ◆ fact  기억 089") for line in out["tail"]), out["tail"])

    def test_10_narrow_and_wide(self):
        out = self.host(r"""
          for(const columns of [20,24,32,36,44,52,56,72,112]){const entries=view.memoryEntries({model,records:answer.records,columns,cellWidth,open:{has:()=>true}});
            out[columns]={wide:Math.max(...entries.flatMap(e=>[...e.rows,...(e.more||[])]).map(r=>cellWidth(text(r)))),
              shown:Object.fromEntries(entries.filter(e=>e.key).map(e=>[e.key.slice(6),[e.rows.map(text).join('\n'),(e.more||[]).map(text).join('\n')]]))};}
          for(const cols of [60,80]){const h=host({cols});out['popup'+cols]=await h.open();}""")
        flat = lambda text: "".join(text.replace("│", "").split())  # noqa: E731
        for width in (20, 24, 32, 36, 44, 52, 56, 72, 112):
            got = out[str(width)]
            self.assertLessEqual(got["wide"], width)
            closed, opened = got["shown"]["p-named"]
            self.assertEqual("모든 프로젝트" in closed.split("\n")[0], width >= 45, width)
            self.assertIn("모든프로젝트", flat(closed) + flat(opened))
            for word in ("preference", RECORDS[2]["headline"], "들여 쓴 줄"):      # nothing is lost, whatever the width
                self.assertIn(flat(word), flat(closed.replace("  모든 프로젝트", "")) + flat(opened), width)
            self.assertIn("◆", closed)
        self.assertEqual(out["popup60"][0], head("오늘 3", 52))
        self.assertEqual(out["popup60"][5], row("  ◆ preference  세부 연산은 블록으로", "모든 프로젝트", 52))
        self.assertEqual(out["popup80"][5], row("  ◆ preference  세부 연산은 블록으로 풀어 그리지 말고", "모든 프로젝트"))

    def test_11_other_years_and_no_records(self):
        out = self.host(r"""
          const rows=days=>view.memoryEntries({model,records:days.map((day,i)=>({id:'r'+i,day,kind:'fact',tier:'durable',scope:'project',lines:['a']})),columns:30,cellWidth,now:new Date(2027,0,1,9)}).filter(e=>!e.key).map(e=>text(e.rows[0]||[])).filter(Boolean);
          out.days=rows(['2027-01-01','2026-12-31','2026-12-30','']).map(s=>s.split(' ')[0]);
          out.none=(await (async()=>{const h=host();h.api.openPopup('MEM','');return h.reply({ok:true,kind:'memory',records:[]});})())[0];""")
        self.assertEqual((out["days"], out["none"]), (["오늘", "어제", "26-12-30", "·"], "·"))


class Opening(Case):
    def test_12_the_panels_five_stand_until_the_list_comes(self):
        many = [{"id": "r%03d" % n, "type": "fact", "created": day(0), "body": "기억 %03d\n둘째 줄" % n} for n in range(20)]
        out = self.host(r"""
          const h=host();h.api.openPopup('MEM','');out.reading=h.inside();out.asked=h.asked.map(({op,kind,part,cwd})=>({op,kind,part,cwd}));out.opened=h.key('\r');
          for(let i=0;i<5;i++)h.inside();out.count=h.asked.length;out.whole=await h.reply();
          const f=host();f.api.openPopup('MEM','');f.key('\r');out.failed=await f.reply({ok:false,reason:'memory-unreadable'});""", many)
        self.assertEqual(out["asked"], [{"op": "popup", "kind": "memory", "part": "list", "cwd": CWD}])
        self.assertEqual(out["count"], 1)                                      # (a drawing asks nothing)
        self.assertEqual(out["reading"][0], head("오늘"))                       # (five are not the day's count)
        self.assertEqual(sum("fact" in line for line in out["reading"]), 5)
        self.assertIn("⠏ 불러오는 중", out["reading"])
        self.assertEqual(out["opened"][2], "    │ ⠏ 불러오는 중")
        self.assertEqual((out["whole"][0], sum("fact" in line for line in out["whole"])), (head("오늘 20"), 20))
        self.assertEqual(out["whole"][2], "    │ 둘째 줄")                       # what was opened meanwhile has its body now
        self.assertFalse([line for line in out["whole"] if "불러오는" in line])
        self.assertEqual((out["failed"][2], sum(line == "읽지 못함" for line in out["failed"])), ("    │ 읽지 못함", 1))

    def test_13_a_record_pressed_on_the_panel_opens_on_itself(self):
        out = self.host(r"""
          const v=view.render({width:44,height:44,side:true,fill:true,harness:'claude',model,state:'idle',frame:1,background:'dark',configuration:{theme:'terminal',rule_motion:'off'},folded:false,tab:'records'});
          const act=needle=>{const at=v.rows.findIndex(r=>text(r).includes(needle));assert(at>=0,needle);return v.hits.find(x=>x.row===at).action;};
          const h=host({rows:24});h.api.panelAction(act('시험용 서버'));out.before=[h.api.table.sel,[...h.api.table.items]];const rows=await h.reply();
          out.after=[h.api.table.sel,rows.find(s=>s.startsWith('▶')),rows.includes('    │ 둘째 줄도 있다.')];
          h.api.panelAction(act('MEM '));const top=await h.reply();out.top=[h.api.table.items.size,h.api.table.scroll,top[1]];""")
        self.assertEqual(out["before"], ["i:mem:f-repeat", ["i:mem:f-repeat"]])
        self.assertEqual((out["after"][0], out["after"][1][:18], out["after"][2]), ("i:mem:f-repeat", "▶ ◇ fact        시험", True))
        self.assertEqual(out["top"][:2], [0, 0])
        self.assertTrue(out["top"][2].startswith("▶ ◇ decision    창의"), out["top"])

    def test_14_it_is_read_again_only_when_the_panels_newest_changed(self):
        many = [{"id": "r%03d" % n, "type": "fact", "created": day(0), "body": "기억 %03d\n둘째 줄" % n} for n in range(60)]
        out = self.host(r"""
          const h=host({rows:24});h.api.refreshPopups(h.c.panelModel);await h.open();for(let i=0;i<20;i++)h.key(DOWN);const at=()=>h.inside().findIndex(s=>s.startsWith('▶'));
          h.api.refreshPopups(h.c.panelModel);out.same=h.asked.length;out.at=at();out.sel=h.api.table.sel;
          const more=JSON.parse(JSON.stringify(answer));more.records.unshift({...more.records[0],id:'new'});
          h.api.refreshPopups({...h.c.panelModel,memory_items:[{id:'new'},...h.c.panelModel.memory_items.slice(0,4)]});out.changed=h.asked.length;await h.reply(more);
          out.stays=at();out.still=h.api.table.sel;""", many)
        self.assertEqual((out["same"], out["changed"]), (1, 2))
        self.assertEqual((out["stays"], out["still"]), (out["at"], out["sel"]))   # the record being read stays where it stands


class English(Case):
    language = "en"

    def test_15_the_words_change_and_the_kept_mark_is_still_found(self):
        out = self.host("const h=host();out.rows=await h.open();out.open=h.key('\\r');")
        self.assertEqual((out["rows"][0], out["rows"][8]), (head("Today 3"), head("Yesterday 1")))
        self.assertEqual(out["rows"][2], "        Chosen: 켜기")
        self.assertTrue(out["rows"][5].endswith("  all projects"), out["rows"][5])
        self.assertIn("    │ 고른 답: 켜기", out["open"])


if __name__ == "__main__":
    unittest.main()
