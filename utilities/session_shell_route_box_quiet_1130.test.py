"""11-30: the side ROUTE box reads quieter.

* a route's and a worker's NOW take one row (cut with `…`), never two;
* the owner's and worker's CTX stands on their identity row, beside the model (no row of its own, no word `CTX`), for a unit
  route's worker too;
* a unit route whose field is `other` shows the unit's last word (`explore`), Fleet's same cell too, from one function;
* the rows the box no longer needs are not taken from the rest of the panel: the same fixture keeps its NOW rows at a lower height,
  and at every height the panel keeps its rows, its widths and every route's title;
* a request in the box takes two rows, its head and its title with the status after it (`title · partial answer`), never a third
  row for the status; a rejected or cancelled one keeps its red status and a sent one not yet read keeps its delivery word; the
  MESSAGES popup's one-row form is the same as before.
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
from unittest.mock import patch

from tools.fleet import session_panel
from tools.fleet.explorer import live, tables
from tools.fleet.explorer.grid import cell_width
from tools.fleet.palette import route_word, style_components

ROOT = Path(__file__).resolve().parents[1]
RENDERER = ROOT / "utilities/session-shell/panel-view.cjs"
NOW = 10_000.0
LONG = "Compare every panel width against the sample layouts and write down which rows moved when the height shrank"


def part(text, key="dim"):
    return {"text": text, **style_components(key)}


def paint(row):
    row["paint"] = {name: part(row[name], row[key]) for name, key in (
        ("glyph", "glyph_key"), ("harness", "harness_key"), ("model_text", "model_key"),
        ("effort", "effort_key"), ("ctx", "ctx_key"),
    ) if row.get(name)}
    for name in ("gauge", "gauge5", "gauge_row"):
        if row.get(name):
            row["paint"][name] = [part(*piece) for piece in row[name]]
    if row.get("now"):
        row["paint"]["now"] = row["now"]
    if "owner_paint" in row:
        paint(row["owner_paint"])
        row["owner_paint"] = row["owner_paint"]["paint"]
    for child in row.get("workers_live", []) + row.get("called", []):
        paint(child)


def worker(harness, model, effort, context, now, minutes, **extra):
    return {"harness": harness, "model": model, "effort": effort, "ctx_pct": context, "now": now,
            "marker": "working", "role": "worker", "stage": "layout", "since": NOW - 60 * minutes, **extra}


def routes():
    team = {"id": "rt-team", "title": "Quiet the route box in the session panel", "state": "working", "shape": "staged",
            "capability": "autopilot-code", "field": "code", "intensity": "standard", "role": "worker", "elapsed_min": 112,
            "owner_doer": {"harness": "claude", "model": "Opus 5.5", "effort": "xhigh", "ctx_pct": 41, "now": LONG},
            "stages": [{"name": "plan", "st": "done"}, {"name": "layout", "st": "active"}, {"name": "report", "st": "pending"}],
            "workers_live": [worker("codex", "gpt-6.2-sol", "high", 63, LONG, 12),
                             worker("opencode", "Atlas-Preview-XL", "", 82, "Check margins", 8)]}
    solo = {"id": "rt-solo", "title": "Fix the narrow popup", "state": "working", "shape": "one-shot-owner",
            "capability": "autopilot-code", "field": "code", "intensity": "quick", "role": "owner", "elapsed_min": 9,
            "owner_doer": {"harness": "claude", "model": "Sonnet 5.5", "effort": "high", "ctx_pct": 27, "now": LONG}}
    explore = {"id": "rt-explore", "title": "Find where the route word is drawn", "state": "working", "shape": "solo",
               "capability": "unit", "field": "other", "worker_unit": "general/explore", "intensity": "quick", "role": "worker",
               "elapsed_min": 3, "owner_doer": {"harness": "claude", "model": "Haiku 5.5", "effort": "medium", "ctx_pct": 12,
                                                "now": LONG}}
    review = {"id": "rt-review", "title": "Review the panel change", "state": "working", "shape": "solo",
              "capability": "unit", "field": "code", "worker_unit": "qa/code-review", "intensity": "quick", "role": "worker",
              "elapsed_min": 5, "owner_doer": {"harness": "codex", "model": "gpt-6.2-sol", "effort": "high", "ctx_pct": 55,
                                               "now": "Read the diff"}}
    return [team, solo, explore, review]


def model_for(width, rows):
    values = {"harness": "codex", "model": "gpt-6.2-sol", "effort": "high", "tag": "[ab]", "cwd": "/fixture/sample-kit",
              "branch": "main", "git": {"repo": 1, "operation": "none", "ahead": 0, "behind": 0}, "ctx_pct": 34,
              "title": "Panel samples", "now": "Compare two placements", "answer_wait": 0, "route_label": f"route {len(rows)}"}
    with patch("time.time", return_value=NOW):
        model = session_panel.presentation(values, {"route_panels": {"codex\0s": rows}}, "codex", "s", width)
    for name in ("head", "repo", "repo_side", "git", "git_side", "worktrees", "selected", "context", "context_side"):
        model[name] = [part(*piece) for piece in model[name]]
    model["context_gauges"] = [[part(*piece) for piece in parts] for parts in model.get("context_gauges", [])]
    for row in model["routes"]:
        paint(row)
    return model


def render_panels(scenes):
    script = r"""
const fs = require('node:fs'), view = require(process.argv[1]);
const scenes = JSON.parse(fs.readFileSync(0, 'utf8'));
console.log(JSON.stringify(scenes.map(scene => view.render({
  side:true, fill:true, state:'working', harness:'codex', frame:2, ...scene,
  ...(scene.brief_value ? {brief: () => scene.brief_value} : {}),
}).rows.map(row => row.map(part => part.text).join('')))));
"""
    result = subprocess.run(["node", "-e", script, str(RENDERER)], input=json.dumps(scenes), text=True,
                            capture_output=True, timeout=60, check=True)
    return json.loads(result.stdout)


def draw(width, height, rows=None):
    scene = {"width": width, "height": height, "model": model_for(width, rows or routes())}
    return render_panels([scene])[0]


ZONE_TOP = re.compile(r"╭.*\b(?:ROUTE|DIRECT|DISPATCH)\b")


def box(panel):
    # (12-02, the work tab's boxes: each zone with routes is a box of its own, `╭─ 4 DISPATCH ──╮` where the zone rule stood, or the one
    # `N ROUTE` box where even the rules would go. `box` is the routes' rows from the first box's top to the last contiguous box's bottom,
    # the boxes' own top and bottom lines left out; the old box's rule row is gone with the rules.)
    start = next(i for i, line in enumerate(panel) if ZONE_TOP.search(line))
    rows = []
    for i in range(start, len(panel)):
        line = panel[i]
        if "╭" in line:
            continue
        if "╰" in line:
            if i + 1 < len(panel) and ZONE_TOP.search(panel[i + 1]):
                continue
            break
        rows.append(line)
    # (without the panel's and the box's sides, nor the workers' box's: `│ ` after the indent and ` │` at the end)
    return [re.sub(r"\s*│$", "", re.sub(r"^(\s*)│ ?", r"\1", line[4:-4])).rstrip() for line in rows]


class OneRowNowTest(unittest.TestCase):
    def test_a_route_and_a_worker_take_one_row_for_their_now(self):
        for width in (36, 44, 50):
            with self.subTest(width=width):
                rows = box(draw(width, 70))
                text = "\n".join(rows)
                # The value is cut with `…` on its one row; its tail never stands on a row of its own.
                for tail in ("shrank", "rows moved", "height", "write down"):
                    self.assertNotIn(tail, text)
                # The team's owner and first worker, the solo owner, the unit: each long NOW is the one row right under its who row.
                for who in (r"owner +(?:claude )?Opus", r"worker +(?:codex )?gpt-6\.2-sol", r"owner +(?:claude )?Sonnet", r"⠹ explore"):
                    at = next(i for i, line in enumerate(rows) if re.search(who, line))
                    self.assertRegex(rows[at + 1], r"Compare every.*…", (who, rows))
                self.assertEqual(sum(1 for line in rows if "Compare every" in line), 4, text)

    def test_the_short_now_and_the_time_share_the_one_row(self):
        rows = box(draw(50, 70))
        self.assertRegex(next(line for line in rows if "Check margins" in line), r"Check margins +8m$")
        self.assertRegex(next(line for line in rows if "Compare every panel width aga…" in line), r"…\s+12m$")


class CtxBesideTheModelTest(unittest.TestCase):
    def test_no_row_of_its_own_and_no_word(self):
        for width in (36, 44, 50):
            with self.subTest(width=width):
                rows = box(draw(width, 70))
                self.assertFalse(any(re.search(r"\bCTX\b", line) for line in rows), rows)
                # A row of the context reading alone (gauge and percent) is a row of its own.
                self.assertFalse(any(re.fullmatch(r"\s*[━─]*\s*\d+%\s*", line) for line in rows), rows)
                for who, percent in ((r"owner +(?:claude )?Opus", "41%"), (r"worker +(?:codex )?gpt-6\.2-sol", "63%"), (r"owner +(?:claude )?Sonnet", "27%"),
                                      (r"⠹ explore", "12%"), (r"⠹ code-review", "55%")):
                    line = next(line for line in rows if re.search(who, line))
                    # (11-30, review of #2028: a unit's row keeps its model before its percent where both do not fit: `code-review gpt-6.2-sol` at 36)
                    if who == r"⠹ code-review" and width == 36:
                        self.assertIn("gpt-6.2-sol", line, rows)
                        continue
                    self.assertIn(percent, line, (who, rows))

    def test_the_unit_row_gives_up_what_the_one_row_form_gives_up_first(self):
        # Where the row is short the effort goes, then the harness, then the model; the unit's name and the percent stay.
        for width, want in ((50, r"explore claude Haiku 5\.5 med +[━─]+ 12%$"), (36, r"explore Haiku 5\.5 +12%$")):
            with self.subTest(width=width):
                line = next(line for line in box(draw(width, 70)) if "⠹ explore" in line)
                self.assertRegex(line, want)


class OtherReadsTheUnitTest(unittest.TestCase):
    def test_the_panel_says_explore_where_it_said_other(self):
        for width in (36, 50):
            with self.subTest(width=width):
                rows = box(draw(width, 70))
                self.assertTrue(any(re.match(r"● explore\(unit\)", line) for line in rows), rows)
                self.assertFalse(any("other" in line for line in rows), rows)
                self.assertTrue(any(re.match(r"● code\(unit\)", line) for line in rows), rows)

    def test_the_panel_and_fleet_read_one_word(self):
        row = {"capability": "unit", "worker_unit": "general/explore", "marker": "working", "field": "other", "intensity": "quick"}
        shown = session_panel.route_row(row)
        self.assertEqual((shown["kind_word"], shown["unit_word"], shown["unit_route"]), ("explore", "explore", True))
        self.assertNotIn("kind_field", shown)            # (the body's color, as `other` had)
        fleet = tables._kind_cell({**row, "shape": "solo"})
        self.assertEqual(fleet[0], ("explore", "grp"))
        self.assertEqual(fleet[0][0], shown["kind_word"])
        # A field with a hue and an older route that records none read as they did.
        self.assertEqual(session_panel.route_row({**row, "field": "code", "worker_unit": "qa/code-review"})["kind_word"], "code")
        self.assertEqual(tables._kind_cell({**row, "field": "code", "worker_unit": "qa/code-review"})[0][0], "code")
        self.assertEqual(session_panel.route_row({**row, "field": ""})["kind_word"], "unit")
        self.assertEqual(route_word("other", "general/explore"), "explore")
        self.assertEqual(route_word("other", None), "other")
        self.assertEqual(route_word("docs", "docs/write"), "docs")

    def test_a_called_unit_reads_the_same_word_in_both(self):
        item = {"unit": "explore", "field": "other", "kind": "explore", "marker": "working"}
        self.assertEqual(tables.called_kind_parts(item)[0][0], "explore")
        shown = session_panel.called_rows([{"unit": "general/explore", "field": "other", "kind": "other", "marker": "working"}], NOW)
        self.assertEqual(shown[0]["kind_word"], "explore")
        # What is recorded is untouched: the list of fields keeps `other`.
        from tools.fleet.palette import ROUTE_FIELDS
        self.assertEqual(ROUTE_FIELDS[-1], "other")


class FleetRouteRecordTest(unittest.TestCase):
    def test_fleets_route_record_reads_the_same_word_as_the_panel(self):
        # A unit route whose recorded field is `other`: Fleet's route record (the session tree's label, the KIND cell) reads `explore`.
        rid, repo, now = "rt-explore", "/synthetic/repo", 1_000_000.0
        view = {"nodes": [{"id": "unit", "state": "active", "depends_on": [], "unit": "general/explore", "worker_type": "support"}],
                "capability": "unit", "field": "other", "execution_topology": "one-shot-owner", "effective_intensity": "quick",
                "cwd": repo, "slug": "look it up"}
        record = {"route_id": rid, "capability": "unit", "field": "other", "execution_topology": "one-shot-owner",
                  "selection": {"shape": "solo"}, "effective_intensity": "quick", "owner_attempt_id": "att-u1", "result": None,
                  "slug": "look it up"}
        job = {"key": "route-unit", "depth": 1, "dispatch_depth": 1, "route_node": "unit", "worker_type": "support",
               "worker_mode": "general/explore", "unit": "general/explore", "liveness": "working", "harness": "claude",
               "model": "haiku", "resolved_model": None, "effort": "medium", "route_id": rid, "attempt_id": "att-u1", "elapsed_min": 3}
        session = {"harness": "claude", "session_id": "sid-u", "session_tag": "u1", "cwd": repo, "liveness": "idle",
                   "is_child": False, "title": "owner"}
        with patch.object(live, "_collect_routes", return_value={rid: {"view": view, "record": record, "jobs": [job],
                                                                       "sessions": [session]}}):
            rows, index = live._session_records({"sessions": [session]}, now, lambda _cwd: "repo")
            routes, _nodes = live._route_records({"resources": []}, rows, index, lambda _cwd: "repo", now)
        route = routes[0]
        self.assertEqual((route["capability"], route["tree_label"], route["field"]), ("unit", "explore", "other"))
        self.assertEqual(tables._kind_cell(route)[0][0], "explore")
        self.assertEqual(session_panel.route_row({**route, "marker": "working"})["kind_word"], "explore")


class HeightTest(unittest.TestCase):
    def test_the_rows_the_box_gave_back_are_not_taken_from_the_rest(self):
        for width in (36, 50):
            full = draw(width, 80)
            full_rows = box(full)
            now_row = next(line for line in full_rows if "Check margins" in line)
            self.assertTrue(now_row)
            heights = list(range(80, 17, -1))
            seen = {}
            for height in heights:
                panel = draw(width, height)
                with self.subTest(width=width, height=height):
                    self.assertEqual(len(panel), height)
                    self.assertTrue(all(cell_width(line) == width for line in panel))
                    # What stands above and under the box stands at every height from the lowest on.
                    # (12-02, the work tab's boxes: the routes' box is the zone's box, `4 DISPATCH`, or the one `ROUTE` box at the tightest step.)
                    for word in ("REPO", "MODEL", "TITLE", ("ROUTE", "DIRECT", "DISPATCH")):
                        words = (word,) if isinstance(word, str) else word
                        self.assertTrue(any(w in line for w in words for line in panel), (word, panel))
                    self.assertIn("⚙", panel[-2])
                    rows = box(panel)
                    for title in ("Quiet the", "Fix the narrow", "Find where", "Review the panel"):
                        self.assertTrue(any(title in line for line in rows), (title, rows))
                    seen[height] = len(rows)
            # The box never takes more rows at a lower height.
            counts = [seen[h] for h in heights]
            self.assertEqual(counts, sorted(counts, reverse=True))
            # Its full form needs no more rows than its parts: the rule, then for each route its head row, its title, its who row and
            # its one NOW row, a team's box adding its top and bottom lines and its workers' two rows each.
            self.assertLessEqual(len(full_rows), {36: 25, 50: 24}[width])
            # The lowest height at which every NOW row stands is lower than the rows the old two-row NOW needed (the old form took
            # one more row for each of the four long NOW values).
            lowest = min(h for h in heights if all(
                any(text in line for line in box(draw(width, h))) for text in ("Check margins", "Read the diff")))
            self.assertLessEqual(lowest, len(full_rows) + 14, (width, lowest, len(full_rows)))


class NowKeepsItsColorTest(unittest.TestCase):
    """11-30, the person's answer ("NOW  어두운것만 빼고 반영"): no NOW is drawn dimmer than it was (v4.85.3): bright while the route works, dim otherwise."""

    KEYS = ("dim", "loc_repo", "g_idle", "g_work", "g_spin", "g_work_off", "g_blocked", "g_dead", "lvl_g", "lvl_y", "lvl_r", "tag_steward")

    def parts(self, rows):
        script = r"""
const fs = require('node:fs'), view = require(process.argv[1]);
const scene = JSON.parse(fs.readFileSync(0, 'utf8'));
console.log(JSON.stringify(view.render({side:true, fill:true, state:'working', harness:'codex', frame:2, ...scene}).rows));
"""
        model = model_for(50, rows)
        model["styles"] = {key: style_components(key) for key in self.KEYS}
        model["colors"] = 256
        scene = {"width": 50, "height": 70, "model": model}
        result = subprocess.run(["node", "-e", script, str(RENDERER)], input=json.dumps(scene), text=True, capture_output=True, timeout=60, check=True)
        return [part for row in json.loads(result.stdout) for part in row]

    def words(self, parts, word):
        found = [part for part in parts if part["text"] == word]
        self.assertTrue(found, word)
        return found

    def test_a_working_routes_and_workers_now_is_the_body_color_and_an_idle_ones_is_dim(self):
        working = self.parts(routes())
        for word in ("every", "margins", "diff"):
            for part in self.words(working, word):
                self.assertEqual((part.get("foreground"), bool(part.get("dim"))), (253, False), (word, part))
        idle = [{**row, "state": "idle", "marker": "idle", "workers_live": [{**w, "marker": "idle"} for w in row.get("workers_live", [])]} for row in routes()]
        for word in ("every", "margins", "diff"):
            for part in self.words(self.parts(idle), word):
                self.assertTrue(part.get("dim"), (word, part))

    def test_the_session_heads_now_is_not_dimmed_either(self):
        for part in self.words(self.parts(routes()), "placements"):
            self.assertEqual((part.get("foreground"), bool(part.get("dim"))), (253, False), part)


REQUEST_HEAD = r"""
const assert=require('node:assert/strict'),path=require('node:path');
const view=require(process.argv[1]);
const cells=s=>[...s].reduce((n,c)=>n+(/[ᄀ-ᅟ⺀-꓏가-힣豈-﫿︰-﹏＀-｠￠-￦\u{1f300}-\u{1faff}]/u.test(c)?2:1),0);
const str=r=>r.map(x=>x.text).join('');
const styles={dim:{dim:true},loc_repo:{foreground:253},lvl_g:{foreground:150},lvl_r:{foreground:217,bold:true},zone_request:{foreground:43},g_spin:{foreground:230}};
const t=(text,key='dim')=>({text,...(styles[key]||{})});
const q=(id,glyph,who,title,status,kind,age)=>({id,way:glyph==='←'?'←':'→',glyph,who,title,status,age:age??'3m',kind,
  paint:{harness:t('claude'),model_text:t('Opus 5.5'),effort:t('xhigh')},details:[['','e9 → e7 · '+id,'dim']],body:['BODY']});
const open=q('rq-1','→','[6c]','review the popup keys','open','request-out','12m');
const partial=q('rq-2','←','[a3]','popup colors across the themes','partial answer','request-in');
const final=q('rq-3','✓','[e1]','finished thing','final answer','request-done','1m');
const rejected=q('rq-4','✕','[d2]','a request that was refused','rejected','request-rejected','2m');
const cancelled=q('rq-5','✕','[d3]','a request that was withdrawn','cancelled','request-rejected','4m');
const unread=q('rq-6','→','[f4]','sent and not yet read by the other session','awaiting delivery','request-out','5m');
// (11-30: the box shows three requests at most and folds the rest into `+N`, so the six are two sets of three here.)
const sets=[[partial,open,final],[rejected,cancelled,unread]];   // (the received one to answer stands first)
const model=(requests,o={})=>({styles,colors:256,tag:'[e9]',repo_side:[t('hearting','loc_repo')],selected:[t('Opus 5.5','loc_repo')],session_title:'panel',now:'x',
  route_count:0,route_total:0,routes:[],requests,messages:[],...o});
// 12-01 (the tabs): the full request list is the requests tab's (`N REQUESTS` box, every request, no `─ request ─` rule); the box's top line stands where the rule stood.
const draw=(requests,width=50,height=60,tab='requests')=>view.render({width,height,side:true,tab,model:model(requests),state:'working',frame:1000,since:990,cellWidth:cells,
  configuration:{side_width:width},background:''});
const lines=v=>v.rows.map(str);
"""


class RequestRowTest(unittest.TestCase):
    def node(self, body):
        result = subprocess.run(["node", "-e", REQUEST_HEAD + body, str(RENDERER)], capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_a_request_takes_two_rows_and_its_status_stands_after_its_title(self):
        self.node(r"""
for(const all of sets)for(const width of [32,36,50,60]){
 const v=draw(all,width),rows=lines(v);
 const rule=rows.findIndex(s=>/^│ ╭─ \d+ REQUESTS/.test(s)),end=rows.findIndex((s,i)=>i>rule&&/^│ ╰/.test(s));
 const label=width+'\n'+rows.join('\n');
 // Two rows each (the head, then the title with its status), no third: six requests, twelve rows.
 assert.equal(end-rule-1,2*all.length,label);
 for(const [i,r] of all.entries()){
  const head=rows[rule+1+2*i],body=rows[rule+2+2*i];
  assert(/^│ │ [→←✓✕]/.test(head)&&head.includes(r.who),'head '+r.id+' '+label);
  // The status ends the title's row; the title is the part cut where the row is short.
  // (where not even three cells of the title fit beside the whole status, the status stands alone on that one row)
  // (11-30, the person's second answer: a finished request writes no status word, its `✓` says it; every other state keeps its word.)
  if(r.kind==='request-done')assert(!body.includes('final answer')&&!rows.slice(rule).some(s=>s.includes('final answer'))&&head.includes('✓')&&body.includes(r.title.slice(0,6)),'finished '+r.id+' '+label);
  else assert(body.includes(' · '+r.status)||new RegExp('^│ │   '+r.status+' +│ │$').test(body),'status '+r.id+' '+label);
 }
 for(const s of rows)assert.equal(cells(s),width,label);
}
""")

    def test_a_refused_or_withdrawn_request_stays_red_and_an_unread_one_keeps_its_delivery_word(self):
        self.node(r"""
for(const width of [32,50]){
 const v=draw(sets[1],width),rows=lines(v);
 for(const word of ['rejected','cancelled']){
  const at=rows.findIndex(s=>s.includes(word));
  assert(at>0,word+'\n'+rows.join('\n'));
  const part=v.rows[at].find(p=>p.text===word);
  assert.deepEqual([part.foreground,part.bold],[styles.lvl_r.foreground,true],word+JSON.stringify(v.rows[at]));
 }
 const unread=rows.findIndex(s=>s.includes('awaiting delivery'));
 assert(unread>0,rows.join('\n'));
 assert.equal(v.rows[unread].find(p=>p.text==='awaiting delivery').dim,true);
 // A closed one keeps its mark's color too.
 const done=draw(sets[0],width),at=lines(done).findIndex(s=>s.includes('✓'));
 assert.equal(done.rows[at].find(p=>p.text==='✓').foreground,styles.lvl_g.foreground);
}
""")

    def test_the_status_keeps_its_place_where_the_height_is_short(self):
        self.node(r"""
let last=null;
const all=sets[0];
for(let height=60;height>=10;height--){
 const rows=lines(draw(all,50,height)),end=rows.findIndex(s=>/^│ ╰/.test(s)),start=rows.findIndex(s=>/^│ ╭─/.test(s));
 assert.equal(rows.length,height);
 if(start<0||end<0)continue;
 const inside=rows.slice(start+1,end).filter(s=>!/^│ │ ─ request ─+ │ │$/.test(s));
 assert(inside.length%2===0||inside.length<2*all.length,height+'\n'+rows.join('\n'));
 assert(!inside.some(s=>/^│ │   (open|partial answer|final answer|rejected|cancelled|awaiting delivery) +│ │$/.test(s)),height+'\n'+rows.join('\n'));
 if(last!==null)assert(inside.length<=last,'the box does not grow at a lower height '+height);
 last=inside.length;
}
""")

    def test_the_messages_popup_says_each_state_on_the_head_row(self):
        self.node(r"""
const rows=view.messagesEntries({model:model([{...partial,state:'partial'},rejected]),columns:72,cellWidth:cells}).flatMap(e=>e.rows).map(str);   // (12-22: a list, a request's title and state on its first row)
const head=rows.find(s=>s.includes('[a3]'));
assert(head&&/popup colors across the themes +partly answered /.test(head),rows.join('\n'));
const red=rows.find(s=>s.includes('[d2]'));
assert(red&&/a request that was refused +rejected /.test(red),rows.join('\n'));
""")


# ---------------------------------------------------------------------------------------------------------------------------------------
# 11-30 (fix 1 of #2028, the independent review's four reds): each is the review's own reproduction.

def unread_requests(titles, tag="c2", reason="draft"):
    """The rows Fleet's `request_rows` makes for requests to one session that has not taken them in (by default the real `draft` hold
    reason; `reason=None` is a delivery still `pending` with no reason recorded)."""
    views = []
    for i, title in enumerate(titles):
        ref = "tr-%d" % i
        views.append({"side": "out", "rows": {ref: {"state": "pending", **({"held": {"reason": reason}} if reason else {})}}, "body": "",
                      "record": {"id": "rq-%d" % i, "state": "open", "title": title, "updated": NOW - 180, "reports": [],
                                 "revisions": [{"n": 1, "state": "current", "label": "", "transfer_ref": ref}],
                                 "requester": {"name": "me"}, "recipient": {"harness": "claude", "session_id": "sid-" + tag, "name": "other"}}})
    with patch("time.time", return_value=NOW):
        return session_panel.request_rows(views, NOW, lambda harness, sid: tag,
                                          lambda harness, sid: {"model": "claude-opus-5-5", "effort": "xhigh"})


class UnreadDeliveryKeepsItsTitleTest(unittest.TestCase):
    TITLES = ("Check the cursor module tests", "Summarize popup width findings")

    def draw_unread(self, extra):
        rows = unread_requests(self.TITLES)
        script = r"""
const rows=JSON.parse(process.argv[2]).map(r=>({...r,paint:{harness:t(r.harness),model_text:t(r.model_text||'Opus 5.5'),effort:t(r.effort||'xhigh')}}));
""" + extra
        result = subprocess.run(["node", "-e", REQUEST_HEAD + script, str(RENDERER), json.dumps(rows)], capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return rows

    def test_two_unread_requests_to_one_session_are_told_apart_at_32_and_50_cells(self):
        rows = unread_requests(self.TITLES)
        for row in rows:
            # The backend's own words: the whole status (`awaiting delivery · <the draft reason>`) and its short head.
            self.assertTrue(row["status"].startswith(row["status_head"]) and len(row["status"]) > len(row["status_head"]), row)
        self.draw_unread(r"""
for(const width of [32,36,50]){
 const rule=s=>/^│ ╭─ \d+ REQUESTS/.test(s),v=draw(rows,width,40),out=lines(v);
 const at=out.findIndex(rule),bodies=[out[at+2],out[at+4]];
 const label=width+'\n'+out.join('\n');
 rows.forEach((r,i)=>{
  // (11-30, fix 2) the delivery word stands on the head row, the title keeps the row under it; at 32 cells the word is cut with `…`
  assert(out[at+1+2*i].includes(r.status_head.slice(0,12)),'word '+r.id+' '+label);
  assert(bodies[i].includes(r.title.slice(0,12)),'title '+r.id+' '+label);
 });
 assert.notEqual(bodies[0],bodies[1],label);
 for(const s of out)assert.equal(cells(s),width,label);
}
""")

    def test_where_the_row_has_room_the_whole_reason_stands_and_messages_always_reads_it_whole(self):
        rows = self.draw_unread(r"""
// a roomy row keeps the reason after the delivery word
{const out=lines(draw([{...rows[0],title:'Fix it'}],140,40)),at=out.findIndex(s=>s.includes('Fix it'));
 assert(out[at].includes(rows[0].status),out.join('\n'));}
// the MESSAGES popup reads the whole reason in the opened request (and the request's own details do too)
const opened=o=>view.messagesEntries({...o,open:{has:()=>true}}).flatMap(e=>[...e.rows,...(e.more||[])]);   // (12-22: the popup is a list; every one is opened here, its rows read one after another)
const body=opened({model:model(rows),columns:140,cellWidth:cells}).map(str);
assert(body.some(s=>s.includes(rows[0].status)),body.join('\n'));
""")
        self.assertIn(rows[0]["status"], [d[1] for d in rows[0]["details"]])

    def test_a_short_title_stays_whole_beside_the_delivery_word_and_a_status_with_no_short_head_reads_as_it_did(self):
        self.draw_unread(r"""
const short={...rows[0],title:'Hi'},out=lines(draw([short],36,40)),at=out.findIndex(s=>s.includes('Hi'));
assert(/  Hi · /.test(out[at]),out.join('\n'));
const plain={...rows[0],status:'partial answer',status_head:undefined,title:'Review the whole cursor module carefully'},o2=lines(draw([plain],36,40));
assert(o2.some(s=>/Review .* · partial answer/.test(s)),o2.join('\n'));
""")


# ---------------------------------------------------------------------------------------------------------------------------------------
# 11-30 (fix 2 of #2028, the second review's four reds): each is the review's own input, put in before the fix.

class UnreadTitlesAtTheSecondReviewsInputsTest(unittest.TestCase):
    """The two titles of one recipient's unread requests tell apart; the title row is cut as `main` cut it (the whole row less the indent)."""

    def drawn(self, titles, reason, width, height=40):
        rows = unread_requests(titles, reason=reason)
        script = r"""
const rows=JSON.parse(process.argv[2]).map(r=>({...r,paint:{harness:t(r.harness),model_text:t(r.model_text||'Opus 5.5'),effort:t(r.effort||'xhigh')}}));
const width=%d,v=draw(rows,width,%d),out=lines(v),at=out.findIndex(s=>/^│ ╭─ \d+ REQUESTS/.test(s));
const label=width+'\n'+out.join('\n');
for(const s of out)assert.equal(cells(s),width,label);
const inner=s=>s.replace(/^│ │ ?/,'').replace(/ *│ │$/,'');
const heads=[out[at+1],out[at+3]].map(inner),bodies=[out[at+2],out[at+4]].map(inner);
assert.notEqual(bodies[0],bodies[1],'bodies differ\n'+label);
rows.forEach((r,i)=>{
  // as much of the title as the row less its two-cell indent holds (`main` drew it so), cut with `…`
  const room=width-8-2,want=r.title.length<=room?r.title:r.title.slice(0,room-1)+'…';
  assert(bodies[i].startsWith(want)||bodies[i].includes(want),'title '+r.id+' wants '+want+'\n'+label);
  assert(heads[i].includes(r.status_head.split(' ')[0])||bodies[i].includes(r.status_head),'word '+r.id+'\n'+label);
});
""" % (width, height)
        result = subprocess.run(["node", "-e", REQUEST_HEAD + script, str(RENDERER), json.dumps(rows)], capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_two_unread_requests_with_no_reason_at_32_cells(self):
        self.drawn(("Check route hit bounds", "Summarize popup widths"), None, 32)

    def test_two_unread_requests_with_a_draft_reason_at_32_cells_with_one_lead(self):
        self.drawn(("Compare red footer", "Compare blue footer"), "draft", 32)

    def test_two_unread_requests_with_a_draft_reason_at_50_cells_with_one_lead(self):
        self.drawn(("Review the navigation red footer", "Review the navigation blue footer"), "draft", 50)


def thaw(value):
    return json.loads(json.dumps(value, default=lambda item: dict(item)))


class CalledUnitReadsTheSameRecordTest(unittest.TestCase):
    """Fleet's own record of a called `general/explore` goes through both projections; the bottom panel's KIND cell is read as drawn."""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("called_unit_fixture_1130", str(ROOT / "tools/fleet/tests/test_called_unit_show_1119.py"))
        cls.fixture = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cls.fixture
        spec.loader.exec_module(cls.fixture)

    def snapshot(self, field="other", unit="general/explore"):
        fx = self.fixture
        world = fx.World(self)
        rec, path = world.solo()
        world.solo_owner(rec, path)
        world.called(fx.CALLED, fx.OWNER, unit, field, "find the route word", "unit-explore")
        return world.snapshot(ledger=[rec["route_id"]])

    def bottom_called_row(self, snapshot):
        from fleet import session_line, session_panel as shown_panel
        fx = self.fixture
        key = "claude\0" + fx.SID
        labels, panels = session_line.session_route_status(snapshot, fx.NOW, include_details=True)
        values = {"harness": "claude", "model": "Opus 5.5", "effort": "xhigh", "ctx_pct": 31, "tag": "[4f]", "title": "main", "cwd": fx.CWD,
                  "branch": "main", "route_label": labels[key]}
        model = shown_panel.presentation(values, {"route_panels": {key: panels[key]}}, "claude", fx.SID, 114, now=fx.NOW)
        for name in ("head", "repo", "repo_side", "git", "git_side", "worktrees", "selected", "context", "context_side"):
            model[name] = [part(*piece) for piece in model[name]]
        model["context_gauges"] = [[part(*piece) for piece in parts] for parts in model.get("context_gauges", [])]
        for row in model["routes"]:
            paint(row)
        panel = render_panels([{"width": 114, "height": 25, "side": False, "model": model}])[0]
        return next(line for line in panel if "explore" in line and "Opus" in line)

    def kind_cell(self, line):
        # (the columns of the box: `│ │ <mark> <name> <doer> │ <gauge> │ <kind> … <time> │ │`)
        cells = [cell.strip() for cell in line.split("│")]
        at = next(i for i, cell in enumerate(cells) if "Opus" in cell)
        return cells[at + 2].split()[0] if cells[at + 2] else ""

    def test_the_bottom_panel_reads_explore_in_its_kind_cell_where_fleet_reads_it(self):
        fx = self.fixture
        snapshot = self.snapshot()
        item = fx.routes_of(snapshot)[0]["called"][0]
        self.assertEqual((item["field"], item["unit"]), ("other", "explore"))
        called = thaw(fx.routes_of(snapshot)[0]["called"])                    # (the panel reads Fleet's record from its JSON cache)
        fleet = tables.called_kind_parts(item)[0][0]
        self.assertEqual(fleet, "explore")
        # The same record, fed to the panel's projection as it stands, says the same.
        from fleet import session_line, session_panel as shown_panel
        record = session_line.called_tree(called, item["caller"], NOW)
        self.assertEqual(shown_panel.called_rows(record, NOW)[0]["kind_word"], fleet)
        self.assertEqual(self.kind_cell(self.bottom_called_row(snapshot)), fleet)

    def test_a_field_with_a_hue_and_an_older_record_without_a_field_read_as_they_did(self):
        fx = self.fixture
        called = thaw(fx.routes_of(self.snapshot("code", "qa/code-review"))[0]["called"])
        item = called[0]
        self.assertEqual(tables.called_kind_parts(item)[0][0], "code")
        from fleet import session_line, session_panel as shown_panel
        shown = shown_panel.called_rows(session_line.called_tree(called, item["caller"], NOW), NOW)[0]
        self.assertEqual((shown["kind_word"], shown["kind_field"]), ("code", "code"))
        old = {"unit": "code-review", "kind": "code", "marker": "working"}                # (no `field`: the old record's `kind`)
        self.assertEqual(shown_panel.called_rows([old], NOW)[0]["kind_word"], "code")
        self.assertEqual(tables.called_kind_parts(old)[0][0], "code")
        # a display word in `kind` that is no field is never taken for one
        self.assertNotIn("kind_word", shown_panel.called_rows([{"unit": "explore", "kind": "explore", "marker": "working"}], NOW)[0])
        self.assertEqual(tables.called_kind_parts({"unit": "explore", "kind": "explore"})[0][0], "unit")


def unit_route(name="qa/code-review", model="gpt-6.2-sol", pct=36, effort="high", harness="codex", now="Read the diff"):
    return {"id": "rt-u", "title": "Review the panel change", "state": "working", "shape": "solo", "capability": "unit", "field": "code",
            "worker_unit": name, "intensity": "quick", "role": "worker", "elapsed_min": 5,
            "owner_doer": {"harness": harness, "model": model, "effort": effort, "ctx_pct": pct, "now": now}}


def unit_row(panel, name="code-review"):
    """The unit's own row inside the box (its mark, then its name, then what the row still shows), or None where the box has none."""
    try:
        rows = box(panel)
    except StopIteration:
        return None
    return next((line for line in rows if re.match(r"[⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏●] " + re.escape(name), line.strip())), None)


def shown(panel, name, model, percent="55%"):
    row = unit_row(panel, name)
    return None if row is None else (name in row, model in row, percent in row)


class UnitRowOrderTest(unittest.TestCase):
    def test_the_model_and_the_percent_are_the_same_at_every_height(self):
        # The review's cases: a unit row at 36 and 34 cells keeps (or loses) the same words whether the panel has the rows for its
        # NOW or not (the aligned form and the one-row form read one order). The solo route beside it shows when the NOW rows go.
        solo = routes()[1]
        for width, model in ((36, "gpt-6.2-sol"), (34, "Haiku 4.5"), (34, "gpt-6.2-sol"), (36, "Haiku 4.5"), (40, "gpt-6.2-sol"), (44, "Haiku 4.5"),
                             (50, "gpt-6.2-sol"), (52, "Haiku 4.5")):
            with self.subTest(width=width, model=model):
                seen, forms = {}, set()
                for height in range(17, 71):
                    panel = draw(width, height, [solo, unit_route(model=model, pct=55)])
                    value = shown(panel, "code-review", model)
                    if value is not None:
                        seen[height] = value
                        forms.add(any("Read the diff" in line for line in panel))
                self.assertEqual(forms, {True, False}, "both the aligned form and the one-row form are drawn")
                self.assertEqual(len(set(seen.values())), 1, seen)

    def test_the_model_outlasts_the_percent_and_the_name_outlasts_both(self):
        # (the order the one-row form always had: effort, harness, percent, time, model; the name last. Where neither fits with the
        # other, the model stays; a percent beside the name alone stands where the model has no room at all.)
        want = {}
        for width in range(26, 61):
            row = unit_row(draw(width, 40, [unit_route(model="gpt-6.2-sol", pct=55)]))
            self.assertIsNotNone(row, width)
            want[width] = ("code-review" in row, "gpt-6.2-sol" in row, "55%" in row)
        self.assertTrue(all(name for name, _model, _pct in want.values()), want)
        for width in range(27, 61):
            # a narrower row never shows a model a wider one lacks
            if want[width - 1][1]:
                self.assertTrue(want[width][1], (width, want))
            # nor a percent a wider one lacks, unless the wider one shows the model in its place
            if want[width - 1][2] and not want[width][2]:
                self.assertTrue(want[width][1] and not want[width - 1][1], (width, want))
        # and the model and the percent stand together from the width where both fit
        self.assertTrue(want[60][1] and want[60][2], want)

    def test_a_long_unit_name_keeps_its_percent_across_the_width_where_the_gauge_appears(self):
        # 49 -> 50 cells: the five-cell gauge appears; the name and the percent alone fit at 49, 50 and 51, so all three keep the percent
        # (the gauge gives way to the number, never the whole reading), at every height.
        name = "qa/compare-the-session-panel-layouts"
        # (12-01, the tabs: the frame keeps rows as though the middle took 8, so no unit row stands in the box below 20 rows: the lowest height is 20, was 17.)
        for height in (20, 24, 40, 60):
            with self.subTest(height=height):
                got = {}
                for width in range(46, 60):
                    row = unit_row(draw(width, height, [routes()[1], unit_route(name=name, pct=55, model="gpt-6.2-sol")]), "compare-the-session-panel-layouts")
                    self.assertIsNotNone(row, (width, height))
                    got[width] = ("55%" in row, "gpt-6.2-sol" in row)
                self.assertTrue(all(got[w][0] for w in (49, 50, 51)), got)
                for width in range(47, 60):
                    if got[width - 1][0] and not got[width][0]:
                        self.assertTrue(got[width][1], (width, got))     # (only for the model that fits in its place)

    def test_the_elapsed_column_and_the_workers_box_follow_the_same_order(self):
        # A route's workers (their time at the row's end, the box's two cells narrower) lose words only in the order, never to a wider width.
        staged = {**routes()[0], "workers_live": [worker("codex", "gpt-6.2-sol", "high", 63, "", 12, role="worker")]}
        words = []
        for width in range(30, 56):
            panel = draw(width, 70, [staged])
            self.assertEqual(len(panel), 70)
            self.assertTrue(all(cell_width(line) == width for line in panel), width)
            text = "\n".join(box(panel))
            words.append(("63%" in text, "gpt-6.2-sol" in text, "12m" in text))
        for narrow, wide in zip(words, words[1:]):
            for a, b in zip(narrow, wide):
                self.assertFalse(a and not b, words)


class LegacyRouteKeepsItsTimeTest(unittest.TestCase):
    LEGACY = {"id": "rt-legacy", "title": "Legacy route", "state": "working", "ctx_pct": 40, "elapsed_min": 23}

    def test_a_route_with_no_kind_carries_its_time_on_its_first_row(self):
        for width in (30, 36, 44):
            with self.subTest(width=width):
                panel = draw(width, 40, [self.LEGACY])
                first = next(line for line in panel if "Legacy route" in line)
                self.assertRegex(first, r"Legacy route +23m ?│", panel)
                self.assertIn("40%", "\n".join(panel))
                self.assertTrue(all(cell_width(line) == width for line in panel))

    def test_a_long_title_gives_the_time_its_cells_first(self):
        long = {**self.LEGACY, "title": "A legacy route whose title is much longer than the rows of the box can hold in one go"}
        for width in (30, 36, 44):
            with self.subTest(width=width):
                panel = draw(width, 40, [long])
                first = next(line for line in panel if "A legacy" in line)
                self.assertRegex(first, r"23m ?│", panel)
                self.assertFalse(any(re.fullmatch(r"[│ ]*23m[│ ]*", line) for line in panel), panel)

    def test_it_spends_no_row_of_its_own_for_it_and_one_with_no_context_too(self):
        plain = {k: v for k, v in self.LEGACY.items() if k != "ctx_pct"}
        for route in (self.LEGACY, plain):
            rows = box(draw(36, 40, [route]))
            self.assertEqual(sum("23m" in line for line in rows), 1, rows)
            self.assertRegex(next(line for line in rows if "23m" in line), r"Legacy route")


class SecondReviewsUnitAndLegacyRowsTest(unittest.TestCase):
    """The second review's other two reds, each its own input."""

    def test_a_unit_whose_name_does_not_fit_keeps_its_model_when_the_height_brings_its_now_back(self):
        # 32 cells, `qa/compare-the-session-panel-layouts` + `deepseek-v4.1-flash` + 55% + a NOW: the model stays at 14 and at 18 cells high.
        name, model = "qa/compare-the-session-panel-layouts", "deepseek-v4.1-flash"
        for height in (14, 18):
            panel = draw(32, height, [unit_route(name=name, pct=55, model=model)])
            self.assertIn(model, "\n".join(box(panel)), "\n".join(panel))
            self.assertTrue(all(cell_width(line) == 32 for line in panel))
        # and in the same panel at every height from 12 to 60, the model that shows at one height shows at the next taller one
        seen = [model in "\n".join(box(draw(32, h, [unit_route(name=name, pct=55, model=model)])) or [""]) for h in range(14, 61)]
        self.assertTrue(all(seen), seen)

    def test_the_time_of_a_long_legacy_title_takes_its_cells_on_the_first_row_only(self):
        legacy = {**LegacyRouteKeepsItsTimeTest.LEGACY, "title": "Review route rows at all panel widths"}
        panel = draw(32, 40, [legacy])
        rows = box(panel)
        text = "\n".join(panel)
        first = next(i for i, line in enumerate(rows) if "Review route" in line)
        self.assertRegex(rows[first], r"23m$", text)
        self.assertIn("all panel widths", rows[first + 1], text)
        self.assertIn("40%", text)
        self.assertEqual(sum("23m" in line for line in rows), 1, rows)
        self.assertTrue(all(cell_width(line) == 32 for line in panel))


class MixedHeightTest(unittest.TestCase):
    """The review's mixed fixture at 32x40: four routes with two live workers each and long NOW values, one open request, three
    questions waiting, three backlog items. The box gave rows back; where they go is the panel's own allocation, which the review found
    gives a route's detail precedence over extra question previews and the backlog list."""

    def scene(self, width=32, height=40):
        rows = []
        for index, row in enumerate(routes()):
            workers = [worker("codex", "gpt-6.2-sol", "high", 63, LONG, 12), worker("opencode", "Atlas-Preview-XL", "", 82, LONG, 8)]
            rows.append({**row, "id": "rt-%d" % index, "shape": "staged", "stages": routes()[0]["stages"], "workers_live": workers})
        model = model_for(width, rows)
        t = lambda text, key="loc_repo": {"text": text, **style_components(key)}  # noqa: E731
        model["backlog_doc"] = {"word": "BACKLOG", "has_doc": True, "total": 3, "counts": {"fix": 1, "task": 1, "note": 1, "tbd": 0, "topics": 3},
                                "items": [{"mark": "", "text": "Backlog item %s" % name, "key": "i:" + name, "kind": "task"} for name in "abc"]}
        model["requests"] = [{**row, "paint": {"harness": part(row["harness"], "hb_claude")}} for row in unread_requests(["Check the cursor module tests"])[:1]]
        wait = lambda i: {"word": "answer", "answerable": True, "open": "S4:t%d@r" % i, "line": [t("Question number %d about the panel" % i)]}  # noqa: E731
        return {"width": width, "height": height, "model": model, "brief_value": {"count": 3, "answerable": True, "label": "QUESTIONS",
                                                                                      "waits": [wait(1), wait(2), wait(3)]}}

    def test_what_the_box_gave_back_goes_where_the_panels_allocation_puts_it(self):
        # 12-01 (the tabs): the frame (the head, NOW, the tab row, QUESTIONS, ...) gives way as though the middle took 8 rows, so QUESTIONS keeps every
        # preview before the box's detail gets a row; BACKLOG is the records tab's, not the work tab's. At 40 rows every route stands (its title) and its
        # request, three questions with them; the workers' rows come where the height has them (80 rows: all eight).
        # (12-02, the work tab's boxes: the box is the zone's, `DISPATCH`, and the work tab shows no request; the requests tab holds it.)
        panel = render_panels([self.scene()])[0]
        self.assertEqual(len(panel), 40)
        self.assertTrue(all(cell_width(line) == 32 for line in panel))
        text = "\n".join(panel)
        for word in ("DISPATCH", "REPO", "QUESTIONS"):
            self.assertIn(word, text)
        # every route the box holds stands; the open request does not (the requests tab's)
        for title in ("Quiet the", "Fix the narrow", "Find where", "Review the panel"):
            self.assertIn(title, text)
        self.assertNotIn("[c2]", text)
        self.assertNotIn("REQUESTS", text)
        requests = "\n".join(render_panels([{**self.scene(), "tab": "requests"}])[0])
        self.assertIn("[c2]", requests)
        self.assertIn("1 REQUESTS", requests)
        # the questions are the frame's: all three previews stand, none is traded for a route's detail; no backlog list in this tab
        self.assertEqual(sum("◑ answer" in line for line in panel), 3, text)
        self.assertEqual(sum("TASK" in line for line in panel), 0, text)
        # where the height has the rows, the box's detail comes whole: every worker (eight of them)
        tall = "\n".join(render_panels([self.scene(height=80)])[0])
        self.assertEqual(sum(bool(re.search(r"⠹ (worker|explore|code-review)", line)) for line in tall.split("\n")), 8, tall)

    def test_lower_heights_never_show_more_than_a_taller_one(self):
        counts = []
        for height in range(40, 17, -1):
            panel = render_panels([self.scene(height=height)])[0]
            self.assertEqual(len(panel), height)
            self.assertTrue(all(cell_width(line) == 32 for line in panel))
            counts.append(sum("Compare every" in line or "Check margins" in line for line in panel))
        self.assertEqual(counts, sorted(counts, reverse=True))

    def test_a_roomier_panel_shows_the_questions_and_the_backlog_the_box_did_not_leave_room_for(self):
        # 12-01 (the tabs): the questions stand in every tab; the backlog list stands in the records tab (the box is the work tab's).
        large = render_panels([self.scene(height=80)])[0]
        self.assertEqual(sum("◑ answer" in line for line in large), 3, "\n".join(large))
        self.assertEqual(sum("TASK" in line for line in large), 0, "\n".join(large))
        records = render_panels([{**self.scene(height=80), "tab": "records"}])[0]
        self.assertEqual(sum("◑ answer" in line for line in records), 3, "\n".join(records))
        self.assertEqual(sum("TASK" in line for line in records), 3, "\n".join(records))


if __name__ == "__main__":
    unittest.main()
