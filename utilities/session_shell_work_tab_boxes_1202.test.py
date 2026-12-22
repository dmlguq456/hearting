"""12-02 (the person: "그 direct / dispatch / request를 각각의 박스 혹은 구역으로 나누는것을 이제 고려해도 되지 않나 싶어서", then "안 1 · 상자
셋" on the pictures; then "그 request가 1개만 보일거면 굳이 여기에 왜 넣지..?" and "작업 탭에서 뺌"): beside the native area the work tab's routes
stand in a box per zone.

* a roomy work tab draws `╭─ 2 DIRECT ── ›─╮` and `╭─ 3 DISPATCH ── ›─╮`, each zone in its own box with its count and name on its top line, and no
  zone rule (before: one `5 ROUTE` box parted by `─ direct ─` and `─ dispatch ─` rules);
* a zone with no route has no box (dispatch alone, direct alone, no route at all);
* the work tab shows no request at any height (no request row, no REQUEST box, no `+N`); where the zone rules would give way the zones go
  back into the one box; at widths 32 to 90 and heights 14 to 60, with five sets of data, the middle never runs over and the work tab
  shows no fewer route rows than before;
* the frame stands on the same rows in every tab, and gives its three rows without a word exactly where a tab's middle grows with them, any
  tab's (the review of the boxes: with the requests out of the work tab, a records tab beside few requests showed less till it had a say);
* a press on a box's top line opens the route popup, a route row its route, a lower border nothing; no press is left where the request rows
  stood; the boxes scroll in place as the one box did;
* the tab row's `작업 N` is the sum of the DIRECT and DISPATCH counts;
* the requests tab's and the records tab's middles show no less at the same height (the messages fold only beside the request box taking
  its two-row form, at the pinned sizes) and are the same bytes where the frame gives its rows as before — the request rows are the one
  difference, and it is the intended one (12-01, the person: "request 형식에 모델명은 제외하게끔 하자. 모델은 바뀔수가 있으니까. 하네스까지만
  쓰면 될것 같네..": the head names the harness alone, the model and effort no longer drawn); the forms without tabs are the same bytes
  everywhere but their request rows;
* a row taller, the records tab shows no fewer BACKLOG items or MEM records nor rows of them, and never fewer than before its room (v4.90.2).
* each box's count pulses on its own: while dispatch alone runs the DIRECT count stands still in the head's state color.
"""
import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [
        sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"),
        "--direct-run", sys.executable, *sys.orig_argv[1:],
    ])

import hashlib
import importlib.util
import json
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "utilities"))

from tools.fleet import session_panel  # noqa: E402
from tools.fleet.palette import style_components  # noqa: E402

RENDERER = ROOT / "utilities/session-shell/panel-view.cjs"
# The work tab right before its boxes: one `N ROUTE` box, its zone rules and its one request (main with the records and requests tabs' room, a
# taller window asking the work tab again, the English tab names and the tab row's rule under it).
BEFORE = "50657b0e2"
TABS = ("work", "requests", "records")


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, ROOT / "utilities" / file)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


QUIET = _load("route_box_quiet_1130", "session_shell_route_box_quiet_1130.test.py")
PANEL_TABS = _load("session_shell_panel_tabs_1201", "session_shell_panel_tabs_1201.test.py")
NOW = QUIET.NOW


def doer(harness, model, effort, context, now):
    return {"harness": harness, "model": model, "effort": effort, "ctx_pct": context, "now": now}


def route(rid, title, shape, minutes, who, **extra):
    return {"id": rid, "title": title, "state": "working", "shape": shape, "capability": "autopilot-code", "field": "code",
            "intensity": "quick", "role": "owner", "elapsed_min": minutes, "owner_doer": doer(*who), **extra}


def routes_a():
    """가: direct 2, dispatch 3 (a team at its review stage with two workers, a solo owner, a unit)."""
    opus, sonnet, haiku = ("claude", "Opus 5.5", "xhigh", 34, "Edit the tab row"), ("claude", "Sonnet 5.5", "high", 27, "Measure the popup"), \
        ("claude", "Haiku 5.5", "medium", 12, "Search the panel")
    team = route("rt-team", "Split the route box into zones", "staged", 47, ("claude", "Opus 5.5", "xhigh", 41, "Join the two reviews"),
                 intensity="standard", role="worker",
                 stages=[{"name": "plan", "st": "done"}, {"name": "execute", "st": "done"}, {"name": "review", "st": "active"},
                         {"name": "test", "st": "pending"}, {"name": "report", "st": "pending"}],
                 workers_live=[QUIET.worker("codex", "gpt-6.2-sol", "high", 63, "Check the zone rules", 6, stage="review"),
                               QUIET.worker("opencode", "Atlas-Preview-XL", "", 52, "Check the low window", 5, stage="review")])
    return [route("rt-d1", "Rename the tab words in the panel", "direct", 4, opus),
            route("rt-d2", "Answer the review note", "direct", 1, opus, capability="autopilot-docs", field="docs", intensity=""),
            team, route("rt-solo", "Fix the narrow popup", "one-shot-owner", 9, sonnet),
            route("rt-explore", "Find where the zone rule is drawn", "solo", 3, haiku, capability="unit", field="other",
                  worker_unit="general/explore", role="worker")]


def routes_many():
    """경로 많음: direct 3 and dispatch 12, some waiting, stopped or finished."""
    who = ("codex", "gpt-6.2-sol", "high", 40, "Work on it")
    direct = [route("rt-m-d%d" % i, "Direct work number %d of three" % i, "direct", 2 + i, who) for i in range(3)]
    kinds = ("working", "working", "blocked", "idle", "working", "stopped")
    dispatch = [route("rt-m-%02d" % i, "Dispatched route number %d with a title" % i, "one-shot-owner", 5 + i, who, state=kinds[i % 6])
                for i in range(12)]
    return direct + dispatch


def view(i, side, state, title, tag, reports=()):
    ref = "tr-%d" % i
    return {"side": side, "rows": {ref: {"state": "received"}}, "body": "",
            "record": {"id": "rq-%06d" % i, "state": state, "title": title, "updated": NOW - 120 * (i + 1), "reports": list(reports),
                       "revisions": [{"n": 1, "state": "current", "label": "", "transfer_ref": ref}],
                       "requester": ({"name": "me"} if side == "out" else {"harness": "codex", "session_id": "sid-" + tag, "name": "other"}),
                       "recipient": ({"harness": "claude", "session_id": "sid-" + tag, "name": "other"} if side == "out" else {"name": "me"})}}


def requests_a():
    """가's four requests: two received to answer, one sent and open, one sent and partly answered."""
    views = [view(0, "in", "open", "Check the zone rule colors", "b2"), view(1, "in", "open", "Review the tab row words", "c3"),
             view(2, "out", "open", "Measure the low window rows", "d4"),
             view(3, "out", "partial", "Compare two box forms", "e5", reports=[{"at": NOW - 90, "transfer_ref": "tr-x"}])]
    tags = {"sid-b2": "b2", "sid-c3": "c3", "sid-d4": "d4", "sid-e5": "e5"}
    with patch("time.time", return_value=NOW):
        rows = session_panel.request_rows(views, NOW, lambda h, sid: tags.get(sid, ""), lambda h, sid: {"model": "claude-opus-5-5", "effort": "xhigh"})
    for row in rows:
        row["paint"] = {name: QUIET.part(row[name], row.get(key) or "dim") for name, key in
                        (("harness", "harness_key"), ("model_text", "model_key"), ("effort", "effort_key")) if row.get(name)}
    return rows


USAGE = [{"harness": h, "parts": [QUIET.part("5h"), QUIET.part(" " + a, "lvl_g"), QUIET.part(" │ "), QUIET.part("7d"), QUIET.part(" " + b, "lvl_g")],
          "columns": ["5h", "7d"]} for h, a, b in (("claude", "12%", "52%"), ("codex", "8%", "31%"), ("opencode", "3%", "9%"))]
RESOURCES = [{"host": [QUIET.part("atlas", "loc_repo")], "brief": [[QUIET.part("GPU 2/4")], [QUIET.part("CPU 34%")], [QUIET.part("MEM 61%")]]},
             {"host": [QUIET.part("borealis", "loc_repo")], "brief": [[QUIET.part("GPU 0/8")], [QUIET.part("CPU 5%")]]}]


LONG = ("Review is ready: the records tab keeps its frame and the second rows fold first",
        "Please check the tab row count and the press areas before the merge", "Short of rows the second rows of the oldest messages give way first")


LONGER = ("Every memory here is long so that it takes a second row in the records tab",
          "Mail and messengers are read only and nothing is ever sent from the panel", "PRs are written in English and end with the attribution line")


def rich(said=(*LONG, "ok", "started"), kept=(LONG[0], "Short one", LONG[1], "Mail is read only", LONG[2], "PRs in English")):
    """MESSAGES five (three long), STATUS, BACKLOG eight items and MEM six records (three long): what the requests and records tabs show."""
    messages = [{"way": "←", "who": "[b2]", "harness": "codex", "when": "09:0%d" % i, "kind": "notice", "text": text, "body": text}
                for i, text in enumerate(said)]
    items = [{"key": "i:%d" % i, "mark": "", "text": text, "kind": ("fix", "task", "note")[i % 3], "state": "ready", "date": "2026-11-%d" % (20 + i)}
             for i, text in enumerate(("Fit long titles", "Fold the strip", "Count the jobs", "Keep the frame", "Name the tabs", "Sixth", "Seventh",
                                       "Eighth"))]
    memory = [{"text": text, "kind": "decision", "age": "%dh" % i, "scope": "project", "tier": "durable", "group": "guide"}
              for i, text in enumerate(kept)]
    return {"messages": messages, "status_doc": {"word": "STATUS", "has_doc": True, "total": 5, "items": []},
            "backlog_doc": {"word": "BACKLOG", "has_doc": True, "total": 128, "counts": {"topics": 39, "items": 128}, "items": items},
            "memory_items": memory}


def many_requests():
    """Seventeen requests, two to answer."""
    rows = requests_a()
    return [{**rows[i % 4], "id": "rq-%06d" % i, "side": "in" if i < 2 else "out", "state": "open"} for i in range(17)]


def questions(n):
    return {"count": n, "answerable": True, "label": "QUESTIONS",
            "waits": [{"word": "answer wait", "answerable": True, "open": "S4:%d" % i, "line": [{"text": "Which order %d?" % (i + 1)}]}
                      for i in range(n)]}


_STYLES = []


def styles():
    if not _STYLES:
        import session_shell
        _STYLES.append({key: style_components(key, colors=256, no_color=False) for key in session_shell.PANEL_STYLE_KEYS})
    return _STYLES[0]


# 가 and 나 as the person saw them; then many routes, three questions, RESOURCES, and four with what the requests and records tabs show (MESSAGES,
# STATUS, BACKLOG, MEM): one with seventeen requests and a question; 기억, one received request beside long records and no question (the review
# of the boxes: there the records tab showed less till its own middle had a say in the frame's rows); 두줄, every message and record long, a
# question. A data set: its routes, its requests, its questions, whether it has RESOURCES, what MESSAGES and the records hold (or nothing).
ALL_LONG = (*LONG, *LONGER)
DATA = {"가": (routes_a, requests_a, 0, False, None), "나": (lambda: routes_a()[3:4], list, 0, False, None),
        "많음": (routes_many, requests_a, 0, False, None), "질문3": (routes_a, requests_a, 3, False, None),
        "자원": (routes_a, requests_a, 0, True, None), "기록": (routes_a, requests_a, 0, False, rich),
        "요청17": (routes_a, many_requests, 1, False, rich),
        "기억": (lambda: routes_a()[2:4], lambda: requests_a()[:1], 0, False, lambda: rich(LONG[:2], ALL_LONG)),
        "두줄": (lambda: routes_a()[1:4], lambda: requests_a()[:3], 1, False, lambda: rich((*ALL_LONG, *LONG[:2]), ALL_LONG)),
        "direct": (lambda: routes_a()[:2], list, 0, False, None), "없음": (list, requests_a, 0, False, None)}
FIVE = ("가", "나", "많음", "질문3", "자원")


def model(name, width):
    rows, reqs, _, resources, records = DATA[name]
    built = QUIET.model_for(width, rows())
    built.update(requests=reqs(), usage=USAGE, styles=styles(), colors=256)
    if resources:
        built["resources"] = RESOURCES
    if records:
        built.update(records())
    return built


SCRIPT = r"""
const pv=require(process.argv[1]),crypto=require('crypto');
const given=JSON.parse(require('fs').readFileSync(0,'utf8'));
// (12-07, panel supervision piece D) The head as it stood before the steward button: its `⚐` (no fixture here is a steward), the
// two cells after it and its press out, the line as long again; the glyph, number and harness are compared as before.
const unflag=r=>{const at=r.findIndex(p=>p.text==='⚐');if(at<0||r[at+1]?.text!==' '||r[at+2]?.text!==' ')return r;
  const out=[...r.slice(0,at),...r.slice(at+3)],line=out.findIndex(p=>/^─+$/.test(p.text));if(line>=0)out[line]={...out[line],text:out[line].text+'───'};return out;};
// 12-18: the document buttons wear the one button shape and no row ends in the press arrow:
// trimmed/dropped here so the comparison reads words and places, not the dress (as panel_tabs).
const undress=r=>{const out=[];for(let i=0;i<r.length;i++){const p=r[i];
  if(String(p.text).trim()==='›'){if(String(r[i+1]?.text||'').startsWith('─')){if(out.at(-1)?.text===' ')out[out.length-1]={...out.at(-1),text:'─'};out.push({...p,text:'─'});}else if(out.at(-1)?.text===' ')out.pop();continue;}
  out.push(p.role==='button'?{...p,text:String(p.text).trim()}:p);}return out;};
const maskText=s=>{let r=s.replace(/›/g,'─');
  const seg=r.split('│');
  if(seg.length>2&&seg[1].trim()&&!seg[1].includes('╭')&&!r.includes('NOW')&&(seg[1].includes('hearting')||/STATUS|BACKLOG|─\s+─|…/.test(seg.slice(2).join('│')))){const mid=seg[1].split(/\s+(?:STATUS|BACKLOG)\b/)[0].replace(/…\s*$/,'').trimEnd();r='│'+mid+' │';}
  if(/^│ {9}/.test(r))r=r.replace(/^(│ {9}\S+)[\s\S]*│$/,'$1 … │');
  r=r.replace(/\s*(STATUS|BACKLOG)(?:\s+\+?\d+(?:\s*·\s*\+?\d+\+?)?)?[^│]*/g,' $1').replace(/ ─(?= *│$)/,'').replace(/\s*─+(?= *│$)/,' ').replace(/\s+\S+(?: \S+)* ?…(?= *│$)/,' …').replace(/[↑↓] ?\d+( more)?/g,'↑more');
  return r.replace(/ +(?=│$)/,' ').replace(/─ ─+(?=[╮╯])/g,m=>m.replace(' ','─'));};
const normHit=h=>['popup:STATUS','popup:BACKLOG'].includes(h.action)?{...h,left:0,right:0}:{...h,action:h.action.replace(/^(popup:MESSAGES):request:.*/,'$1')};   // (12-22: a request row's press names its request)
const out=given.cases.map(c=>{
  const args={width:c.width,height:c.height,side:c.side??true,fill:true,state:'working',harness:'codex',frame:2,model:given.models[c.model],
    background:'dark',configuration:{theme:'terminal',rule_motion:'off'},folded:c.folded??false,routeScroll:c.scroll??0};
  if(c.tab!==undefined)args.tab=c.tab;
  if(c.questions)args.brief=()=>given.questions[c.questions];
  if(c.settings!==undefined)args.settings={index:c.settings,value:{...pv.defaults}};
  args.tabGap=false;   // (12-22: the empty row over the tab row, `session_shell_panel_tab_gap_1222`, is set aside here: with it the panel is the one a row lower without it.)
  if(c.probe)return {gives:!!pv.render(args,true)};
  const v=pv.render(args);
  const rows=v.rows.map(r=>r.map(p=>p.text).join(''));
  const lean={rows:v.rows.map((r,i)=>undress(i?r:unflag(r))),hits:v.hits.filter(h=>h.action!=='steward')};
  if(c.lean)return {rows:lean.rows.map(r=>r.map(p=>p.text).join('')),hits:lean.hits,routeArea:v.routeArea,digest:crypto.createHash('sha256').update(JSON.stringify({rows:lean.rows.map(r=>maskText(r.map(p=>p.text).join(''))),hits:lean.hits.map(normHit)})).digest('hex')};
  return {rows,parts:v.rows,hits:v.hits,routeArea:v.routeArea};
});
process.stdout.write(JSON.stringify(out));
"""


def render(cases, renderer=RENDERER, models=None):
    """Each case: `data` (a DATA name, or a key of `models`), `width`, `height` and the render's own keys (`probe`: the tab's own answer
    to whether the frame's three rows let its middle stand larger)."""
    models = dict(models or {})
    for case in cases:
        key = "%s/%d" % (case["data"], case["width"])
        if case["data"] in DATA and key not in models:
            models[key] = model(case["data"], case["width"])
    given = {"models": models, "questions": {str(n): questions(n) for n in (1, 2, 3)},
             "cases": [{**case, "model": "%s/%d" % (case["data"], case["width"]) if case["data"] in DATA else case["data"],
                        "questions": str(DATA[case["data"]][2]) if DATA.get(case["data"], (0, 0, 0))[2] else None} for case in cases]}
    done = subprocess.run(["node", "-e", SCRIPT, str(renderer)], input=json.dumps(given), check=True, capture_output=True, text=True, timeout=900)
    return json.loads(done.stdout)


def before_renderer(directory):
    path = Path(directory) / "panel-view-before.cjs"
    path.write_text(subprocess.check_output(["git", "show", BEFORE + ":utilities/session-shell/panel-view.cjs"], cwd=ROOT, text=True, timeout=10),
                    encoding="utf-8")
    return path


def rows_of(view, test):
    return len({h["row"] for h in view["hits"] if test(str(h["action"]), h["row"])})


def route_rows(view):
    """The rows a route's press opens (`popup:ROUTE:<id>`): the route rows the work tab shows."""
    return rows_of(view, lambda action, row: action.startswith("popup:ROUTE:"))


def counts(view):
    """What the middles show, five counts: route rows, request rows (in the requests box), MESSAGES rows, BACKLOG rows, MEM rows."""
    area = view.get("routeArea") or {"top": -1, "bottom": -2}
    inside = lambda row: area["top"] <= row <= area["bottom"]
    return (route_rows(view), rows_of(view, lambda action, row: action.startswith("popup:MESSAGES") and inside(row)),
            rows_of(view, lambda action, row: action == "popup:MESSAGES" and not inside(row)),
            rows_of(view, lambda action, row: action.startswith("popup:BACKLOG")), rows_of(view, lambda action, row: action.startswith("popup:MEM")))


def heads(rows):
    """The route boxes' top lines, as `(row, head)`: `2 DIRECT`, `3 DISPATCH`, `5 ROUTE`."""
    found = []
    for i, row in enumerate(rows):
        m = re.match(r"│ ╭─ ((?:\d+ )?(?:DIRECT|DISPATCH|ROUTE|REQUEST\w*))\b", row)
        if m:
            found.append((i, m.group(1)))
    return found


# The sweep the low-window scenes share: nine data sets, five widths, heights 14 to 62 (60 and the two above it, which a tab of the renderer before asks), three tabs.
SWEEP_DATA = FIVE + ("기록", "요청17", "기억", "두줄")
WIDTHS = (32, 36, 50, 60, 90)
HEIGHTS = range(14, 63)
_SWEEP = {}


def sweep():
    """`(before, after)`: each `{(data, width, height, tab): view}`."""
    if not _SWEEP:
        cases = [{"data": d, "width": w, "height": h, "tab": t, "lean": True} for d in SWEEP_DATA for w in WIDTHS for h in HEIGHTS for t in TABS]
        with tempfile.TemporaryDirectory() as scratch:
            old = render(cases, before_renderer(scratch))
        new = render(cases)
        key = lambda c: (c["data"], c["width"], c["height"], c["tab"])
        _SWEEP["views"] = ({key(c): v for c, v in zip(cases, old)}, {key(c): v for c, v in zip(cases, new)})
    return _SWEEP["views"]


EMPTY, RULE, BAR, TAB_ROW, words = PANEL_TABS.EMPTY, PANEL_TABS.RULE, PANEL_TABS.BAR, PANEL_TABS.TAB_ROW, PANEL_TABS.words
# A request's own row: the mark first (`→ [6c] …`, `✓ → …`); the title's row two cells in is not one.
REQUEST_ROW = re.compile(r"^│ │ [→←✓✕] ")
# The tab names in every screen language (the catalog's): the work tab's count is read by either.
NAMES = json.loads((ROOT / "tools/i18n/messages.json").read_text(encoding="utf-8"))["messages"]
WORK_COUNT = re.compile("(?:%s) (\\d+)" % "|".join(map(re.escape, NAMES["fleet.session_panel.tab_work"].values())))


def without_request_rows(rows):
    """The panel's rows but its request rows: 12-01 (the person: "request 형식에 모델명은 제외하게끔 하자. 모델은 바뀔수가 있으니까.
    하네스까지만 쓰면 될것 같네..") the request head names the harness alone, the one intended difference from the before renderer."""
    return [row for row in rows if not REQUEST_ROW.match(row)]


def gave(rows):
    """Whether the frame gave its three rows without a word (no rule or empty row under the tab row, no rule above it)."""
    at = PANEL_TABS.find(rows, TAB_ROW)
    return not EMPTY.fullmatch(rows[at + 1]) and not BAR.fullmatch(rows[at + 1]) and not any(RULE.fullmatch(row) for row in rows[:at])


def middle_words(rows):
    head, foot, _ = PANEL_TABS.Frame.frame(rows)
    return len(words(rows[len(head):foot]))


def under_tab_row(view):
    """The rows under the tab row and its rule (a press on the rule is the tab row's own), and the presses on them."""
    at = PANEL_TABS.find(view["rows"], TAB_ROW)
    at += 1 if BAR.fullmatch(view["rows"][at + 1]) else 0
    return at, view["rows"][at + 1:], [h for h in view["hits"] if h["row"] > at]


def items(view, kind):
    """The BACKLOG items or MEM records a records tab shows (each press opens one), and the rows they take."""
    hits = [h for h in view["hits"] if h["action"].startswith("popup:%s:" % kind)]
    return len({h["action"] for h in hits}), len({h["row"] for h in hits})


RECORDS_DATA = ("기록", "요청17", "기억", "두줄")
V4_90_2 = "6558fe8b6"   # the records tab before its room: three BACKLOG items and three MEM records at most


class WorkTabBoxes(unittest.TestCase):
    def test_1_a_roomy_work_tab_stands_each_zone_in_its_own_box(self):
        for view, width in zip(render([{"data": "가", "width": width, "height": 60, "tab": "work"} for width in (36, 60)]), (36, 60)):
            rows = view["rows"]
            found = heads(rows)
            self.assertEqual([h for _, h in found], ["2 DIRECT", "3 DISPATCH"], "\n".join(rows))
            (direct, _), (dispatch, _) = found
            for at in (direct, dispatch):
                self.assertTrue(rows[at].endswith("─╮ │"), rows[at])
            # the DIRECT box closes right above the DISPATCH box, and no zone rule stands in either
            self.assertTrue(rows[dispatch - 1].startswith("│ ╰─") and rows[dispatch - 1].endswith("╯ │"), rows[dispatch - 1])
            self.assertFalse(any(re.search(r"│ │ ─ (direct|dispatch|request) ─", row) for row in rows), "\n".join(rows))
            # the name in its zone's color, the line in it one rung down
            name = next(p for p in view["parts"][direct] if p["text"] == "DIRECT")
            line = next(p for p in view["parts"][direct] if p["text"] == "╭")
            self.assertEqual(name.get("foreground"), styles()["zone_direct"].get("foreground"))
            self.assertEqual(line.get("foreground"), styles()["zoned_direct"].get("foreground"), width)

    def test_2_a_zone_with_no_route_has_no_box(self):
        dispatch, direct, none = render([{"data": d, "width": 36, "height": 45, "tab": "work"} for d in ("나", "direct", "없음")])
        self.assertEqual([h for _, h in heads(dispatch["rows"])], ["1 DISPATCH"])
        self.assertEqual([h for _, h in heads(direct["rows"])], ["2 DIRECT"])
        self.assertFalse([h for _, h in heads(none["rows"]) if "DIRECT" in h or "DISPATCH" in h], "\n".join(none["rows"]))
        for view in (dispatch, direct, none):
            self.assertFalse(any("─ direct" in row or "─ dispatch" in row for row in view["rows"]))

    def test_3_low_windows_keep_the_boxes_show_no_request_and_no_fewer_routes(self):
        old, new = sweep()
        shown_old = shown_new = grew = 0
        for (data, width, height, tab), view in new.items():
            if tab != "work" or height > 60:
                continue
            where = (data, width, height)
            self.assertEqual(len(view["rows"]), height, where)
            _, rows, hits = under_tab_row(view)
            self.assertFalse(any("REQUEST" in row or "─ request" in row or "← [" in row or "→ [" in row or re.search(r" \+\d+ ─", row)
                                 for row in rows), where)
            self.assertFalse([h["action"] for h in hits if h["action"].startswith(("popup:MESSAGES", "tab:requests"))], where)
            # where routes stand, they stand in their zones' boxes
            self.assertTrue(all("DIRECT" in h or "DISPATCH" in h for _, h in heads(view["rows"])), (where, view["rows"]))
            was, now = route_rows(old[where + ("work",)]), route_rows(view)
            self.assertGreaterEqual(now, was, where)
            shown_old, shown_new, grew = shown_old + was, shown_new + now, grew + (now > was)
        # the route rows the before renderer showed over the sweep, the ones shown now, the sizes that show more
        self.assertEqual((shown_old, shown_new, grew), PINNED_ROUTE_ROWS)

    def test_4_the_frame_stands_alike_and_gives_where_any_tab_grows(self):
        old, new = sweep()
        for data in SWEEP_DATA:
            for width in WIDTHS:
                for height in range(14, 61):
                    views = [new[(data, width, height, tab)] for tab in TABS]
                    end = len(PANEL_TABS.Frame.frame(views[0]["rows"])[0]) - 1
                    frames = [PANEL_TABS.Frame.frame(view["rows"], end) for view in views]
                    for tab, other in zip(TABS[1:], frames[1:]):
                        self.assertEqual(frames[0], other, (data, width, height, tab))
        # the frame gives its three rows exactly where a tab's own ladder grows with them, any tab's (before: the work tab's alone): where the
        # tabs answer as the work tab did before, the frame is the one before; where they give and it did not, it is up to three rows shorter
        # (those of the three still standing) with the same words, and the other way round
        places = [(d, w, h) for d in SWEEP_DATA for w in (36, 60) for h in range(14, 61)]
        cases = [{"data": d, "width": w, "height": h, "tab": t, "probe": True} for d, w, h in places for t in TABS]
        answers = render(cases)
        with tempfile.TemporaryDirectory() as scratch:
            before = render(cases[::3], before_renderer(scratch))
        moved = 0
        for i, where in enumerate(places):
            gives, gave_before = any(answer["gives"] for answer in answers[3 * i:3 * i + 3]), before[i]["gives"]
            (head, _, foot), (head0, _, foot0) = PANEL_TABS.Frame.frame(new[where + ("work",)]["rows"]), PANEL_TABS.Frame.frame(old[where + ("work",)]["rows"])
            if gives == gave_before:
                self.assertEqual((PANEL_TABS.without_doc_buttons(head), PANEL_TABS.without_doc_buttons(foot)),
                                 (PANEL_TABS.without_doc_buttons(head0), PANEL_TABS.without_doc_buttons(foot0)), where)
                continue
            moved += 1
            self.assertEqual(words(PANEL_TABS.without_doc_buttons(head + foot)), words(PANEL_TABS.without_doc_buttons(head0 + foot0)), where)
            self.assertIn((len(head0 + foot0) - len(head + foot)) * (1 if gives else -1), (1, 2, 3), where)
        self.assertGreater(moved, 0)

    def test_5_presses_have_no_dead_place_and_the_boxes_scroll(self):
        view, = render([{"data": "가", "width": 36, "height": 60, "tab": "work"}])
        rows, (direct, dispatch) = view["rows"], [at for at, _ in heads(view["rows"])]
        end = next(i for i in range(dispatch, len(rows)) if rows[i].startswith("│ ╰"))
        actions = {row: {h["action"] for h in view["hits"] if h["row"] == row} for row in range(direct, end + 1)}
        self.assertEqual(actions[direct], {"popup:ROUTE"})
        self.assertEqual(actions[dispatch], {"popup:ROUTE"})
        self.assertEqual(actions[dispatch - 1], set())   # the DIRECT box's lower border
        self.assertEqual(actions[end], set())
        for row in range(direct + 1, end):
            if row not in (dispatch - 1, dispatch):
                self.assertEqual(len(actions[row]), 1, rows[row])
                self.assertTrue(next(iter(actions[row])).startswith("popup:ROUTE:rt-"), rows[row])
        # many routes in a low window: the boxes scroll as the one box did, the wheel's area from the first box's top to the last one's end
        first, = render([{"data": "많음", "width": 36, "height": 24, "tab": "work"}])
        area = first["routeArea"]
        self.assertGreater(area["max"], 0)
        shown = first["rows"][area["top"]:area["bottom"] + 1]
        self.assertTrue(shown[0].startswith("│ ╭─ 3 DIRECT") and shown[-1].startswith("│ ╰") and "↓" in shown[-1], shown)
        last, = render([{"data": "많음", "width": 36, "height": 24, "tab": "work", "scroll": area["max"]}])
        area = last["routeArea"]
        shown = last["rows"][area["top"]:area["bottom"] + 1]
        self.assertTrue(shown[0].startswith("│ ╭─ 12 DISPATCH") and "↑" in shown[0], shown)
        self.assertNotIn("↓", shown[-1])

    def test_6_the_tab_row_count_is_the_heads_sum(self):
        finished = model("가", 60)
        finished["routes"][4] = {**finished["routes"][4], "state": "done", "kind": "done", "outcome": "PASS", "outcome_key": "lvl_g"}
        finished.update(route_count=4, route_total=4)
        cases = [{"data": d, "width": 60, "height": 60, "tab": "work"} for d in ("가", "나", "많음", "direct")]
        cases.append({"data": "finished", "width": 60, "height": 60, "tab": "work"})
        for case, view in zip(cases, render(cases, models={"finished": finished})):
            tab = view["rows"][PANEL_TABS.find(view["rows"], TAB_ROW)]
            work = int(WORK_COUNT.search(tab).group(1))
            self.assertEqual(work, sum(int(h.split()[0]) for _, h in heads(view["rows"])), (case["data"], view["rows"]))
        self.assertIn("PASS", "".join(view["rows"]))

    def test_7_the_requests_and_records_tabs_show_no_less_and_the_forms_without_tabs_are_the_same(self):
        old, new = sweep()
        same = drops_old = drops_new = folds = most = 0
        for data in SWEEP_DATA:
            for width in WIDTHS:
                for height in range(14, 61):
                    where = (data, width, height)
                    for tab in ("requests", "records"):
                        was, now = old[where + (tab,)], new[where + (tab,)]
                        (_, req0, msg0, log0, mem0), (_, req1, msg1, log1, mem1) = counts(was), counts(now)
                        self.assertGreaterEqual(middle_words(now["rows"]), middle_words(was["rows"]), where + (tab,))
                        self.assertTrue(req1 >= req0 and log1 >= log0 and mem1 >= mem0, where + (tab,))
                        # (the messages fold only beside more request rows: the box taking its two-row form, as a taller window's does;
                        # where and how far is pinned below)
                        self.assertTrue(msg1 >= msg0 or req1 > req0, where + (tab,))
                        folds, most = folds + (msg1 < msg0), max(most, msg0 - msg1)
                        # where the frame gives its rows at the same heights as before (here and the two rows above, which a tab of the renderer before asks): the same bytes,
                        # the requests tab but its request rows (12-01: the head names the harness alone, the one intended difference)
                        if all(gave(old[(data, width, h, "work")]["rows"]) == gave(new[(data, width, h, "work")]["rows"]) for h in range(height, height + 3)):
                            if tab == "requests":
                                self.assertEqual(PANEL_TABS.without_doc_buttons(without_request_rows(now["rows"])),
                                                 PANEL_TABS.without_doc_buttons(without_request_rows(was["rows"])), where + (tab,))
                            else:
                                self.assertEqual(now["digest"], was["digest"], where + (tab,))
                            same += 1
                    # a row taller shows less no more often than before
                    for views, add in ((old, 0), (new, 1)):
                        for tab in TABS:
                            low, high = counts(views[where + (tab,)]), counts(views[(data, width, height + 1, tab)])
                            dropped = any(b < a for a, b in zip(low, high)) and not (tab == "requests" and high[1] > low[1])
                            if add:
                                drops_new += dropped
                            else:
                                drops_old += dropped
        self.assertLessEqual(drops_new, drops_old)
        self.assertEqual((same, drops_old, drops_new), PINNED_TABS)
        # the sizes where the messages fold beside the two-row request box, and the most message rows one of them folds
        self.assertEqual((folds, most), PINNED_FOLDS)
        # the bottom layout, the folded strip and the settings screen: the same bytes as before, with any tab,
        # but their request rows (12-01: the head names the harness alone, the one intended difference).
        # The settings screen's bytes are pinned to its new screen instead (PINNED_SETTINGS_DIGESTS).
        forms = [{"side": False, "height": height} for height in (6, 8, 12, 20)] + [{"side": True, "folded": True, "height": 40},
                 {"side": False, "folded": True, "height": 10}]
        cases = [{"data": d, "width": w, "lean": True, **form, **({"tab": t} if t else {})} for d in ("가", "요청17") for w in (36, 69, 100)
                 for form in forms for t in (None, *TABS)]
        with tempfile.TemporaryDirectory() as scratch:
            before = render(cases, before_renderer(scratch))
        for case, was, now in zip(cases, before, render(cases)):
            mask = PANEL_TABS.without_the_button_row if case.get("side") is False and not case.get("folded") else PANEL_TABS.without_doc_buttons
            self.assertEqual(mask(without_request_rows(now["rows"])), mask(without_request_rows(was["rows"])), case)
            self.assertEqual((PANEL_TABS.norm_button_hits(now["hits"]), now.get("routeArea")),
                             (PANEL_TABS.norm_button_hits(was["hits"]), was.get("routeArea")), case)
        settings_forms = [{"side": True, "height": 30, "settings": 2}, {"side": True, "height": 12, "settings": 0}]
        settings_cases = [{"data": d, "width": w, "lean": True, **form, **({"tab": t} if t else {})}
                          for d in ("가", "요청17") for w in (36, 69, 100) for form in settings_forms for t in (None, *TABS)]
        for case, now in zip(settings_cases, render(settings_cases)):
            digest = hashlib.sha256(json.dumps({"rows": now["rows"], "hits": now["hits"]},
                                                ensure_ascii=False, sort_keys=True).encode()).hexdigest()
            self.assertEqual(digest, PINNED_SETTINGS_DIGESTS[(case["width"], case["height"], case["settings"])], case)


    def test_8_a_taller_records_tab_never_shows_fewer_items_or_rows(self):
        # (12-02, the review of the records tab's room and of the boxes: a row taller, the records tab shows no fewer BACKLOG items or MEM
        # records, nor fewer rows of them, at widths 32 to 90 and heights 14 to 60, the frame giving its rows or not.)
        old, new = sweep()
        for data in RECORDS_DATA:
            for width in WIDTHS:
                for height in range(14, 60):
                    low, high = new[(data, width, height, "records")], new[(data, width, height + 1, "records")]
                    for kind in ("BACKLOG", "MEM"):
                        self.assertGreaterEqual(items(high, kind), items(low, kind), (data, width, height, kind))

    def test_9_what_the_records_tab_showed_before_its_room_stays(self):
        # (12-02, the same review: before its room, v4.90.2, the records tab showed three BACKLOG items and three MEM records at most; at no
        # size does it show fewer of them now.)
        cases = [{"data": d, "width": w, "height": h, "tab": "records", "lean": True} for d in RECORDS_DATA for w in WIDTHS for h in range(14, 61)]
        with tempfile.TemporaryDirectory() as scratch:
            path = Path(scratch) / "panel-view-v4.90.2.cjs"
            path.write_text(subprocess.check_output(["git", "show", V4_90_2 + ":utilities/session-shell/panel-view.cjs"], cwd=ROOT, text=True,
                                                    timeout=10), encoding="utf-8")
            before = render(cases, path)
        _, new = sweep()
        for case, was in zip(cases, before):
            now = new[(case["data"], case["width"], case["height"], "records")]
            for kind in ("BACKLOG", "MEM"):
                self.assertGreaterEqual(items(now, kind)[0], items(was, kind)[0], (case["data"], case["width"], case["height"], kind))

    def test_10_each_zone_box_pulses_its_count_on_its_own(self):
        # (12-02, the review of the boxes: a box's count pulses on the beat while a route of its zone runs; the other box's stands still in
        # the head's state color. With dispatch alone running, the DIRECT count does not blink, and the other way round.)
        def running(zone):
            built = QUIET.model_for(60, [{**r, "state": "working" if (r["shape"] == "direct") == (zone == "DIRECT") else "idle"} for r in routes_a()])
            built.update(usage=USAGE, styles=styles(), colors=256)
            return built
        cases = [{"data": zone, "width": 60, "height": 60, "tab": "work"} for zone in ("DISPATCH", "DIRECT")]
        for case, view in zip(cases, render(cases, models={zone: running(zone) for zone in ("DISPATCH", "DIRECT")})):
            count = {head.split()[1]: next(p for p in view["parts"][at] if p["text"] == head.split()[0]) for at, head in heads(view["rows"])}
            moving, still = case["data"], ({"DIRECT", "DISPATCH"} - {case["data"]}).pop()
            self.assertTrue(count[moving].get("beat"), (moving, count))
            self.assertEqual(count[moving].get("foreground"), styles()["g_work"].get("foreground"), (moving, count))
            self.assertFalse(count[still].get("beat"), (still, count))
            self.assertEqual(count[still].get("foreground"), styles()["g_idle"].get("foreground"), (still, count))


# (Measured once against the before renderer; a change in them is a change in what the panel shows.)
PINNED_ROUTE_ROWS = (26206, 28596, 465)
PINNED_TABS = (2546, 20, 15)
PINNED_FOLDS = (20, 7)   # (sizes, the most MESSAGES rows folded at one: the request box takes its two-row form beside them)
# Pin the centered settings popup separately from the old in-panel editor.
PINNED_SETTINGS_DIGESTS = {
    (36, 30, 2): "519c0fedca6ebb82c76492a65772e16dde6b62f3053568a375aa57ee650c0270",
    (36, 12, 0): "ae9d26f65fb19b8f5937cbc98d8fcc7878c860ebe51509f0ca29b2c0f8c61355",
    (69, 30, 2): "97a75c31701f55c38c7bafeedafeba9005eab599a82e287d246a8b9c519ed636",
    (69, 12, 0): "ef4af0b978f4f4377337aa33ee2b57cb382baf9cdc1a6118f9801b0fd9290403",
    (100, 30, 2): "6972296f89e855a8e3df8e5a6265e139f337c9ddca0f2c3ea3ee355b4df57bcd",
    (100, 12, 0): "8567e41387326e42c5c7bc731b3cfe03e3af4acdba5a4451b53693a5b9b400d9"}


if __name__ == "__main__":
    unittest.main()
