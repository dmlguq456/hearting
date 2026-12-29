"""12-02: the records tab gets its room, and the work tab its count (the person: "기록에 MEM, Backlog 같은거는 좀 5줄 정도 해도 될지 않을까?
그리고 작업도 개수를 옆에 적어도 될것 같고" · "백로그에 주제 개수 + 세부 task 개수를 다 표시하자" · "메모리는 하나의 기억마다 두줄씩은 쓸 수 있게 해주고").

1. a tall records tab shows five BACKLOG items and five MEM records, a long record on two rows (before: three, three, one row each);
2. the BACKLOG head reads `BACKLOG 39 · 128 ›` (topics · jobs, the backend's `counts.items`); without that count it is the head as before, byte
   for byte, and short of cells it falls back to it;
3. the tab row reads `작업 4 │ 소통 2 │ 기록` (four routes, two requests to answer), `작업` alone with no route, the same text in all three tabs; short of
   cells the work count goes first, and the presses do not overlap;
4. the frame stands on the same rows in every tab with records on two rows;
5. in a low window (18 to 30 rows) the middle does not overflow and gives way in its order (the second rows, the oldest first; MEM's fifth and
   fourth; BACKLOG's), never showing less than the panel before at the same height;
6. a press on a record's second row opens that record's popup;
7. the bottom layout, the folded strip, the settings screen and the work and requests tabs' middles do not change with the records' data.
"""
import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [
        sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"),
        "--direct-run", sys.executable, *sys.orig_argv[1:],
    ])

import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
RENDERER = ROOT / "utilities/session-shell/panel-view.cjs"
HOST = ROOT / "utilities/session-shell/host.cjs"
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]

# The data: routes 4, requests to answer 2, STATUS 5, BACKLOG 39 topics · 128 jobs and eight ranked items, MEM six records (three long).
SCRIPT = r"""
const pv=require(process.argv.at(-1));
const P=text=>({text});
const styles={dim:{dim:true},plain:{},loc_repo:{foreground:253},lvl_g:{foreground:150},lvl_y:{foreground:186},lvl_r:{foreground:217,bold:true},g_blocked:{foreground:217},g_idle:{foreground:250},g_work:{foreground:150},g_work_off:{foreground:108}};
const paint=(h,m)=>({glyph:P('●'),harness:P(h),model_text:P(m),effort:P('high'),ctx:P('52%'),now:'comparing'});
const route=i=>({id:'rt-'+i,title:'Route '+i,shape:'one-shot-owner',kind:'working',state:'working',kind_word:'code',role:'owner',elapsed:'12m',intensity:'quick',paint:paint('claude','Opus'),workers_live:[],stages:[{name:'execute',mark:'●',current:true}]});
const requests=n=>Array.from({length:n},(_,i)=>({id:'rq-'+String(i).padStart(6,'0'),side:'in',state:'open',who:'[b2]',title:'ans '+(i+1),status:'open',age:'2m',kind:'request-in',paint:paint('codex','GPT')}));
const LONG=['The panel tabs are work, requests and records, and switching them never moves the frame rows',
  'In the records tab MEM and BACKLOG show five each and a long memory takes two rows to be read without its popup',
  'Short of rows the second rows fold first, then the counts, and nothing shown before shows less at the same height'];
const MEM=[[LONG[0],'decision','10m'],['Short one','preference','1h'],[LONG[1],'decision','3h'],['Mail is read only','correction','5h'],[LONG[2],'decision','1d'],['PRs in English','preference','2d']]
  .map(([text,kind,age],i)=>({text,kind,age,scope:i%2?'global':'project',tier:i===3?'working':'durable',group:i%2?'work':'guide'}));
const ITEMS=['Fit long titles','Fold the strip','Count the jobs','Keep the frame','Name the tabs','Sixth item','Seventh item','Eighth item']
  .map((text,i)=>({key:'i:'+i,mark:'',text,kind:['fix','task','note','task'][i%4],state:['discuss','ready','waiting',''][i%4],date:'2026-11-'+String(20+i)}));
const backlog=c=>c.backlog==='none'?undefined:{word:'BACKLOG',has_doc:true,total:128,more:c.more===true,
  counts:{fix:20,task:90,note:10,tbd:8,topics:39,...(c.backlog==='old'?{}:{items:128}),...(c.installed===undefined?{}:{installed:c.installed})},items:ITEMS.slice(0,c.items??8)};
const model=c=>({styles,colors:256,tag:'[e9]',repo_side:[P('hearting')],repo:[P('hearting')],selected:[P('Opus high')],context_side:[P('52%')],
  session_title:'Records room',now:'Comparing the records tab',route_count:c.routes??4,route_total:c.routes??4,routes:Array.from({length:c.routes??4},(_,i)=>route(i)),
  ...(c.label?{route_label:c.label}:{}),requests:requests(c.requests??2),
  messages:(c.messages?['Review is ready: the records tab keeps its frame and the second rows fold first','Please check the tab row count and the press areas before the merge','Short of rows the second rows of the oldest messages give way first','The requests tab shows up to five messages and a long one on two rows','ok']:[]).map(text=>({way:'←',who:'[b2]',harness:'codex',when:'09:01',kind:'notice',text,body:text})),
  status_doc:{word:'STATUS',has_doc:true,total:5,items:[]},backlog_doc:backlog(c),memory_items:MEM.slice(0,c.mem??6),
  ...(c.usage===false?{quota:[P('5h 12%'),P(' │ '),P('7d 52%')]}:{usage:['claude','codex','opencode'].map(harness=>({harness,parts:[P('7d 52%')]}))})});
const briefOf=c=>()=>(c.questions??0)?{count:c.questions,answerable:true,label:'QUESTIONS',
  waits:Array.from({length:c.questions},(_,i)=>({word:'answer wait',answerable:true,open:'S4:'+i,line:[P('Which order '+i+'?')]}))}:null;
const out=JSON.parse(require('fs').readFileSync(0,'utf8')).map(c=>{
  const args={width:c.width??36,height:c.height??45,side:c.side??true,fill:true,harness:'claude',model:model(c),state:'working',frame:1,brief:briefOf(c),
    background:'dark',configuration:{theme:'terminal',rule_motion:'off'},folded:c.folded??false};
  if(c.tab!==undefined)args.tab=c.tab;
  if(c.settings)args.settings={index:0,value:pv.defaults};
  args.tabGap=false;   // (12-22: the empty row over the tab row, `session_shell_panel_tab_gap_1222`, is set aside here: with it the panel is the one a row lower without it.)
  const v=pv.render(args),rows=v.rows.map(r=>r.map(p=>p.text).join(''));
  return c.lean?{rows}:{rows,parts:v.rows,hits:v.hits,json:JSON.stringify({rows:v.rows,hits:v.hits})};
});
process.stdout.write(JSON.stringify(out));
"""

TABS = ("work", "requests", "records")
TAB_ROW = re.compile(r"작업( \d+)? │ 소통")
# The panel before this change (v4.89.10), the same data: from this height up it showed BACKLOG 3 and MEM 3, below it MEM 2 (down to 18).
BEFORE_THREE = {(0, 36): 23, (0, 60): 22, (1, 36): 26, (1, 60): 25}
# Its BACKLOG head at 36 cells (`counts.topics` 39, no job count): every part as it was.
OLD_HEAD = [{"text": "│", "dim": False, "role": "frame-state", "foreground": None, "bold": False},
            {"text": " ", "dim": True, "foreground": None, "bold": False},
            {"text": " BACKLOG +39 ", "foreground": 253, "role": "button", "dim": False, "bold": False, "background": 237},
            {"text": " " * 20, "dim": True, "foreground": None, "bold": False},
            {"text": "│", "dim": False, "role": "frame-state", "foreground": None, "bold": False}]


def render(*cases):
    done = subprocess.run(["node", "-e", SCRIPT, str(RENDERER)], input=json.dumps(list(cases)),
                          check=True, capture_output=True, text=True, timeout=600)
    return json.loads(done.stdout)


def find(rows, test):
    return next((i for i, row in enumerate(rows) if (test.search(row) if hasattr(test, "search") else test in row)), -1)


def records(rows):
    """`(backlog items, MEM first rows, MEM second rows)` of a records tab."""
    return (sum(1 for r in rows if r.startswith("│   · ")), sum(1 for r in rows if re.match(r"^│  [◆◇·] ", r)),
            sum(1 for r in rows if re.match(r"^│ {4}\S", r)))


def frame(rows):
    """The frame's rows: the head to QUESTIONS' end (to the tab row without a question) and the foot from USAGE down, with its first row.
    (12-02: the rule under the tab row, `━` under the shown tab, stands in every tab; read as its place, `session_shell_panel_tab_row_mix_1202`.)"""
    at = find(rows, TAB_ROW)
    rows = [row.replace("━", "─") if at >= 0 and i == at + 1 else row for i, row in enumerate(rows)]
    q = find(rows, "QUESTIONS")
    end = next((i for i in range(q, len(rows)) if "╰" in rows[i]), q) if q >= 0 and "╭" in rows[q] else q
    if end < 0:
        end = find(rows, TAB_ROW)
    foot = next(i for i in range(end + 1, len(rows)) if rows[i].strip("│ ").startswith(("USAGE", "claude", "codex", "opencode")) or "⚙" in rows[i])
    return rows[:end + 1], foot, rows[foot:]


class RecordsRoom(unittest.TestCase):
    def test_1_a_tall_records_tab_shows_five_and_five_and_a_long_record_on_two_rows(self):
        for view in render(*({"tab": "records", "width": width, "height": 45} for width in (36, 60))):
            rows = view["rows"]
            items, mem_rows, _second = records(rows)
            self.assertEqual((items, mem_rows), (5, 5), "\n".join(rows))
            for gone in ("Sixth item", "PRs in English"):
                self.assertNotIn(gone, "".join(rows))
            mem = find(rows, re.compile(r"^│ MEM +│$"))
            sizes = []
            for row in rows[mem + 1:]:
                if re.match(r"^│  [◆◇·] ", row):
                    sizes.append(1)
                elif re.match(r"^│ {4}\S", row):
                    sizes[-1] += 1
                else:
                    break
            # the long records (first, third, fifth) take a second row, two cells further in, the rest of the headline (`…` where it goes on);
            # one that fits takes one row
            self.assertEqual([sizes[k] for k in (0, 1, 2, 4)], [2, 1, 2, 2], "\n".join(rows))
            self.assertTrue(rows[mem + 2].rstrip(" │").endswith("…") and "Short one" in rows[mem + 3], "\n".join(rows))

    def test_2_the_backlog_head_counts_topics_and_jobs_and_an_older_backend_keeps_the_head(self):
        new, old, more, narrow = render({"tab": "records"}, {"tab": "records", "backlog": "old"}, {"tab": "records", "more": True},
                                        {"tab": "records", "width": 20, "height": 40})
        at = find(new["rows"], "BACKLOG 39")
        self.assertRegex(new["rows"][at], r"^│ +BACKLOG 39 · 128 +│$")
        button = next(p for p in new["parts"][at] if p.get("role") == "button")
        self.assertEqual(button["text"].strip(), "BACKLOG 39 · 128")
        self.assertEqual((button["foreground"], button["background"]), (253, 237))
        self.assertIn("popup:BACKLOG", {h["action"] for h in new["hits"] if h["row"] == at})
        # A backend that sends no job count: the head as it was, every part.
        self.assertEqual(old["parts"][find(old["rows"], "BACKLOG +39")], OLD_HEAD)
        # A partial read marks both counts; short of cells the head is the topic badge as before.
        self.assertRegex(more["rows"][find(more["rows"], "BACKLOG 39+")], r"^│ +BACKLOG 39\+ · 128\+ +│$")
        self.assertRegex(narrow["rows"][find(narrow["rows"], "BACKLOG +39")], r"^│ +BACKLOG \+39 +│$")

    def test_2_the_jobs_installed_and_not_seen_yet_stand_beside_the_pair(self):
        plain, none, some, tight = render({"tab": "records"}, {"tab": "records", "installed": 0}, {"tab": "records", "installed": 7},
                                          {"tab": "records", "installed": 7, "width": 26})
        self.assertEqual(none["json"], plain["json"])
        at = find(some["rows"], "BACKLOG 39")
        self.assertRegex(some["rows"][at], r"^│ +BACKLOG 39 · 128 +7 installed +│$")
        self.assertTrue(next(part for part in some["parts"][at] if "installed" in part["text"])["dim"])
        self.assertEqual([row for i, row in enumerate(some["rows"]) if i != at], [row for i, row in enumerate(plain["rows"]) if i != at])
        self.assertRegex(tight["rows"][find(tight["rows"], "BACKLOG 39")], r"^│ +BACKLOG 39 · 128 +│$")        # (it gives way first)

    def test_2_the_backend_sends_the_job_count_with_the_topics_and_the_host_passes_it(self):
        from fleet import session_status
        doc = "## A\n### One\n- Job a\n  priority: 1\n- Job b\n### Two\n- Job c\n  priority: 2\n## B\n- Job d\n"
        with tempfile.TemporaryDirectory(prefix="rr") as folder:
            root = Path(folder)
            (root / "backlog.md").write_text(doc, encoding="utf-8")
            with mock.patch.object(session_status, "_root", lambda cwd, now: str(root)):
                backlog = session_status.panel_lists(root, {"path": "", "has_doc": False}, {})["backlog"]
        self.assertEqual((backlog["counts"]["topics"], backlog["counts"]["items"], backlog["total"]), (2, 4, 4))
        # five ranked items at most, from the one reading the entrance and the board share
        many = "## A\n" + "".join("- Job %d\n  priority: %d\n" % (n, n) for n in range(1, 8))
        items, total = session_status.panel_backlog_items(session_status.parse_backlog(many.splitlines()), "")
        self.assertEqual(([i["text"] for i in items], total), (["Job %d" % n for n in range(1, 6)], 7))
        source = HOST.read_text(encoding="utf-8")
        body = source[source.index("function listCounts("):source.index("function listTotal(")]
        script = body + "process.stdout.write(JSON.stringify([listCounts({counts:{fix:1,task:2,note:0,tbd:0,topics:2,items:4}}),listCounts({counts:{fix:1,task:2,note:0,tbd:0,topics:2}})]));"
        done = subprocess.run(["node", "-e", "const BACKLOG_KINDS=['fix','task','note','tbd'],BACKLOG_STATES=['discuss','ready','waiting'];" + script],
                              check=True, capture_output=True, text=True, timeout=60)
        self.assertEqual(json.loads(done.stdout), [{"fix": 1, "task": 2, "note": 0, "tbd": 0, "topics": 2, "items": 4},
                                                   {"fix": 1, "task": 2, "note": 0, "tbd": 0, "topics": 2}])

    def test_3_the_tab_row_counts_the_routes_beside_work(self):
        views = render(*({"tab": tab} for tab in TABS), {"routes": 0}, {"routes": 0, "label": "route 3 ⠏1"}, {"width": 26, "height": 40},
                       {"width": 32, "routes": 12, "requests": 12})
        for tab, view in zip(TABS, views[:3]):
            at = find(view["rows"], TAB_ROW)
            self.assertEqual(view["rows"][at].strip("│ "), "작업 4 │ 소통 2 │ 기록", tab)
            hits = sorted((h["left"], h["right"], h["action"]) for h in view["hits"] if h["row"] == at)
            self.assertEqual([a for _l, _r, a in hits], ["tab:work", "tab:requests", "tab:records"])
            self.assertTrue(all(hits[k][1] < hits[k + 1][0] for k in range(2)), hits)
            row = view["rows"][at]
            # (cells: a Hangul syllable is two wide) the work tab's press reaches its number
            digit = sum(2 if "가" <= c <= "힣" else 1 for c in row[:row.index("4")])
            self.assertTrue(hits[0][0] <= digit <= hits[0][1], hits)
        none, label, narrow, wide = views[3:]
        self.assertEqual(none["rows"][find(none["rows"], TAB_ROW)].strip("│ "), "작업 │ 소통 2 │ 기록")
        self.assertEqual(label["rows"][find(label["rows"], TAB_ROW)].strip("│ "), "작업 3 │ 소통 2 │ 기록")
        self.assertEqual(narrow["rows"][find(narrow["rows"], TAB_ROW)].strip("│ "), "작업 │ 소통 2 │ 기록")    # short of cells the count goes
        self.assertEqual(wide["rows"][find(wide["rows"], TAB_ROW)].strip("│ "), "작업 12 │ 소통 12 │ 기록")
        for view in views:
            self.assertEqual(sum(1 for r in view["rows"] if TAB_ROW.search(r)), 1)

    def test_4_the_frame_stands_alike_in_every_tab_with_records_on_two_rows(self):
        # (12-02: with messages on two rows in the requests tab too, `session_shell_requests_room_1202.test.py`)
        inputs = ({}, {"questions": 1}, {"questions": 3}, {"questions": 1, "usage": False}, {"questions": 1, "messages": True})
        cases = [{"tab": tab, "width": width, "height": height, "lean": True, **given}
                 for given in inputs for width in (36, 50, 69) for height in range(14, 61) for tab in TABS]
        views = render(*cases)
        for i in range(0, len(cases), 3):
            frames = [frame(view["rows"]) for view in views[i:i + 3]]
            for tab, other in zip(TABS[1:], frames[1:]):
                self.assertEqual(frames[0], other, {**cases[i], "tab": tab})

    def test_5_a_low_window_gives_way_in_order_and_never_shows_less_than_before(self):
        cases = [{"tab": "records", "width": width, "height": height, "questions": q} for q in (0, 1) for width in (36, 60) for height in range(18, 31)]
        for case, view in zip(cases, render(*cases)):
            rows, label = view["rows"], case
            self.assertEqual(len(rows), case["height"], label)
            items, mem, second = records(rows)
            # nothing stands past the foot: the middle ends before USAGE (or what is left of it), and its sections come whole and in order
            usage = frame(rows)[1]
            heads = [find(rows, re.compile(r"^│ +" + name)) for name in ("STATUS", "BACKLOG", "MEM")]
            self.assertTrue(0 < heads[0] < heads[1] < heads[2] < usage, (label, rows))
            self.assertTrue(all(i < usage for i, r in enumerate(rows) if r.startswith(("│   · ", "│  ◆", "│  ◇"))), (label, rows))
            # the order: the second rows go first, then MEM's fifth and fourth records, then BACKLOG's fifth and fourth
            if second:
                self.assertEqual((items, mem), (5, 5), (label, rows))
            if mem < 5:
                self.assertEqual(second, 0, (label, rows))
            if items < 5:
                self.assertLessEqual(mem, 3, (label, rows))
            # never less than before at the same height (and as before where it has no more room)
            three = case["height"] >= BEFORE_THREE[(case["questions"], case["width"])]
            self.assertGreaterEqual((items, mem), (3, 3 if three else 2), (label, rows))
            self.assertTrue(items >= 3 and mem >= (3 if three else 2), (label, rows))

    def test_6_a_press_on_a_second_row_opens_that_records_popup(self):
        for view in render(*({"tab": "records", "width": width, "height": 45} for width in (36, 60))):
            rows = view["rows"]
            mem = find(rows, re.compile(r"^│ MEM +│$"))
            record = -1
            for i in range(mem + 1, len(rows)):
                if re.match(r"^│  [◆◇·] ", rows[i]):
                    record += 1
                elif not re.match(r"^│ {4}\S", rows[i]):
                    break
                hits = [h for h in view["hits"] if h["row"] == i]
                self.assertEqual([(h["left"], h["right"], h["action"]) for h in hits], [(2, len(rows[i]) - 3, "popup:MEM:%d" % record)], (i, rows[i]))
            self.assertEqual(record, 4)

    def test_7_the_other_forms_do_not_change_with_the_records_data(self):
        lean = {"items": 3, "mem": 3, "backlog": "old"}
        forms = [{"side": False, "height": 12, "width": 100}, {"folded": True, "height": 50}, {"side": False, "folded": True, "width": 100},
                 {"settings": True, "height": 40}]
        cases = [dict(form, **data) for form in forms for data in ({}, lean)]
        cases += [{"tab": tab, "width": width, "height": height, **data} for tab in ("work", "requests") for width in (36, 60)
                  for height in (18, 30, 45) for data in ({}, lean)]
        views = render(*cases)
        for i in range(0, len(cases), 2):
            a, b = views[i], views[i + 1]
            self.assertEqual(a["json"], b["json"], cases[i])
        bottom = views[0]
        self.assertFalse(any(TAB_ROW.search(r) for r in bottom["rows"]))
        self.assertTrue({"popup:STATUS", "popup:BACKLOG"} <= {h["action"] for h in bottom["hits"] if h["row"] == 1})
        self.assertIn("BACKLOG +39", bottom["rows"][1])     # the folded buttons keep the topic badge


if __name__ == "__main__":
    unittest.main()
