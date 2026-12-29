"""12-01: the side panel's middle is one of three tabs, `작업 N │ 소통 N │ 기록`.

* the tab row stands under NOW: the shown tab bright and bold, the others not dim (12-02: before, dim; the rule under the row,
  `session_shell_panel_tab_row_mix_1202.test.py`); `소통`'s `N` counts the received requests still open or partial (12-02: `작업`'s the
  route box head's, `session_shell_records_room_1202.test.py`);
* the frame stands alike in every tab: every row from the head to QUESTIONS' end (to the rule under the tab row without a question),
  and the rule over RESOURCES or USAGE, RESOURCES, USAGE and the last row on the same rows (widths 36, 50, 69; heights 14 to 60; NOW and
  TITLE on several rows, a tidy notice, no question or three, a backend that sends no usage), and a 30-row window leaves the middle eight
  rows at least, the question and the failure row shown;
* 12-02 (the person: "낮은 창에서 3줄을 내줌"): where it lets the work tab's middle stand larger (12-02, the work tab's boxes: or any tab's, the
  requests standing in their tab alone), the frame's three rows without a word (the empty row under the tab row, the rule under REPO, the
  GIT row's held place) give way to the middle in every tab: four routes alone stand on several rows at 23 to 25 rows, with 17 requests and a
  question at 29 to 31; elsewhere the requests and records tabs are the tabs' before (v4.89.9; with the records and requests tabs' room, the
  tabs right before it on that line) byte for byte, the frame's rows with words stay as they were and no tab's middle shows less;
* the work tab shows no request (12-02; before: its request zone folded to one request and `+N`); the requests tab shows every request in one
  `N REQUESTS` box that scrolls to the last; the records tab shows STATUS, BACKLOG and MEM under QUESTIONS; the head lists neither part;
* a press on a tab's name carries `tab:<name>`, and the host holds the tab and changes it on that press alone; on an English screen
  (`Work 2 │ Talk 2 │ Records`) the row stands where it does and reads and presses alike;
* the bottom layout, the folded strip and the settings screen take no tab: the same bytes with any tab, and the tabs' before's
  (the settings screen's bytes only with any tab: Fleet's allocation/steward rows joined it after the tabs-before baseline).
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
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RENDERER = ROOT / "utilities/session-shell/panel-view.cjs"
HOST = ROOT / "utilities/session-shell/host.cjs"

# The pictures' data: routes 2, requests 17 (2 to answer), a question, a failure, MESSAGES 3, STATUS 3, BACKLOG 3, MEM 4.
SCRIPT = r"""
const pv=require(process.argv[1]);
const P=text=>({text});
const styles={dim:{dim:true},loc_repo:{foreground:253},lvl_g:{foreground:150},lvl_r:{foreground:217,bold:true},g_blocked:{foreground:217},g_idle:{foreground:250}};
const paint=(h,m)=>({glyph:P('●'),harness:P(h),model_text:P(m),effort:P('high'),ctx:P('52%'),now:'comparing'});
const worker=(h,m)=>({kind:'working',role:'worker',stage:'execute',elapsed:'5m',paint:paint(h,m)});
const route=(id,title,shape)=>({id,title,shape,kind:'working',state:'working',kind_word:'code',role:'owner',elapsed:'12m',intensity:'quick',paint:paint('codex','GPT'),workers_live:[],stages:[{name:'execute',mark:'●',current:true}]});
const routes=[{...route('rt-a','Build the panel tabs and compare them','staged'),workers_live:[worker('claude','Sonnet'),worker('codex','GPT')],
  stages:[{name:'plan',mark:'✓'},{name:'execute',mark:'●',current:true},{name:'test',mark:''}]},{...route('rt-b','A short report','one-shot-owner'),zone:'direct'}];
const requests=(n,states)=>Array.from({length:n},(_,i)=>({id:'rq-'+String(i).padStart(6,'0'),side:i<2?'in':'out',state:(states&&states[i])||'open',who:'[b2]',
  title:i<2?'ans '+(i+1):'snd '+(i-1),status:'open',age:'2m',kind:i<2?'request-in':'request-out',paint:paint('codex','GPT')}));
const doc=word=>({word,has_doc:true,total:3,counts:{topics:3},items:['one','two','three'].map((text,i)=>({key:'i:'+i,mark:'·',text,kind:'task',state:'discuss',date:'2026-11-30'}))});
const model=c=>({styles,colors:256,tag:'[e9]',repo_side:[P('hearting')],repo:[P('hearting')],selected:[P('GPT high')],context_side:[P('52%')],
  session_title:c.title??'Panel tabs',now:c.now??'Gathering the data and comparing the screens',tidy_notice:c.tidy,route_count:2,route_total:2,routes,requests:requests(c.n??17,c.states),
  messages:(c.long_messages?['Review is ready: the records tab keeps its frame and the second rows fold first','Please check the tab row count and the press areas before the merge','Short of rows the second rows of the oldest messages give way first','The requests tab shows up to five messages and a long one on two rows','ok']:['ready','waiting for review','started']).map(text=>({way:'←',who:'[b2]',harness:'codex',when:'09:01',kind:'notice',text,body:text})),
  status_doc:doc('STATUS'),backlog_doc:doc('BACKLOG'),
  memory_items:['first rule','second rule','third rule','fourth rule'].map((text,i)=>({text,kind:'decision',scope:'project',tier:'durable',age:i+'h'})),
  warning:'FAILED · check the review',resources:[{host:[P('atlas')],brief:[[P('CPU 34%')],[P('MEM 61%')]]}],
  ...(c.en?{labels:{tab_work:'Work',tab_requests:'Talk',tab_records:'Records'}}:{}),
  ...(c.usage===false?{quota:[P('5h 12%'),P(' │ '),P('7d 52%')]}:{usage:['claude','codex','opencode'].map(harness=>({harness,parts:[P('7d 52%')]}))})});
const briefOf=c=>()=>(c.questions??1)?{count:c.questions??1,answerable:true,label:'QUESTIONS',
  waits:Array.from({length:c.questions??1},(_,i)=>({word:'answer wait',answerable:true,open:'S4:'+i,line:[P(i?'Which order '+i+'?':'Which order?')]}))}:null;
const given=JSON.parse(require('fs').readFileSync(0,'utf8')),models=given.models||{};
// (12-07, panel supervision piece D) The head as it stood before the steward button: its `⚐` (no fixture here is a steward), the
// two cells after it and its press out, the line as long again; the glyph, number and harness are compared as before.
const unflag=r=>{const at=r.findIndex(p=>p.text==='⚐');if(at<0||r[at+1]?.text!==' '||r[at+2]?.text!==' ')return r;
  const out=[...r.slice(0,at),...r.slice(at+3)],line=out.findIndex(p=>/^─+$/.test(p.text));if(line>=0)out[line]={...out[line],text:out[line].text+'───'};return out;};
// 12-18: the document buttons wear the one button shape (their word on the chosen tint, no
// trailing arrow part): trimmed here, and an arrow part dropped, so what is compared is the
// words and their places, not the buttons' dress.
const undress=r=>{const out=[];for(let i=0;i<r.length;i++){const p=r[i];
  if(String(p.text).trim()==='›'){if(String(r[i+1]?.text||'').startsWith('─')){if(out.at(-1)?.text===' ')out[out.length-1]={...out.at(-1),text:'─'};out.push({...p,text:'─'});}else if(out.at(-1)?.text===' ')out.pop();continue;}
  out.push(p.role==='button'?{...p,text:String(p.text).trim()}:p);}return out;};
// 12-18: the digest reads the masked words (the document buttons as their word, the arrow as
// the dash filling its place), so a changed dress alone does not move it.
const maskText=s=>{let r=s.replace(/›/g,'─');
  const seg=r.split('│');
  if(seg.length>2&&seg[1].trim()&&!seg[1].includes('╭')&&!r.includes('NOW')&&(seg[1].includes('hearting')||/STATUS|BACKLOG|─\s+─|…/.test(seg.slice(2).join('│')))){const mid=seg[1].split(/\s+(?:STATUS|BACKLOG)\b/)[0].replace(/…\s*$/,'').trimEnd();r='│'+mid+' │';}
  if(/^│ {9}/.test(r))r=r.replace(/^(│ {9}\S+)[\s\S]*│$/,'$1 … │');
  r=r.replace(/\s*(STATUS|BACKLOG)(?:\s+\+?\d+(?:\s*·\s*\+?\d+\+?)?)?[^│]*/g,' $1').replace(/ ─(?= *│$)/,'').replace(/\s*─+(?= *│$)/,' ').replace(/\s+\S+(?: \S+)* ?…(?= *│$)/,' …').replace(/[↑↓] ?\d+( more)?/g,'↑more');
  return r.replace(/ +(?=│$)/,' ').replace(/─ ─+(?=[╮╯])/g,m=>m.replace(' ','─'));};
// (12-22: a request row's press names its request, `popup:MESSAGES:request:<id>`; the renderers before had the section alone.)
const normHit=h=>['popup:STATUS','popup:BACKLOG'].includes(h.action)?{...h,left:0,right:0}:{...h,action:h.action.replace(/^(popup:MESSAGES):request:.*/,'$1')};
const out=(Array.isArray(given)?given:given.cases).map(c=>{
  const args={width:c.width??36,height:c.height??50,side:c.side??true,fill:true,harness:'codex',model:c.model?models[c.model]:model(c),state:'working',frame:1,brief:briefOf(c),
    background:'dark',configuration:{theme:'terminal',rule_motion:'off'},folded:c.folded??false,routeScroll:c.scroll??0};
  if(c.tab!==undefined)args.tab=c.tab;
  if(c.settings!==undefined)args.settings={index:c.settings,value:{...pv.defaults}};
  args.tabGap=false;   // (12-22: the empty row over the tab row, `session_shell_panel_tab_gap_1222`, is set aside here: with it the panel is the one a row lower without it.)
  const v=pv.render(args);
  const lean={rows:v.rows.map((r,i)=>undress(i?r:unflag(r))),hits:v.hits.filter(h=>h.action!=='steward')};
  if(c.lean)return {rows:lean.rows.map(r=>r.map(p=>p.text).join('')),
    ...(c.digest?{digest:require('crypto').createHash('sha256').update(JSON.stringify({rows:lean.rows.map(r=>maskText(r.map(p=>p.text).join(''))),hits:lean.hits.map(normHit)})).digest('hex'),hits:lean.hits}:{})};
  return {rows:v.rows.map(r=>r.map(p=>p.text).join('')),parts:v.rows,hits:v.hits,routeArea:v.routeArea,json:JSON.stringify({rows:v.rows,hits:v.hits})};
});
process.stdout.write(JSON.stringify(out));
"""

TABS = ("work", "requests", "records")


def render(*cases, renderer=RENDERER, models=None):
    given = {"cases": list(cases), "models": models} if models else list(cases)
    done = subprocess.run(["node", "-e", SCRIPT, str(renderer)], input=json.dumps(given),
                          check=True, capture_output=True, text=True, timeout=300)
    return json.loads(done.stdout)


EMPTY, RULE = re.compile(r"│ +│"), re.compile(r"│ ─+ │")
# 12-02: the rule under the tab row, where the empty row stood (`━` under the shown tab; `session_shell_panel_tab_row_mix_1202.test.py`)
BAR = re.compile(r"│ ─*━+─* *│")


def find(rows, word):
    # 12-02: the tab row ends ` │ 기록` or, on an English screen, ` │ Records` (`session_shell_tab_names_en_1202.test.py`).
    return next((i for i, row in enumerate(rows) if word in row or word == TAB_ROW and " │ Records" in row), -1)


def heads(rows):
    """The section names that lead a row (`│ MEM   ›`, `│ ╭─ 2 ROUTE`)."""
    return {row.strip("│ ╭─0123456789").split(" ")[0] for row in rows}


TAB_ROW = " │ 기록"   # (12-02: `작업` may carry its count, `작업 2 │`)


def tab_row(view):
    at = find(view["rows"], TAB_ROW)
    return at, view["parts"][at]


class TabRow(unittest.TestCase):
    def test_words_and_emphasis(self):
        views = render(*({"tab": tab} for tab in TABS))
        for tab, view in zip(TABS, views):
            at, parts = tab_row(view)
            self.assertGreater(at, find(view["rows"], "NOW"), tab)
            self.assertLess(at, find(view["rows"], "QUESTIONS"), tab)
            self.assertEqual(view["rows"][at].strip("│ "), "작업 2 │ 소통 2 │ 기록")
            # (12-02: each tab's name leads its parts, `소통 ` before its count's `2`; no tab is dim)
            shown = [p for p in parts if p["text"].split(" ")[0] in ("작업", "소통", "기록")]
            self.assertEqual([p["text"].strip() for p in shown], ["작업 2", "소통", "기록"])
            for name, part in zip(TABS, shown):
                self.assertFalse(part.get("dim"), (tab, name))
                self.assertEqual(bool(part.get("bold")), name == tab, (tab, name))

    def test_count_is_the_requests_to_answer(self):
        # two received (one open, one partial), one received and answered: the answered one is not counted; none to answer: no number.
        views = render({"n": 3, "states": ["open", "partial", "open"]}, {"n": 3, "states": ["answered", "answered", "open"]},
                       {"n": 0})
        self.assertIn("소통 2 │", views[0]["rows"][tab_row(views[0])[0]])
        for view in views[1:]:
            self.assertIn("│ 소통 │", view["rows"][tab_row(view)[0]])

    def test_english_names_read_and_press_alike(self):
        # (12-02, the review of the work tab's boxes: on an English screen the backend's labels name the tabs, `Work 2 │ Talk 2 │ Records`;
        # this test's `find` and `TAB_ROW` find that row too, it stands where the Korean one does, the shown tab bold, and a press on each name
        # carries its tab.)
        korean = render(*({"tab": tab} for tab in TABS))
        for tab, view, ko in zip(TABS, render(*({"tab": tab, "en": True} for tab in TABS)), korean):
            at, parts = tab_row(view)
            self.assertEqual(at, tab_row(ko)[0], tab)
            row = view["rows"][at]
            self.assertEqual(row.strip("│ "), "Work 2 │ Talk 2 │ Records")
            shown = [p for p in parts if p["text"].split(" ")[0] in ("Work", "Talk", "Records")]
            self.assertEqual([p["text"].strip() for p in shown], ["Work 2", "Talk", "Records"])
            for name, part in zip(TABS, shown):
                self.assertEqual(bool(part.get("bold")), name == tab, (tab, name))
            hits = [h for h in view["hits"] if h["row"] == at]
            for name, word in zip(TABS, ("Work", "Talk", "Records")):
                self.assertIn("tab:" + name, {h["action"] for h in hits if h["left"] <= row.index(word) <= h["right"]}, (tab, name))

    def test_new_window_shows_work(self):
        view, = render({})
        self.assertTrue(next(p for p in tab_row(view)[1] if p["text"].startswith("작업")).get("bold"))
        self.assertIn("DISPATCH", "".join(view["rows"]))   # (12-02: the work tab's routes in a box per zone)


class Frame(unittest.TestCase):
    # 12-02 (review of the tabs): NOW and TITLE on several rows, a tidy notice or no question moved the frame at heights 20 to 33.
    LONG = {"title": "Panel tabs and the frame rows that must stand still in every tab",
            "now": "Gathering the data and comparing the screens across every width and height the person uses, then writing it down"}
    TIDY = "Tidy: three worktrees are merged and can go"
    # (12-02: and messages on two rows in the requests tab, `session_shell_requests_room_1202.test.py`)
    INPUTS = ({}, LONG, {"tidy": TIDY, **LONG}, {"questions": 0, "tidy": TIDY}, {"questions": 0, **LONG}, {"questions": 3, **LONG},
              {"usage": False}, {"long_messages": True, **LONG})

    @staticmethod
    def frame(rows, end=None):
        """The frame's rows: the head to QUESTIONS' end (to the tab row and the empty row under it without a question), and the foot from
        the rule over RESOURCES or USAGE (or from RESOURCES, USAGE or the last row) down, with the row it starts on. (12-02, review of the
        tabs: the empty row and the rule are the frame's too.) `end`: the head's last row as another tab of the same panel has it (a tab with
        nothing in its middle has empty rows under the tab row whether the frame's own stands or not). (12-02: that empty row is a rule, `━`
        under the shown tab: read as its place.)"""
        at = find(rows, TAB_ROW)
        bar = 0 <= at < len(rows) - 1 and bool(BAR.fullmatch(rows[at + 1]))
        rows = [row.replace("━", "─") if bar and i == at + 1 else row for i, row in enumerate(rows)]
        q = find(rows, "QUESTIONS")
        end = end if end is not None else next((i for i in range(q, len(rows)) if "╰" in rows[i]), q) if q >= 0 and "╭" in rows[q] else q
        if end < 0:
            end = find(rows, TAB_ROW)
            end += 1 if EMPTY.fullmatch(rows[end + 1]) or bar else 0
        foot = next(i for i in range(end + 1, len(rows))
                    if rows[i].strip("│ ").startswith(("RESOURCES", "USAGE", "atlas")) or "⚙" in rows[i])
        foot -= 1 if RULE.fullmatch(rows[foot - 1]) else 0
        return rows[:end + 1], foot, rows[foot:]

    def test_frame_rows_are_the_same_in_every_tab(self):
        cases = [{"tab": tab, "width": width, "height": height, "n": n, "lean": True, **given}
                 for given in self.INPUTS for width in (36, 50, 69) for height in range(14, 61) for n in (17, 2) for tab in TABS]
        views = render(*cases)
        for i in range(0, len(cases), 3):
            frames = [self.frame(view["rows"]) for view in views[i:i + 3]]
            self.assertGreaterEqual(find(views[i]["rows"], TAB_ROW), 0, cases[i])
            if cases[i].get("questions", 1):
                self.assertGreaterEqual(find(views[i]["rows"], "QUESTIONS"), 0, cases[i])
            for tab, other in zip(TABS[1:], frames[1:]):
                self.assertEqual(frames[0], other, {**cases[i], "tab": tab})

    def test_thirty_rows_leave_the_middle_eight(self):
        for view, tab in zip(render(*({"tab": tab, "height": 30} for tab in TABS)), TABS):
            rows = view["rows"]
            box_end = next(i for i in range(find(rows, "QUESTIONS"), len(rows)) if "╰" in rows[i])
            foot = next(i for i, row in enumerate(rows) if i > box_end and ("RESOURCES" in row or "USAGE" in row))
            self.assertGreaterEqual(foot - box_end - 1, 8, tab)
            self.assertIn("answer wait", "".join(rows), tab)
            self.assertIn("FAILED", "".join(rows), tab)


class Tabs(unittest.TestCase):
    def test_work_tab_shows_no_request(self):
        # (12-02, the person: "그 request가 1개만 보일거면 굳이 여기에 왜 넣지..?", then "작업 탭에서 뺌"; before: the request zone folded to three rows)
        for view in render(*({"tab": "work", "width": width, "height": height} for width in (36, 50, 69) for height in (30, 40, 50, 60))):
            rows = view["rows"][find(view["rows"], TAB_ROW) + 1:]
            self.assertEqual(find(rows, "─ request"), -1)
            self.assertFalse(any("ans 1" in row or "snd " in row or "+16" in row or "REQUEST" in row for row in rows), rows)
            self.assertFalse({"MESSAGES", "STATUS", "BACKLOG", "MEM"} & heads(rows))

    def test_requests_tab_reaches_the_seventeenth(self):
        for width in (36, 50, 69):
            first, = render({"tab": "requests", "width": width, "height": 30})
            area = first["routeArea"]
            self.assertIn("17 REQUESTS", first["rows"][area["top"]])
            self.assertGreater(area["max"], 0)
            rows = first["rows"][area["top"]:area["bottom"] + 1]
            self.assertIn("ans 1", rows[1])
            self.assertNotIn("─ request", "".join(rows))
            last, = render({"tab": "requests", "width": width, "height": 30, "scroll": area["max"]})
            self.assertIn("snd 15", "".join(last["rows"]))
            self.assertIn("MESSAGES", heads(last["rows"]))
            self.assertFalse({"ROUTE", "STATUS", "BACKLOG", "MEM"} & heads(last["rows"]))

    def test_records_tab_lists_status_backlog_mem_under_questions(self):
        for width in (36, 50, 69):
            view, = render({"tab": "records", "width": width})
            rows = view["rows"]
            box_end = next(i for i in range(find(rows, "QUESTIONS"), len(rows)) if "╰" in rows[i])
            status, backlog, mem = find(rows, "STATUS 3"), find(rows, "BACKLOG +3"), find(rows, "│ MEM ")
            self.assertEqual(status, box_end + 1)
            self.assertEqual(backlog, status + 1)
            self.assertEqual(mem, backlog + 4)
            self.assertIn("one", rows[backlog + 1])
            self.assertIn("first rule", rows[mem + 1])
            self.assertFalse({"ROUTE", "REQUESTS", "MESSAGES"} & heads(rows))
            actions = {h["action"] for h in view["hits"] if h["row"] in (status, backlog, backlog + 1)}
            self.assertTrue({"popup:STATUS", "popup:BACKLOG", "popup:BACKLOG:i:0"} <= actions, actions)

    def test_head_lists_neither_part_in_any_tab(self):
        for view in render(*({"tab": tab} for tab in TABS)):
            head = view["rows"][:find(view["rows"], TAB_ROW)]
            self.assertFalse(any("STATUS" in row or "BACKLOG" in row for row in head))


class Presses(unittest.TestCase):
    def test_tab_names_change_the_tab(self):
        view, = render({"tab": "work"})
        at, _ = tab_row(view)
        row = view["rows"][at]
        hits = [h for h in view["hits"] if h["row"] == at]
        for name, word in zip(TABS, ("작업", "소통", "기록")):
            # the word's first cell (a Hangul syllable is two cells wide)
            col = sum(2 if "가" <= c <= "힣" else 1 for c in row[:row.index(word)])
            self.assertIn("tab:" + name, {h["action"] for h in hits if h["left"] <= col <= h["right"]})
        # (12-02: the work tab has no request, so no `+N` and no request row to press under the tab row and its rule, a press on which is
        # the tab row's)
        self.assertFalse({h["action"] for h in view["hits"] if h["row"] > at + 1} & {"tab:requests", "popup:MESSAGES"})

    def test_the_host_holds_the_tab_and_a_press_changes_it(self):
        # The host's own `panelViewNow` and `panelAction`, run as they are: a new window draws `work`; a press on a tab's name shows that
        # tab and starts its box at the top; an unknown name and the settings screen change nothing.
        script = r"""
const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert');
const dir=process.argv[1],view=require(dir+'/panel-view.cjs'),src=fs.readFileSync(dir+'/host.cjs','utf8');
const section=(a,b)=>{const i=src.indexOf(a),j=src.indexOf(b,i+a.length);assert(i>=0&&j>i,a);return src.slice(i,j);};
const host=section('function panelViewNow(){','// One beat')+section('function panelAction(','// Scroll the route box');
const P=text=>({text}),queued=[];
const requests=Array.from({length:5},(_,i)=>({id:'rq-'+i,side:i<2?'in':'out',state:'open',who:'[b2]',title:'req '+i,status:'open'}));
const ctx={panelModel:{tag:'[e9]',repo_side:[P('hearting')],selected:[P('Opus 5.5')],now:'Drawing',colors:256,requests,
    routes:[{id:'rt-1',title:'route one',kind:'idle',state:'idle'}],route_count:1,route_total:1},
  panelView:view,settings:undefined,epoch:0,empty:false,stale:null,displayValues:{},sid:'s',harness:'claude',routeScroll:3,
  panelTab:SOURCE_TAB,displayConfiguration:{rule_motion:'off'},terminalBackground:'',panelBackground:()=>'',panelGroundColor:()=>'',resourcesOpen:false,panelSections:null,
  shownState:()=>'idle',motionSince:()=>0,spinFrame:()=>0,geometry:()=>({side:true}),panelColumns:()=>40,maxHeight:()=>40,
  process:{cwd:()=>dir},expanded:true,cellWidth:undefined,block:{focused:false,summary:()=>null,sent:()=>[]},
  queueDisplay(){queued.push(1);},SECTIONS:[]};
vm.createContext(ctx);vm.runInContext(host,ctx);
const text=()=>ctx.panelViewNow().rows.map(r=>r.map(p=>p.text).join('')).join('\n');
assert(/1 DISPATCH/.test(text())&&!/REQUESTS/.test(text()));
ctx.panelAction('tab:requests');
assert.equal(ctx.panelTab,'requests');assert.equal(ctx.routeScroll,0);assert.equal(queued.length,1);
assert(/5 REQUESTS/.test(text())&&!/DISPATCH/.test(text()),text());
ctx.panelAction('tab:records');assert.equal(ctx.panelTab,'records');
ctx.panelAction('tab:nowhere');assert.equal(ctx.panelTab,'records');
ctx.settings={saving:false};ctx.panelAction('tab:work');assert.equal(ctx.panelTab,'records');
console.log('ok');
""".replace("SOURCE_TAB", "'work'")
        done = subprocess.run(["node", "-e", script, str(RENDERER.parent)], capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr + done.stdout)
        source = HOST.read_text(encoding="utf-8")
        self.assertIn("let panelTab='work';", source)
        # only a press changes it: the one assignment besides the declaration is the press's
        self.assertEqual(source.count("panelTab="), 2)


class Untouched(unittest.TestCase):
    def test_bottom_layout_and_folded_strip_take_no_tab(self):
        cases = []
        for width in (36, 50, 69):
            for form in ({"side": False, "height": 12}, {"side": True, "folded": True, "height": 50}, {"side": False, "folded": True}):
                for tab in (None, *TABS):
                    case = {"width": width, **form}
                    if tab:
                        case["tab"] = tab
                    cases.append(case)
        views = render(*cases)
        for i in range(0, len(cases), 4):
            self.assertEqual({v["json"] for v in views[i:i + 4]}, {views[i]["json"]}, cases[i])
        bottom = views[0]
        self.assertTrue({"popup:STATUS", "popup:BACKLOG"} <= {h["action"] for h in bottom["hits"] if h["row"] == 1})
        self.assertNotIn(TAB_ROW, "".join(bottom["rows"]))


# 12-02: the pictures the person chose from (`route_box_quiet_1130`'s four routes, the backend's own presentation): A the routes alone, B with
# 17 requests (2 to answer) and a question.
TABS_BEFORE = "8732bd4ca"   # v4.89.9: the tabs before the frame gave its three rows without a word to the middle
# (12-02, the merge with the records and requests tabs' room and the work tab's count: those changed the tabs themselves, so the three rows
# are measured against the tabs right before them on that line; the forms without tabs stay v4.89.9's.)
BEFORE = "31c970b07"
_QUIET = []


def with_this_tab_row(old):
    """12-02: `old` with this renderer's tab row block, the tab row and the rule under it (`session_shell_panel_tab_row_mix_1202.test.py`): what
    is compared to BEFORE is where the frame's rows go, not the tab row's look."""
    def block(source):
        start = source.index("      if(view.tabs){\n", source.index("const content=title||now"))
        return start, source.index("spacers.add(top.length);top.push([]);}\n", start) + len("spacers.add(top.length);top.push([]);}\n")
    now = RENDERER.read_text(encoding="utf-8")
    (i, j), (a, b) = block(old), block(now)
    # (12-22: the empty row over the tab row is this renderer's alone; these scenes set it aside, `args.tabGap`.)
    gap = "        if(tabGap&&(title||now)){tabGapAt=top.length;top.push([]);}\n"
    assert gap in now[a:b]
    return old[:i] + now[a:b].replace(gap, "") + old[j:]


def pictures(width):
    if not _QUIET:
        sys.path.insert(0, str(ROOT))
        spec = importlib.util.spec_from_file_location("route_box_quiet_1130", ROOT / "utilities/session_shell_route_box_quiet_1130.test.py")
        _QUIET.append(importlib.util.module_from_spec(spec))
        spec.loader.exec_module(_QUIET[0])
    quiet = _QUIET[0]
    a = quiet.model_for(width, quiet.routes())
    paint = {"glyph": {"text": "●"}, "harness": {"text": "codex"}, "model_text": {"text": "GPT"}, "effort": {"text": "high"}, "ctx": {"text": "52%"}}
    requests = [{"id": "rq-%06d" % i, "side": "in" if i < 2 else "out", "state": "open", "who": "[b2]", "status": "open", "age": "2m",
                 "title": "answer the review %d" % (i + 1) if i < 2 else "sent note %d" % (i - 1), "kind": "request-in" if i < 2 else "request-out",
                 "paint": paint} for i in range(17)]
    return {"A%d" % width: a, "B%d" % width: {**a, "requests": requests}}


ROUTE_TOP = re.compile(r"^│ ╭─ (\d+ )?(ROUTE|DIRECT|DISPATCH)\b")
# A request's own row: the mark first (`→ [6c] …`, `✓ → …`); the title's row two cells in is not one.
REQUEST_ROW = re.compile(r"^│ │ [→←✓✕] ")


def without_doc_buttons(rows):
    """12-18: a STATUS/BACKLOG button segment reads as its word (the button shape and the press
    arrow are the dress, not the frame), so the tabs-before comparison says the frame's rows
    kept their words and places."""
    out = []
    for row in rows:
        r = row.replace("›", "─")
        r = re.sub(r"\s*(STATUS|BACKLOG)(?:\s+\+?\d+(?:\s*·\s*\+?\d+\+?)?)?[^│]*", r" \1", r, count=1)
        r = re.sub(r"─+(?= +│$)", "", r)
        # The NOW row's arrow cells are part of its text now (12-18): a cut ending one cell
        # sooner or later is the same words, and a row padded one cell differently is too.
        r = re.sub(r" …(?= *│$)", "…", r)
        r = re.sub(r"\S+…(?= *│$)", "…", r)
        # A wrapped value's continuation row: the NOW row's last line was cut for its arrow
        # (12-18), so its final word reads whole now; the last word of such a row is not compared.
        if re.match(r"│ {9}", r):
            r = re.sub(r"\s+\S+(?= *│$)", " …", r)
        r = re.sub(r" +(?=│$)", " ", r)
        out.append(r)
    return out


def without_the_button_row(rows):
    """The bottom layout's first row (the document buttons stand at its end): masked to its
    repository segment, where the buttons' width now decides how much of the row shows."""
    rows = without_doc_buttons(rows)
    if len(rows) > 1 and rows[1].count("│") >= 2:
        seg = rows[1].split("│")
        mid = re.split(r"\s+(?:STATUS|BACKLOG)\b", seg[1])[0].rstrip()
        mid = re.sub(r"…$", "", mid).rstrip()
        rows = [rows[0], "│" + mid + "│", *rows[2:]]
    return rows


def norm_button_hits(hits):
    # (12-22: a request row's press names its request; the renderers before had the section alone.)
    return [{**h, "left": 0, "right": 0} if h["action"] in ("popup:STATUS", "popup:BACKLOG")
            else {**h, "action": re.sub(r"^(popup:MESSAGES):request:.*", r"\1", h["action"])} for h in hits]


def without_request_rows(rows):
    """The rows but the request rows: 12-01 (the person: "request 형식에 모델명은 제외하게끔 하자. 모델은 바뀔수가 있으니까.
    하네스까지만 쓰면 될것 같네..") the request head names the harness alone, the one intended difference from before."""
    return [row for row in rows if not REQUEST_ROW.match(row)]


def route_box(rows):
    """The route box's rows (its top line to its lower border; 12-02: in the work tab a box per zone, the first one's top line to the last
    one's lower border) and whether its routes stand on several rows (each a `● code(…)` row)."""
    top = next((i for i, row in enumerate(rows) if ROUTE_TOP.match(row)), -1)
    if top < 0:
        return 0, False
    end = next(i for i in range(top + 1, len(rows)) if rows[i].startswith("│ ╰"))
    while end + 1 < len(rows) and ROUTE_TOP.match(rows[end + 1]):
        end = next(i for i in range(end + 2, len(rows)) if rows[i].startswith("│ ╰"))
    return end - top + 1, any(row.startswith("│ │ ● ") for row in rows[top + 1:end])


def route_lines(rows):
    """The rows inside the route boxes that are routes': no zone rule, no request (12-02: the work tab's request rows are not counted)."""
    top, out, zone = next((i for i, row in enumerate(rows) if ROUTE_TOP.match(row)), len(rows)), 0, ""
    for row in rows[top:]:
        named = re.match(r"^│ │ ─ (direct|dispatch|request) ", row)
        if named:
            zone = named.group(1)
        elif row.startswith("│ │ ") and zone != "request":
            out += 1
    return out


def words(rows):
    # (12-02: nor the rule under the tab row, as `Frame.frame` reads it or not)
    return [row for row in rows if not EMPTY.fullmatch(row) and not RULE.fullmatch(row) and not re.fullmatch(r"│ [━─]+ *│", row)]


class LowWindow(unittest.TestCase):
    """12-02 (the person, on the work tab's route box folding to one row a route with empty rows left: "낮은 창에서 3줄을 내줌")."""

    @classmethod
    def setUpClass(cls):
        cls.models = {**pictures(36), **pictures(50)}
        cls.scratch = tempfile.TemporaryDirectory()
        for name, commit in (("before", BEFORE), ("tabs_before", TABS_BEFORE)):
            source = subprocess.check_output(["git", "show", commit + ":utilities/session-shell/panel-view.cjs"], cwd=ROOT, text=True, timeout=10)
            source = with_this_tab_row(source) if name == "before" else source
            setattr(cls, name, Path(cls.scratch.name) / ("panel-view-%s.cjs" % name))
            getattr(cls, name).write_text(source, encoding="utf-8")

    @classmethod
    def tearDownClass(cls):
        cls.scratch.cleanup()

    def draw(self, *cases, renderer=RENDERER):
        return render(*({"lean": True, **case} for case in cases), renderer=renderer, models=self.models)

    def test_four_routes_alone_stand_on_several_rows_at_23_to_25(self):
        # (v4.89.9: seven rows, one a route, and seven to nine empty rows under them; before the tabs 15 and 16 rows on several rows. 12-02, the
        # work tab's boxes: the four routes' one zone a box of its own with no rule, 13, 13 and 15 route rows where the one box had 12, 13, 13.)
        views = self.draw(*({"model": "A36", "questions": 0, "height": height, "tab": "work"} for height in (23, 24, 25)))
        self.assertEqual([route_box(view["rows"]) for view in views], [(15, True), (15, True), (17, True)], "\n".join(views[0]["rows"]))

    def test_with_requests_and_a_question_they_stand_on_several_rows_at_29_to_31(self):
        # (v4.89.9: nine rows, one a route, and eight to ten empty rows under them. 12-02, the work tab's boxes: no request zone, 15 route rows
        # at each height where the box with its request had 12, 13, 13.)
        views = self.draw(*({"model": "B36", "questions": 1, "height": height, "tab": "work"} for height in (29, 30, 31)))
        self.assertEqual([route_box(view["rows"]) for view in views], [(17, True), (17, True), (17, True)], "\n".join(views[0]["rows"]))

    def test_the_frame_gives_its_rows_alike_in_every_tab(self):
        cases = [{"model": key + str(width), "questions": int(key == "B"), "width": width, "height": height, "tab": tab}
                 for key in "AB" for width in (36, 50) for height in range(14, 61) for tab in TABS]
        views, gave = self.draw(*cases), set()
        for i in range(0, len(cases), 3):
            rows = views[i]["rows"]
            end = len(Frame.frame(rows)[0]) - 1
            frames = [Frame.frame(view["rows"], end) for view in views[i:i + 3]]
            for tab, other in zip(TABS[1:], frames[1:]):
                self.assertEqual(frames[0], other, {**cases[i], "tab": tab})
            at = find(rows, TAB_ROW)
            if not EMPTY.fullmatch(rows[at + 1]) and not BAR.fullmatch(rows[at + 1]) and not any(RULE.fullmatch(row) for row in rows[:at]):
                gave.add((cases[i]["model"], cases[i]["height"]))
        self.assertTrue({("A36", 23), ("A36", 24), ("A36", 25), ("B36", 29), ("B36", 30), ("B36", 31)} <= gave, sorted(gave))

    def test_elsewhere_every_tab_is_the_tabs_before_and_the_rows_with_words_stay(self):
        inputs = [{"model": key + str(width), "questions": int(key == "B"), "width": width} for key in "AB" for width in (36, 50)]
        inputs += [{"width": width, **given} for given in Frame.INPUTS for width in (36, 50)]
        heights = range(14, 61)
        cases = [{**given, "height": height, "tab": tab, "digest": True} for given in inputs for height in heights for tab in TABS]
        whole = [route_box(view["rows"])[0] for view in self.draw(*({**given, "height": 90, "tab": "work"} for given in inputs), renderer=self.before)]
        old, new, gave = self.draw(*cases, renderer=self.before), self.draw(*cases), 0
        for i in range(0, len(cases), 3):
            where = {key: value for key, value in cases[i].items() if key in ("model", "width", "height", "title", "tidy", "questions", "usage")}
            folds = route_box(old[i]["rows"])[0] < whole[i // (3 * len(heights))]
            if where.get("model") == "A36" and where["height"] >= 40:
                self.assertFalse(folds, where)
            # the frame's rows with words stay, in their order; only the empty row under the tab row and rules go, three at most
            (head, foot, rest), (head2, _, rest2) = Frame.frame(old[i]["rows"]), Frame.frame(new[i]["rows"])
            self.assertEqual(words(without_doc_buttons(head2 + rest2)), words(without_doc_buttons(head + rest)), where)
            self.assertIn(len(head + rest) - len(head2 + rest2), (0, 1, 2, 3), where)
            given = len(head2 + rest2) < len(head + rest)
            gave += given
            middle = lambda rows: rows[len(Frame.frame(rows)[0]):Frame.frame(rows)[1]]
            # (12-02, the work tab's boxes: its routes stand in a box per zone and the requests in the requests tab alone, so the work tab is no
            # longer the tabs' before; the frame's three rows go where any tab's middle stands larger.)
            if given:
                self.assertTrue(route_lines(middle(new[i]["rows"])) > route_lines(middle(old[i]["rows"]))
                                or any(len(words(middle(new[i + k]["rows"]))) > len(words(middle(old[i + k]["rows"]))) for k in (1, 2)), where)
            else:
                # where they do not go, the requests and records tabs are the tabs' before, byte for byte (rows and presses);
                # the requests tab but its request rows (12-01: the head names the harness alone; 12-22: a press on one names its request)
                self.assertEqual(without_doc_buttons(without_request_rows(new[i + 1]["rows"])),
                                 without_doc_buttons(without_request_rows(old[i + 1]["rows"])), where)
                self.assertEqual(norm_button_hits(new[i + 1]["hits"]), norm_button_hits(old[i + 1]["hits"]), where)
                self.assertEqual(new[i + 2]["digest"], old[i + 2]["digest"], where)
            # and no tab's middle shows fewer rows than before (the work tab's route rows: its request rows are gone on purpose)
            self.assertGreaterEqual(route_lines(middle(new[i]["rows"])), route_lines(middle(old[i]["rows"])), where)
            for tab, was, now in zip(TABS[1:], old[i + 1:i + 3], new[i + 1:i + 3]):
                self.assertGreaterEqual(len(words(middle(now["rows"]))), len(words(middle(was["rows"]))), {**where, "tab": tab})
        self.assertGreater(gave, 0)

    def test_no_tab_form_is_the_tabs_before(self):
        # The bottom layout, the folded strip and the settings screen: the same bytes as v4.89.9's with any tab.
        # (The settings screen gained Fleet's allocation/steward rows after the tabs-before
        # baseline, so its forms keep only their tab-invariance below, not the old bytes.)
        forms = [{"side": False, "height": height} for height in (6, 8, 12, 20)] + [{"side": True, "folded": True, "height": 40},
                 {"side": False, "folded": True, "height": 10}]
        cases = [{**given, **form, "width": width, "digest": True, **({"tab": tab} if tab else {})}
                 for given in ({}, Frame.LONG, {"model": "B36", "questions": 1}) for form in forms for width in (36, 69, 100)
                 for tab in (None, *TABS, "elsewhere")]
        old, new = self.draw(*cases, renderer=self.tabs_before), self.draw(*cases)
        for case, was, now in zip(cases, old, new):
            # (12-01: the request rows are the one intended difference, the head naming the harness alone.
            # 12-18: the bottom layout's button row and the document buttons' dress are the other.)
            mask = without_the_button_row if case.get("side") is False and not case.get("folded") else without_doc_buttons
            self.assertEqual(mask(without_request_rows(now["rows"])), mask(without_request_rows(was["rows"])),
                             {key: value for key, value in case.items() if key not in ("title", "now")})
            self.assertEqual(norm_button_hits(now["hits"]), norm_button_hits(was["hits"]),
                             {key: value for key, value in case.items() if key not in ("title", "now")})
        settings_forms = [{"side": True, "height": 30, "settings": 2}, {"side": True, "height": 12, "settings": 0}]
        settings_cases = [{**given, **form, "width": width, "digest": True, **({"tab": tab} if tab else {})}
                          for given in ({}, Frame.LONG, {"model": "B36", "questions": 1}) for form in settings_forms
                          for width in (36, 69, 100) for tab in (None, *TABS, "elsewhere")]
        drawn = self.draw(*settings_cases)
        tabs_count = len((None, *TABS, "elsewhere"))
        for at in range(0, len(settings_cases), tabs_count):
            first = drawn[at]
            for view in drawn[at:at + tabs_count]:
                self.assertEqual(view["rows"], first["rows"], settings_cases[at])
                self.assertEqual(view["hits"], first["hits"], settings_cases[at])


if __name__ == "__main__":
    unittest.main()
