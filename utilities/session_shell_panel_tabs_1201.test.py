"""12-01: the side panel's middle is one of three tabs, `작업 N │ 요청 N │ 기록`.

* the tab row stands under NOW: the shown tab bright and bold, the others dim; `요청`'s `N` counts the received requests still open or partial
  (12-02: `작업`'s the route box head's, `session_shell_records_room_1202.test.py`);
* the frame stands alike in every tab: every row from the head to QUESTIONS' end, and RESOURCES, USAGE and the last row on the same rows
  (widths 36, 50, 69; heights 14 to 60; NOW and TITLE on several rows, a tidy notice, no question or three, a backend that sends no usage),
  and a 30-row window leaves the middle eight rows at least, the question and the failure row shown;
* the work tab folds the request zone to three rows at most (its rule with `+N`, one request); the requests tab shows every request in one
  `N REQUESTS` box that scrolls to the last; the records tab shows STATUS, BACKLOG and MEM under QUESTIONS; the head lists neither part;
* a press on a tab's name or on `+N` carries `tab:<name>`, and the host holds the tab and changes it on that press alone;
* the bottom layout and the folded strip take no tab: the same bytes with any tab.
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
  ...(c.usage===false?{quota:[P('5h 12%'),P(' │ '),P('7d 52%')]}:{usage:['claude','codex','opencode'].map(harness=>({harness,parts:[P('7d 52%')]}))})});
const briefOf=c=>()=>(c.questions??1)?{count:c.questions??1,answerable:true,label:'QUESTIONS',
  waits:Array.from({length:c.questions??1},(_,i)=>({word:'answer wait',answerable:true,open:'S4:'+i,line:[P(i?'Which order '+i+'?':'Which order?')]}))}:null;
const out=JSON.parse(require('fs').readFileSync(0,'utf8')).map(c=>{
  const args={width:c.width??36,height:c.height??50,side:c.side??true,fill:true,harness:'codex',model:model(c),state:'working',frame:1,brief:briefOf(c),
    background:'dark',configuration:{theme:'terminal',rule_motion:'off'},folded:c.folded??false,routeScroll:c.scroll??0};
  if(c.tab!==undefined)args.tab=c.tab;
  const v=pv.render(args);
  if(c.lean)return {rows:v.rows.map(r=>r.map(p=>p.text).join(''))};
  return {rows:v.rows.map(r=>r.map(p=>p.text).join('')),parts:v.rows,hits:v.hits,routeArea:v.routeArea,json:JSON.stringify({rows:v.rows,hits:v.hits})};
});
process.stdout.write(JSON.stringify(out));
"""

TABS = ("work", "requests", "records")


def render(*cases):
    done = subprocess.run(["node", "-e", SCRIPT, str(RENDERER)], input=json.dumps(list(cases)),
                          check=True, capture_output=True, text=True, timeout=300)
    return json.loads(done.stdout)


def find(rows, word):
    return next((i for i, row in enumerate(rows) if word in row), -1)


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
            self.assertEqual(view["rows"][at].strip("│ "), "작업 2 │ 요청 2 │ 기록")
            shown = [p for p in parts if p["text"].strip() and p["text"].strip() != "│"]
            self.assertEqual([p["text"] for p in shown], ["작업 2", "요청 2", "기록"])
            for name, part in zip(TABS, shown):
                if name == tab:
                    self.assertTrue(part.get("bold"), tab)
                    self.assertFalse(part.get("dim"), tab)
                else:
                    self.assertTrue(part.get("dim"), (tab, name))
                    self.assertFalse(part.get("bold"), (tab, name))

    def test_count_is_the_requests_to_answer(self):
        # two received (one open, one partial), one received and answered: the answered one is not counted; none to answer: no number.
        views = render({"n": 3, "states": ["open", "partial", "open"]}, {"n": 3, "states": ["answered", "answered", "open"]},
                       {"n": 0})
        self.assertIn("요청 2 │", views[0]["rows"][tab_row(views[0])[0]])
        for view in views[1:]:
            self.assertIn("│ 요청 │", view["rows"][tab_row(view)[0]])

    def test_new_window_shows_work(self):
        view, = render({})
        self.assertTrue(next(p for p in tab_row(view)[1] if p["text"].startswith("작업")).get("bold"))
        self.assertIn("ROUTE", "".join(view["rows"]))


class Frame(unittest.TestCase):
    # 12-02 (review of the tabs): NOW and TITLE on several rows, a tidy notice or no question moved the frame at heights 20 to 33.
    LONG = {"title": "Panel tabs and the frame rows that must stand still in every tab",
            "now": "Gathering the data and comparing the screens across every width and height the person uses, then writing it down"}
    TIDY = "Tidy: three worktrees are merged and can go"
    # (12-02: and messages on two rows in the requests tab, `session_shell_requests_room_1202.test.py`)
    INPUTS = ({}, LONG, {"tidy": TIDY, **LONG}, {"questions": 0, "tidy": TIDY}, {"questions": 0, **LONG}, {"questions": 3, **LONG},
              {"usage": False}, {"long_messages": True, **LONG})

    @staticmethod
    def frame(rows):
        """The frame's rows: the head to QUESTIONS' end (to the tab row without a question), and the foot from RESOURCES or USAGE (or the
        last row) down, with the row it starts on."""
        q = find(rows, "QUESTIONS")
        end = next((i for i in range(q, len(rows)) if "╰" in rows[i]), q) if q >= 0 and "╭" in rows[q] else q
        if end < 0:
            end = find(rows, TAB_ROW)
        foot = next(i for i in range(end + 1, len(rows))
                    if rows[i].strip("│ ").startswith(("RESOURCES", "USAGE", "atlas")) or "⚙" in rows[i])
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
    def test_work_tab_folds_the_request_zone(self):
        for view in render(*({"tab": "work", "width": width, "height": height} for width in (36, 50, 69) for height in (30, 40, 50, 60))):
            rows = view["rows"]
            rule = find(rows, "─ request")
            bottom = next(i for i in range(rule, len(rows)) if "╰" in rows[i])
            self.assertLessEqual(bottom - rule, 3)
            self.assertIn("+16", rows[rule])
            self.assertIn("ans 1", "".join(rows[rule:bottom]))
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
    def test_tab_names_and_the_fold_count_change_the_tab(self):
        view, = render({"tab": "work"})
        at, _ = tab_row(view)
        row = view["rows"][at]
        hits = [h for h in view["hits"] if h["row"] == at]
        for name, word in zip(TABS, ("작업", "요청", "기록")):
            # the word's first cell (a Hangul syllable is two cells wide)
            col = sum(2 if "가" <= c <= "힣" else 1 for c in row[:row.index(word)])
            self.assertIn("tab:" + name, {h["action"] for h in hits if h["left"] <= col <= h["right"]})
        rule = find(view["rows"], "─ request")
        self.assertIn("tab:requests", {h["action"] for h in view["hits"] if h["row"] == rule})
        # a request row still opens MESSAGES
        self.assertIn("popup:MESSAGES", {h["action"] for h in view["hits"] if h["row"] == rule + 1})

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
  panelTab:SOURCE_TAB,displayConfiguration:{rule_motion:'off'},terminalBackground:'',resourcesOpen:false,panelSections:null,
  shownState:()=>'idle',motionSince:()=>0,spinFrame:()=>0,geometry:()=>({side:true}),panelColumns:()=>40,maxHeight:()=>40,
  process:{cwd:()=>dir},expanded:true,cellWidth:undefined,block:{focused:false,summary:()=>null,sent:()=>[]},
  queueDisplay(){queued.push(1);},SECTIONS:[]};
vm.createContext(ctx);vm.runInContext(host,ctx);
const text=()=>ctx.panelViewNow().rows.map(r=>r.map(p=>p.text).join('')).join('\n');
assert(/ROUTE/.test(text())&&!/REQUESTS/.test(text()));
ctx.panelAction('tab:requests');
assert.equal(ctx.panelTab,'requests');assert.equal(ctx.routeScroll,0);assert.equal(queued.length,1);
assert(/5 REQUESTS/.test(text())&&!/ROUTE/.test(text()),text());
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


if __name__ == "__main__":
    unittest.main()
