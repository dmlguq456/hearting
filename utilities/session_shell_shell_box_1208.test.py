"""12-08: the work tab's SHELL box (the person: "그 세션이 돌리는 쉘이나 명령들이 패널에 떴으면", then "작업 탭에 SHELL 상자").

1. The presentation words each command: `⠋` running, `✓` exit 0, `✕ 3` (`✕` failed without a code), `◌` unknown; its name is the
   description, else the redacted command, else the Codex cell (`exec cell 3`, `exec 셀 3` in Korean); its time is elapsed while it
   runs and how long it took once done.
2. Under the DIRECT and DISPATCH boxes, `N SHELL` is a box of its own, one row a command, the time at the right, the last output
   line dim under the first one running, five rows at most and `↓ N more` for the rest; the running mark turns on the panel's
   spinner; every row of it opens the SHELL popup. A session with no route shows it too.
3. Short of rows it gives way before any other box: the output line, then its rows, then all but its head row; that head row
   goes just before the route box would and never stands in its place. A taller panel never shows less of either.
4. Every form without tabs (the bottom layout, the folded strip) is the panel it was without it, byte for byte. The tabs share
   one frame (12-02): where the work tab's SHELL box takes the frame's spare rows in a low window, the requests and records
   tabs' frame gives them too, all three alike; where the frame stays, those tabs are the panel they were.
5. The popup lists every command with its command, start time, output file and last lines; the host lists SHELL among the
   sections after ROUTE and draws its rows from the panel's own values, with no reading.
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
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]

from fleet import config, session_panel  # noqa: E402

RENDERER = ROOT / "utilities/session-shell/panel-view.cjs"
NOW = time.time()
SCRIPT = r"""
const pv=require(process.argv[1]);
const P=text=>({text});
const paint=(h,m)=>({glyph:P('●'),harness:P(h),model_text:P(m),effort:P('high'),ctx:P('52%'),now:'comparing'});
const route=i=>({id:'rt-'+i,title:'Route '+i,shape:'one-shot-owner',kind:'working',state:'working',kind_word:'code',role:'owner',elapsed:'12m',
  intensity:'quick',paint:paint('claude','Opus'),workers_live:[],stages:[{name:'execute',mark:'●',current:true}],zone:i?'dispatch':'direct'});
const given=JSON.parse(require('fs').readFileSync(0,'utf8'));
const out=given.cases.map(c=>{
  const model={labels:{},tag:'[e9]',repo_side:[P('hearting')],repo:[P('hearting')],selected:[P('Opus high')],context_side:[P('52%')],
    session_title:'Shell box',now:'Comparing',route_count:c.routes,route_total:c.routes,routes:Array.from({length:c.routes},(_,i)=>route(i)),
    requests:[{id:'rq-1',side:'in',state:'open',who:'[b2]',title:'ans',status:'open',age:'2m',kind:'request-in',paint:paint('codex','GPT')}],
    messages:[{way:'←',who:'[b2]',harness:'codex',when:'09:01',kind:'notice',text:'ready',body:'ready'}],
    memory_items:[{text:'a rule',kind:'decision',scope:'project',tier:'durable',age:'1h'}],
    ...(c.shells?{shells:given.shells.slice(0,c.shells)}:{})};
  if(c.popup)return {rows:pv.shellBody({model,columns:c.popup}).map(r=>r.map(p=>p.text).join(''))};
  const args={width:c.width,height:c.height,side:c.side??true,fill:true,harness:'claude',model,state:'idle',frame:1,brief:()=>null,
    background:'dark',configuration:{theme:'terminal',rule_motion:'off'},folded:c.folded??false};
  if(c.tab!==undefined)args.tab=c.tab;
  const v=pv.render(args);
  return {rows:v.rows.map(r=>r.map(p=>p.text).join('')),hits:v.hits,spins:v.spins,lean:c.lean?JSON.stringify([v.rows,v.hits]):undefined};
});
process.stdout.write(JSON.stringify(out));
"""


def job(state, **values):
    return {"state": state, "exit": None, "failed": False, "description": None, "command": None, "cell": None, "output": None,
            "started_at": NOW - 720, "completed_at": None, "elapsed_s": None, "tail": [], **values}


SHELLS = [
    job("running", description="Run the whole suite", command="python3 tools/run-tests.py", output="/tmp/claude-1/x/tasks/b1.output",
        tail=["collecting", "1532 passed, 3 failed in 12.0s"]),
    job("done", command="pytest -x", exit=3, elapsed_s=61, completed_at=NOW - 60),
    job("done", command="git fetch origin", exit=0, elapsed_s=40, completed_at=NOW - 120),
    job("unknown", cell="3", started_at=NOW - 300),
    *[job("done", command="make step%d" % n, exit=0, elapsed_s=n, completed_at=NOW - 200 - n) for n in range(1, 4)],
]


def shown(rows):
    with mock.patch.object(config, "ui_language", return_value="en"):
        return session_panel.presentation({}, {"session_shells": {"claude\0s": rows}}, "claude", "s", 40, now=NOW)["shells"]


def render(*cases):
    given = {"shells": shown(SHELLS), "cases": list(cases)}
    result = subprocess.run(["node", "-e", SCRIPT, str(RENDERER)], input=json.dumps(given), capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise AssertionError(result.stderr)
    return json.loads(result.stdout)


def shell_part(rows, seconds=False):
    """(mode, shown command rows, tail rows, hidden count) of the SHELL box, and the route box's row count above it; with
    ``seconds`` the commands' second rows (12-09) end the tuple."""
    at = next((i for i, row in enumerate(rows) if re.search(r"\d SHELL", row)), None)
    routes = sum(1 for row in rows[:at] if re.match(r"│ [╭│╰]", row)) if at is not None else None
    if at is None:
        return ("none", 0, 0, 0, *((0,) if seconds else ())), None
    if "╭" not in rows[at]:
        return ("head", 0, 0, 0, *((0,) if seconds else ())), routes
    end = next(i for i in range(at + 1, len(rows)) if "╰" in rows[i])
    col = rows[at].index("╭") + 2                               # (a command's mark stands here; its second row and the tail two cells further)
    body = rows[at + 1:end]
    hidden = re.search(r"↓ (\d+) more", rows[end])
    tail, commands = sum(1 for r in body if "└" in r), sum(1 for r in body if r[col] != " ")
    return ("box", commands, tail, int(hidden.group(1)) if hidden else 0, *((len(body) - commands - tail,) if seconds else ())), routes


class ShellBoxTests(unittest.TestCase):
    def test_presentation_words_each_command(self):
        rows = shown(SHELLS + [job("done", failed=True, cell="g1:7", completed_at=NOW - 5, elapsed_s=3600 + 27 * 60)])
        self.assertEqual([(r["mark"], r["mark_key"], r["name"], r["time"]) for r in rows], [
            ("⠋", "g_work", "Run the whole suite", "12m"), ("✕ 3", "g_dead", "pytest -x", "1m"),
            ("✓", "lvl_g", "git fetch origin", "40s"), ("◌", "dim", "exec cell 3", "5m"),
            ("✓", "lvl_g", "make step1", "1s"), ("✓", "lvl_g", "make step2", "2s"), ("✓", "lvl_g", "make step3", "3s"),
            ("✕", "g_dead", "exec cell g1:7", "1h 27m")])
        first = rows[0]
        self.assertEqual((first["command"], first["output"], first["lines"]),
                         ("python3 tools/run-tests.py", "/tmp/claude-1/x/tasks/b1.output", ["collecting", "1532 passed, 3 failed in 12.0s"]))
        self.assertRegex(first["started"], r"^\d\d:\d\d$|^\d\d-\d\d$")
        with mock.patch.object(config, "ui_language", return_value="ko"):
            korean = session_panel.presentation({}, {"session_shells": {"codex\0t": [job("running", cell="3")]}}, "codex", "t", 40, now=NOW)
        self.assertEqual(korean["shells"][0]["name"], "exec 셀 3")
        self.assertEqual(session_panel.presentation({}, {}, "claude", "s", 40, now=NOW)["shells"], [])

    def test_work_tab_box_rows_spinner_and_popup_presses(self):
        for width in (40, 60):
            v = render({"width": width, "height": 40, "routes": 2, "shells": 7, "tab": "work"})[0]
            rows = v["rows"]
            self.assertTrue(all(sum(2 if ord(ch) > 0x2e7f else 1 for ch in row) == width for row in rows), rows)
            at = next(i for i, row in enumerate(rows) if "7 SHELL" in row)
            self.assertIn("DISPATCH", "".join(rows[:at]))
            box = [row[2:-2] for row in rows[at:at + 10]]
            self.assertRegex(box[0], r"^╭─ 7 SHELL ─+ ›─╮$")
            self.assertRegex(box[1], r"^│ ⠙ Run the whole suite +12m │$")
            self.assertRegex(box[2], r"^│   python3 tools/run-tests.py +│$")     # (12-09: its second row, the command under the description)
            self.assertRegex(box[3], r"^│   └ 1532 passed, 3 failed in 12\S* *│$")
            self.assertRegex(box[4], r"^│ ✕ 3 pytest -x +1m │$")
            self.assertRegex(box[5], r"^│ ✓ git fetch origin +40s │$")
            self.assertRegex(box[6], r"^│ ◌ exec cell 3 +5m │$")
            self.assertRegex(box[7], r"^│ ✓ make step1 +1s │$")
            self.assertRegex(box[8], r"^╰─+ ↓ 2 more ─╯$")
            presses = {hit["row"]: hit["action"] for hit in v["hits"] if hit["row"] in range(at, at + 9)}
            self.assertEqual(set(presses.values()), {"popup:SHELL"})
            self.assertEqual(sorted(presses), list(range(at, at + 9)))
            self.assertIn(at + 1, v["spins"])                      # the running mark turns with the panel's spinner
        # a session with no route has its SHELL box too (three commands: no hidden count)
        rows = render({"width": 40, "height": 30, "routes": 0, "shells": 3, "tab": "work"})[0]["rows"]
        self.assertEqual(shell_part(rows, seconds=True)[0], ("box", 3, 1, 0, 1))

    def test_low_window_gives_the_shell_box_first_and_keeps_its_head(self):
        heights = list(range(40, 10, -1))
        views = render(*[{"width": 40, "height": h, "routes": 2, "shells": 7, "tab": "work"} for h in heights])
        parts = [shell_part(v["rows"], seconds=True) for v in views]
        full_routes = parts[0][1]
        order = {"none": 0, "head": 1, "box": 2}
        seen = set()
        for height, ((mode, n, tail, hidden, _two), routes) in zip(heights, parts):
            seen.add((mode, n, tail))
            if mode == "box":
                self.assertEqual(hidden, 7 - n, height)
            if routes is not None and routes < full_routes:      # the route box gave something: the SHELL box gave all first
                self.assertIn(mode, ("head", "none"), height)
            if routes:
                self.assertNotEqual(mode, "none", height)          # its head stays while the route box stands
        for (taller, _), (lower, _) in zip(parts, parts[1:]):     # a taller panel never shows less of it
            self.assertGreaterEqual((order[taller[0]], taller[1], taller[4], taller[2]), (order[lower[0]], lower[1], lower[4], lower[2]))
        self.assertTrue({("box", 5, 1), ("box", 5, 0), ("box", 1, 0), ("head", 0, 0)} <= seen, seen)
        # widths 32, 40, 60, routes 1, 2, 4, heights 44 to 6 (review of #2212: its head came back in the route box's place)
        cases = [{"width": w, "height": h, "routes": r, "shells": 7, "tab": "work", "lean": False}
                 for w in (32, 40, 60) for r in (1, 2, 4) for h in range(44, 5, -1)]
        views = iter(render(*cases))
        for w in (32, 40, 60):
            for r in (1, 2, 4):
                before = None
                for h in range(44, 5, -1):
                    rows = next(views)["rows"]
                    (mode, n, tail, _hidden, two), _ = shell_part(rows, seconds=True)
                    now = (any(re.search(r"DIRECT|DISPATCH|ROUTE", row) for row in rows), order[mode], n, two, tail)
                    self.assertTrue(now[0] or mode == "none", (w, r, h))       # never in the route box's place
                    if before:
                        self.assertGreaterEqual(before, now, (w, r, h))       # one row lower never shows more
                    before = now

    def test_untabbed_forms_are_unchanged_and_tab_frames_change_together(self):
        def frame(rows):
            at = next(i for i, row in enumerate(rows) if re.search(r"작업.*│.*요청.*│.*기록", row))
            return rows[:at + 1] + ["━" in rows[at + 1]]
        forms = [{"tab": "work"}, {"tab": "requests"}, {"tab": "records"}, {"side": False}, {"folded": True}]
        grid = [(w, h, r) for w in (40, 60) for h in range(8, 45) for r in (0, 1, 3)]
        cases = [{"width": w, "height": h, "routes": r, "lean": True, "shells": n, **form}
                 for w, h, r in grid for form in forms for n in (0, 7)]
        views, moved = iter(render(*cases)), 0
        for case in grid:
            got = {(form.get("tab") or str(form), n): next(views) for form in forms for n in (0, 7)}
            for untabbed in (str(forms[3]), str(forms[4])):
                self.assertEqual(got[untabbed, 0]["lean"], got[untabbed, 7]["lean"], case)
            if case[2] == 0 and case[1] < 10:
                continue                                             # (no middle to speak of)
            frames = {tab: frame(got[tab, 7]["rows"]) for tab in ("work", "requests", "records")}
            self.assertEqual(frames["requests"], frames["work"], case)
            self.assertEqual(frames["records"], frames["work"], case)
            for tab in ("requests", "records"):
                if frame(got[tab, 0]["rows"]) == frames[tab]:
                    self.assertEqual(got[tab, 0]["lean"], got[tab, 7]["lean"], (tab, case))
                else:
                    moved += 1
        self.assertGreater(moved, 0)                                 # (low windows do give the frame's rows)

    def test_popup_lists_every_command_with_its_values(self):
        rows = render({"popup": 44, "shells": 7, "routes": 0, "width": 40, "height": 30})[0]["rows"]
        text = "\n".join(rows)
        self.assertIn("⠋ Run the whole suite 12m", rows[0])
        for expected in ("command python3 tools/run-tests.py", "output", "/tmp/claude-1/x/tasks/b1.output",
                         "│ collecting", "│ 1532 passed, 3 failed in 12.0s", "✕ 3 pytest -x 1m", "◌ exec cell 3 5m", "make step3"):
            self.assertIn(expected, text)
        self.assertRegex(text, r"started \d\d[:-]\d\d")
        self.assertTrue(all(len(row) <= 44 for row in rows))

    def test_host_lists_shell_after_route_and_draws_its_own_rows(self):
        script = r"""
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm'),pv=require(process.argv[2]);
const src=fs.readFileSync(process.argv[1],'utf8'),cut=(a,b)=>src.slice(src.indexOf(a),src.indexOf(b,src.indexOf(a)));
const c={panelModel:{shells:[{state:'done',mark:'✓',name:'git fetch origin',time:'40s',command:'git fetch origin',started:'13:40',lines:[]}],routes:[]},
  table:null,block:{summary:()=>null},listed:k=>k==='STATUS'||k==='BACKLOG',statusListing:()=>false,statusDoc:()=>null,boardDoc:()=>null,backlogDoc:()=>null,panelView:pv,cellWidth:undefined,actionLines:[]};
vm.createContext(c);
vm.runInContext(cut('const SECTIONS=','const POPUP_KIND')+cut('function sections(','function label(')+cut('function tableTitle(','// `as read at')
  +cut('function tableRows(','// The status popup is on its list screen')+'this.SECTIONS=SECTIONS;this.sections=sections;this.tableTitle=tableTitle;this.tableRows=tableRows;',c);
const same=(a,b)=>assert.equal(JSON.stringify(a),JSON.stringify(b));
same(c.sections(),['QUESTIONS','SHELL']);
assert.equal(c.SECTIONS.indexOf('SHELL'),c.SECTIONS.indexOf('ROUTE')+1);
c.table={kind:'SHELL',loaded:false};
same(c.tableTitle('SHELL'),[{text:'SHELL',dim:true}]);
same(c.tableRows(40).map(r=>r.map(p=>p.text).join('')),pv.shellBody({model:c.panelModel,columns:40}).map(r=>r.map(p=>p.text).join('')));
assert.ok(c.tableRows(40).length>=2);
"""
        result = subprocess.run(["node", "-e", script, str(ROOT / "utilities/session-shell/host.cjs"), str(RENDERER)],
                                capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
