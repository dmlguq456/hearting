#!/usr/bin/env python3
"""12-24 (the person: "GOAL별로 그 아래에 배치하는 구조로 가야하는 것 같아. 그러면 GOAL는 박스로 둘게 아니라 일종의 헤더의 역할을 해줘야하는거지", then of the two
drawn, "2번 처럼 상자는 넣어야하고, 다만 헤더에 goal이라는 표시 정도는 앞에 달아야지"; then, on the screen itself, "그러면 SHELL은 일단 별도로 두고 라우팅만 GOAL아래에
두도록 개편하자. SHELL은 백로그로 두고"): the work tab's goals are its headings, and the boxes of the window's routes stand under the goal they belong to.

* a heading is `GOAL`, the end state on up to two rows with its supervisor's number, and the person's words; under it that goal's own route boxes
  and direction checks, whose counts are their own; routes of no goal stand under `GOAL 없음`, which is there only with a route under it;
* the other windows' goals follow, one row each; a window with no goal of its own has only those, its route boxes as they were;
* the discussion with the person stands over the headings, SHELL and SCHEDULED after them all, one box each, an empty row apart;
* with no goal anywhere the panel is the same bytes as without the value;
* short of rows: the gaps, the words, the second rows, the others on one row, then the boxes' own ladder; every own goal keeps its row and every
  running route is on screen or counted; at every width nothing passes the frame;
* a press on a heading opens that goal's popup, a press in a box what it opened before.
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
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RENDERER = ROOT / "utilities/session-shell/panel-view.cjs"
STYLES = {"dim": {"dim": True}, "lvl_g": {"foreground": 150}, "loc_repo": {"foreground": 253}, "hb_claude": {"foreground": 209}}

SCRIPT = r"""
const pv=require(process.argv[1]),P=text=>({text});
const paint={glyph:P('●'),harness:P('claude'),model_text:P('Opus'),effort:P('high'),ctx:P('52%'),now:'comparing'};
const given=JSON.parse(require('fs').readFileSync(0,'utf8'));
const cells=s=>[...s].reduce((n,c)=>n+(c.codePointAt(0)>0x2e7f?2:1),0);
process.stdout.write(JSON.stringify(given.cases.map(c=>{
  const routes=(c.routes||[]).map((r,i)=>({id:'rt-'+i,title:'Route '+i,shape:'one-shot-owner',kind:'working',state:'working',kind_word:'code',role:'owner',
    elapsed:'12m',intensity:'quick',paint,workers_live:[],stages:[{name:'execute',mark:'●',current:true}],zone:'dispatch',...r}));
  const count=routes.filter(r=>r.state!=='done').length;
  const model={labels:{},styles:given.styles,colors:256,tag:'[e9]',repo_side:[P('hearting')],repo:[P('hearting')],selected:[P('Opus high')],context_side:[P('52%')],
    session_title:'Headings',now:'Comparing',route_count:count,route_total:count,routes,requests:[],messages:[],memory_items:[],
    shells:(c.shells||[]).map((s,i)=>({state:'running',mark:'⠋',mark_key:'g_spin',name:'Shell '+i,kind:'background',detail:'make x'+i,time:'2m',lines:[],...s})),
    scheduled:(c.scheduled||[]).map((s,i)=>({state:'scheduled',mark:'◷',name:'Timer '+i,when:'18:00',word:'scheduled',...s})),
    directions:c.directions||[],directions_open:(c.directions||[]).length,...(c.goals?{goals:c.goals}:{}),...(c.labels?{labels:c.labels}:{})};
  const v=pv.render({width:c.width||54,height:c.height||52,side:c.side??true,fill:true,harness:'claude',model,state:'idle',frame:1,brief:()=>null,cellWidth:cells,
    background:'dark',configuration:{theme:'terminal',rule_motion:'off'},routeScroll:c.scroll||0,...(c.tab?{tab:c.tab}:{})});
  return {rows:v.rows.map(r=>r.map(p=>p.text).join('')),widths:v.rows.map(r=>cells(r.map(p=>p.text).join(''))),parts:v.rows,hits:v.hits,area:v.routeArea};
})));
"""
END = "Everything the window does stands under the goal the person gave it"
A = {"id": "a", "end": END, "said": "Put the goal on the panel", "own": {"tag": "74", "key": "hb_claude"}}
B = {"id": "b", "end": "Memory reaches", "said": "Check the memory", "own": {"tag": "cf", "key": "hb_claude"}}
C = {"id": "c", "end": "Say it once", "run": 3, "own": {"tag": "52", "key": "hb_claude"}}
D = {"id": "d", "end": "Pages arrive", "run": 0}


def render(*cases):
    done = subprocess.run(["node", "-e", SCRIPT, str(RENDERER)], input=json.dumps({"cases": cases, "styles": STYLES}), capture_output=True,
                          text=True, timeout=120)
    if done.returncode:
        raise AssertionError(done.stderr)
    return json.loads(done.stdout)


def tab(view):
    """The tab's own rows: what stands between the tab row's rule and the panel's last row, without the frame, blank ends off."""
    rows = [row[2:-2].rstrip() for row in view["rows"]]
    at = next(i for i, row in enumerate(rows) if "작업" in row or "Work" in row)
    body = rows[at + 1:-2]
    body = body[1:] if body and body[0].startswith("━") else body
    while body and not body[-1]:
        body.pop()
    return body


def outline(view):
    """The headings, the box names and the empty rows, in order."""
    out = []
    for row in tab(view):
        name = re.match(r"╭─ (.+?) ─", row)
        out += [name[1]] if name else [row] if row.startswith(("GOAL", "다른")) or not row else []
    return out


FULL = {"routes": [{"goal": "a"}, {"goal": "b"}, {"goal": "a"}, {}], "shells": [{}, {}, {}], "scheduled": [{}],
        "goals": {"mine": [A, B], "others": [C, D]}, "height": 90}


HOST_SCRIPT = r"""
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),pv=require(process.argv[2]);
const src=fs.readFileSync(process.argv[1],'utf8'),cut=(a,b)=>{const at=src.indexOf(a);assert(at>=0,a);return src.slice(at,src.indexOf(b,at));};
const asked=[];
const c={panelModel:{goals:{mine:[{id:'a',end:'First',path:'/r/GOAL-A.md'}],others:[{id:'c',end:'Other',path:'/r/GOAL-C.md'}]}},panelView:pv,cellWidth:undefined,
  cols:120,rows:40,epoch:0,empty:false,actionLines:[],table:null,settings:null,selection:1,expanded:true,block:{focused:false,leave(){}},statusPopup:null,
  statusGeneration:0,HELD_READ_AGE:60,height:()=>0,setImmediate,Date,process,popupKeys:{},resetTableInput(){},heldStop(){},rankedRoutes:()=>[],routeFirst:()=>null,
  queueDisplay(){},blockAction(){},followOpen(){},askFleet(){},askDoc(){},label:(k,f)=>f,listedTitle:()=>'',
  tableParts:r=>r.rows,readAction:async (request,op)=>{asked.push([op,request.kind,request.goal]);return {ok:true,kind:'goal',rows:[[{text:request.goal}]],hits:[]};}};
vm.createContext(c);
vm.runInContext('let tableAsking=false,tableAgain=false,boardMeasure=null;'+cut('const SECTIONS=','const headed=')+cut('const headed=','\n')
  +'\nfunction tableKind(k){return k==="ROUTE"?"route":"table";}\n'+cut('function askTable(){','// What the status popup has read')
  +cut('function openPopup(','// What a routes popup shows')+cut('function tableTitle(','function tableRows(')
  +'function press(action){'+cut("  if(action.startsWith('popup:')&&!settings){",'  queueDisplay();\n}')+'}'
  +'Object.assign(this,{press,openPopup,title:()=>tableTitle(table.kind).map(p=>p.text).join(""),at:()=>table});',c);
(async()=>{
  const settle=()=>new Promise(done=>setImmediate(done));
  c.press('popup:GOAL:a');await settle();
  assert.equal(c.at().kind,'GOAL');assert.equal(c.title(),'GOAL First');
  assert.equal(c.at().rows[0][0].text,'/r/GOAL-A.md');
  c.press('popup:GOAL:c');assert.equal(c.at().rows.length,0,'another goal starts empty');await settle();
  assert.equal(c.title(),'GOAL Other');
  c.openPopup('GOAL');await settle();assert.equal(c.title(),'GOAL Other','its own name on the bottom line keeps it');
  assert.deepEqual(asked,[['popup','goal','/r/GOAL-A.md'],['popup','goal','/r/GOAL-C.md'],['popup','goal','/r/GOAL-C.md']]);
  console.log('ok');
})();
"""


class PressTests(unittest.TestCase):
    def test_a_press_on_a_heading_opens_that_goal(self):
        done = subprocess.run(["node", "-e", HOST_SCRIPT, str(ROOT / "utilities/session-shell/host.cjs"), str(RENDERER)], capture_output=True,
                              text=True, timeout=60)
        self.assertEqual((done.returncode, done.stdout), (0, "ok\n"), done.stderr)


class HeadingTests(unittest.TestCase):
    def test_each_goal_heads_its_own_boxes_and_the_rest_stand_under_none(self):
        view = render(FULL)[0]
        self.assertEqual(outline(view), [
            "GOAL Everything the window does stands under  [74]", "2 DISPATCH", "",
            "GOAL Memory reaches                           [cf]", "1 DISPATCH", "",
            "GOAL 없음", "1 DISPATCH", "",
            "다른 창의 목표 " + "─" * 35, "GOAL Say it once                       도는 3 [52]", "GOAL Pages arrive", "",
            "3 SHELL", "1 SCHEDULED"])
        body = tab(view)
        self.assertEqual(body[1:3], ["     the goal the person gave it", "     「Put the goal on the panel」"])
        place = {name: next(i for i, row in enumerate(body) if name in row) for name in ("Route 0", "Route 1", "Route 2", "Route 3", "GOAL Mem", "GOAL 없음")}
        self.assertEqual(sorted(place, key=place.get), ["Route 0", "Route 2", "GOAL Mem", "Route 1", "GOAL 없음", "Route 3"])

    def test_the_mark_is_lit_only_while_something_runs_under_it(self):
        view = render({"routes": [{"goal": "a"}], "goals": {"mine": [A, B], "others": [C, D]}})[0]
        marks = [next(p for p in row if p["text"].startswith("GOAL")) for row in view["parts"] if any(p["text"].startswith("GOAL") for p in row)]
        self.assertEqual([(m.get("foreground"), bool(m.get("bold")), bool(m.get("dim"))) for m in marks],
                         [(150, True, False), (None, False, True), (150, True, False), (None, False, True)])
        # A command lights no goal and brings no `GOAL 없음`: only routes stand under the headings.
        shell = render({"shells": [{}], "scheduled": [{}], "goals": {"mine": [A], "others": []}})[0]
        self.assertTrue(next(p for row in shell["parts"] for p in row if p["text"].startswith("GOAL"))["dim"])
        for each in (view, shell):
            self.assertNotIn("GOAL 없음", "\n".join(each["rows"]))

    def test_the_boxes_apart_are_the_ones_without_goals(self):
        """SHELL, SCHEDULED and the discussion: the same boxes, rows and presses as with no goal at all."""
        talk = {"id": "talk", "kind": "talk", "done": False, "mark": "⇄", "title": "Talk it over", "note": "", "lines": []}
        given = {**FULL, "shells": [{"lines": ["last line"]}, *[{}] * 6], "directions": [talk]}
        def boxes(view):
            rows, out, press = [row[2:-2] for row in view["rows"]], [], {hit["row"]: hit["action"] for hit in view["hits"]}
            for i, row in enumerate(rows):
                if re.match(r"╭─ \d (DISCUSSION|SHELL|SCHEDULED) ", row):
                    end = next(j for j in range(i, len(rows)) if rows[j].startswith("╰"))
                    out.append([(rows[j], press.get(j)) for j in range(i, end + 1)])
            return out
        plain, grouped, others = render({**given, "goals": None}, given, {**given, "goals": {"mine": [], "others": [C]}})
        self.assertEqual(len(boxes(plain)), 3)
        self.assertEqual(boxes(grouped), boxes(plain))
        self.assertEqual(boxes(others), boxes(plain))
        self.assertEqual(outline(grouped)[:2], ["1 DISCUSSION", "GOAL Everything the window does stands under  [74]"])
        self.assertEqual(outline(others), ["1 DISCUSSION", "4 DISPATCH", "", "다른 창의 목표 " + "─" * 35,
                                           "GOAL Say it once                       도는 3 [52]", "", "7 SHELL", "1 SCHEDULED"])

    def test_a_direction_check_stands_under_its_route_s_goal(self):
        check = {"id": "rt-0", "kind": "direction", "done": False, "mark": "⇄", "title": "Which way", "note": "", "need": "", "lines": [],
                 "meta": {"text": "frame", "elapsed": "2m"}, "ask": {}}
        talk = {"id": "talk", "kind": "talk", "done": False, "mark": "⇄", "title": "Talk it over", "note": "", "lines": []}
        view = render({**FULL, "directions": [talk, {**check, "goal": "b"}], "others": []})[0]
        names = outline(view)
        self.assertEqual(names[names.index("GOAL Memory reaches                           [cf]") + 1], "1 DISCUSSION")
        self.assertEqual(names[0], "1 DISCUSSION")                   # the discussion with the person, over the headings
        self.assertEqual(names.count("1 DISCUSSION"), 2)
        loose = outline(render({"directions": [check], "goals": {"mine": [A, B], "others": []}})[0])
        self.assertEqual(loose[-2:], ["GOAL 없음", "1 DISCUSSION"])    # a check whose goal is not known is a route of no goal

    def test_a_goal_keeps_its_own_two_newest_results_and_its_own_fold(self):
        done = {"kind": "done", "state": "done", "outcome": "PASS", "outcome_key": "lvl_g"}
        view = render({"routes": [{"goal": "a"}, *[{"goal": "a", **done}] * 4, *[{"goal": "b", **done}] * 2], "goals": {"mine": [A, B], "others": []},
                       "height": 80})[0]
        body = "\n".join(tab(view))
        first, second = body.split("GOAL Memory")
        self.assertEqual((first.count("PASS"), second.count("PASS")), (2, 2))
        self.assertIn("+2 finished", first)
        self.assertNotIn("finished", second)

    def test_a_window_without_goals_keeps_its_boxes(self):
        plain = {key: value for key, value in FULL.items() if key != "goals"}
        cases = [{**plain, "width": width, "height": height, "tab": name, "side": side}
                 for width in (24, 32, 54, 90) for height in (14, 20, 30, 52) for name in ("work", "requests", "records") for side in (True, False)]
        for empty in ({"mine": [], "others": []}, None):
            self.assertEqual(render(*cases), render(*[{**case, "goals": empty} for case in cases]))
        bare, others = render(plain, {**plain, "goals": {"mine": [], "others": [C]}})
        at = next(i for i, row in enumerate(tab(bare)) if "SHELL" in row)
        self.assertEqual(tab(others), [*tab(bare)[:at], "", "다른 창의 목표 " + "─" * 35, "GOAL Say it once                       도는 3 [52]", "", *tab(bare)[at:]])

    def test_the_order_rows_give_way(self):
        seen = []
        for view in render(*[{**FULL, "height": height} for height in range(90, 13, -1)]):
            body = tab(view)
            heads = [i for i, row in enumerate(body) if row.startswith("GOAL")]
            state = ("" in body, any("「" in row for row in body), any("the goal the person" in row for row in body),
                     sum(row.startswith("GOAL") for row in body[next((i for i, r in enumerate(body) if r.startswith("다른")), len(body)):]) > 0,
                     "Timer" in "\n".join(body))
            if not seen or seen[-1] != state:
                seen.append(state)
        self.assertEqual(seen[:6], [tuple(i >= given for i in range(5)) for given in range(6)])
        # (Lower still, rows a box could not use go back to the headings, the last given first.)
        self.assertLessEqual({state[:4] for state in seen}, {tuple(i >= given for i in range(4)) for given in range(5)})

    def test_every_own_goal_and_every_running_route_stays(self):
        many = {**FULL, "routes": [{"goal": "a"}, *[{"goal": "a", "kind": "idle"}] * 3, {"goal": "b"}, {}]}
        for height, view in zip(range(60, 15, -1), render(*[{**many, "height": height} for height in range(60, 15, -1)])):
            body = tab(view)
            text = "\n".join(body)
            self.assertIn("GOAL Everything", text, height)
            self.assertIn("GOAL Memory", text, height)
            for title, head in (("Route 0", "GOAL Everything"), ("Route 4", "GOAL Memory")):
                line = next(row for row in body if row.startswith(head))
                self.assertTrue(title in text or "도는 " in line, (height, title, body))
        # A window of the routes takes the running ones first, whichever goal they stand under.
        low = next(view for view in render(*[{**many, "height": height} for height in range(60, 15, -1)]) if "↓" in "\n".join(tab(view)))
        self.assertTrue(all(title in "\n".join(tab(low)) for title in ("Route 0", "Route 4", "Route 5")), tab(low))

    def test_a_route_no_box_shows_is_counted_at_every_height(self):
        """Every route is on the screen by its title or counted: `도는 N` or `↓N` at its goal's heading, `GOAL 없음` too, or a box's border."""
        loads = {"one each and a loose one": [{"goal": "a"}, {"goal": "b"}, {}],
                 "two each and two loose": [{"goal": "a"}, {"goal": "a"}, {"goal": "b"}, {"goal": "b"}, {}, {}],
                 "stopped and waiting": [{"goal": "a"}, {"goal": "a", "kind": "dead", "state": "dead"}, {"goal": "b", "kind": "idle", "state": "idle"}, {"kind": "blocked"}],
                 "headings alone": [{"goal": "a"}, {"goal": "b"}]}
        long = {"mine": [{**A, "end": END}, {**B, "end": END}], "others": [C]}
        for name, routes in loads.items():
            cases = [{**FULL, "goals": goals, "routes": routes, "height": height} for goals in (FULL["goals"], long) for height in range(60, 15, -1)]
            for case, view in zip(cases, render(*cases)):
                text = "\n".join(tab(view))
                hidden = [at for at in range(len(routes)) if f"Route {at}" not in text]
                said = sum(map(int, re.findall(r"(?:도는 |↓ ?)(\d+)", re.sub(r"다른 창의 목표.*|.*\[52\].*", "", text))))
                self.assertLessEqual(len(hidden), said, (name, case["height"], text))

    def test_nothing_passes_the_frame_at_any_width(self):
        cases = [{**FULL, "width": width, "height": height, "goals": {"mine": [{**A, "end": END.replace(" ", "")}, {**B, "end": "기억이 실제로 닿게 되는 끝의 모습"}],
                  "others": [C, {**D, "end": "문제는 한 번 말하면 끝나고 감독은 부르기 전에"}]}} for width in range(20, 92, 3) for height in (16, 24, 36, 60)]
        for case, view in zip(cases, render(*cases)):
            self.assertEqual({*view["widths"]}, {case["width"]}, (case["width"], case["height"]))
            self.assertEqual(len(view["rows"]), case["height"])
            self.assertTrue(all(row[0] in "│┌└" and row[-1] in "│┐┘" for row in view["rows"]))

    def test_presses(self):
        view = render(FULL)[0]
        rows, action = view["rows"], {}
        for hit in view["hits"]:
            action.setdefault(hit["row"], hit["action"])
        def on(text):
            return action.get(next(i for i, row in enumerate(rows) if text in row))
        self.assertEqual([on(text) for text in ("GOAL Everything", "the goal the person", "「Put the goal", "GOAL Memory", "GOAL Say", "GOAL 없음", "Route 1", "Shell 1", "Timer 0")],
                         ["popup:GOAL:a", "popup:GOAL:a", "popup:GOAL:a", "popup:GOAL:b", "popup:GOAL:c", None, "popup:ROUTE:rt-1", "popup:SHELL", "popup:SCHEDULED"])
        routed = [i for i, row in enumerate(rows) if re.search(r"Route \d", row)]
        self.assertTrue(view["area"]["top"] <= routed[0] and routed[-1] <= view["area"]["bottom"])

    def test_the_words_come_from_the_catalog(self):
        view = render({**FULL, "labels": {"goal_none": "none", "goal_others": "goals in other windows", "goal_running": "{n} running"}})[0]
        text = "\n".join(tab(view)) if any("작업" in row for row in view["rows"]) else "\n".join(view["rows"])
        for words in ("GOAL none", "goals in other windows ─", "3 running [52]"):
            self.assertIn(words, text)
        self.assertNotIn("없음", text)


if __name__ == "__main__":
    unittest.main()
