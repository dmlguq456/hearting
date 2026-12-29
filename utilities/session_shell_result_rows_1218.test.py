"""12-18 (the person: "최대 1시간으로 하고, 세션에 입력에 무관하게 두는게 어때? 그 대신 사용자가
직접 ... 닫을 수 있게", then "체크가 아니라 x 표시를 하는게 맞을듯"): a finished route's result
row stays until the person closes it -- a passed result for one hour, any other until closed,
the session's own input never clearing it -- the newest two stand as rows and the rest fold
into one `+N` button whose press lists them all for closing one by one or all at once; a
closed result stays closed across a reopen (the hearting state folder's record).

The retention and the record are the backend presentation's (`fleet.session_panel`); the
button, the fold and the popup rows are the real panel paint (`panel-view.cjs`) over a model
the presentation built.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
from pathlib import Path
import json
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]
SHELL = ROOT / "utilities/session-shell"
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "utilities")]

NOW = 1_800_000_000


def route_row(rid, outcome, age, state="done", title=None):
    return {"id": rid, "title": title or ("작업 " + rid), "state": state, "outcome": outcome,
            "result_at": NOW - age, "shape": "one-shot-owner", "capability": "autopilot-code",
            "stages": [{"name": "one-shot", "st": "done" if state == "done" else "active"}],
            "worker": [], "elapsed_min": 3}


def presented(rows, state_dir, human_at=None):
    from fleet import session_panel
    os.environ["XDG_STATE_HOME"] = str(state_dir)
    os.environ["FLEET_NOW_LANG"] = "ko"
    view = {"route_panels": {"claude\0s": rows}}
    display = {"human": {"at": human_at}} if human_at is not None else {}
    return session_panel.presentation({}, view, "claude", "s", 80, display=display, now=NOW)


class RetentionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state"

    def tearDown(self):
        self.tmp.cleanup()

    def ids(self, panel):
        return [r["id"] for r in panel["routes"]]

    def test_passed_stands_after_the_persons_input(self):
        # The result ended BEFORE the person's last input: it still stands (within its hour).
        panel = presented([route_row("rt-a", "PASS", 1800, title="입력 앞 통과")], self.state, human_at=NOW - 60)
        self.assertEqual(self.ids(panel), ["rt-a"])

    def test_passed_hour_boundary(self):
        panel = presented([route_row("rt-a", "PASS", 3600), route_row("rt-b", "PASS", 3601)], self.state)
        self.assertEqual(self.ids(panel), ["rt-a"])

    def test_not_passed_stands_until_closed(self):
        panel = presented([route_row("rt-f", "FAIL", 86400 * 9), route_row("rt-p", "PASS", 7200)], self.state)
        self.assertEqual(self.ids(panel), ["rt-f"])

    def test_closed_stays_closed_and_the_record_prunes(self):
        from fleet import session_panel
        rows = [route_row("rt-a", "PASS", 1800), route_row("rt-f", "FAIL", 90000)]
        panel = presented(rows, self.state)
        self.assertEqual(self.ids(panel), ["rt-a", "rt-f"])
        session_panel.dismiss_results([{"id": "rt-a", "result_at": NOW - 1800, "passed": True}], now=NOW)
        record = self.state / "hearting" / "panel-results-dismissed.json"
        self.assertTrue(record.is_file())
        panel = presented(rows, self.state)
        self.assertEqual(self.ids(panel), ["rt-f"])
        # A passed entry whose hour is past is pruned when the next close is recorded; the
        # failed result's entry (kept until closed) is not pruned by age.
        session_panel.dismiss_results([{"id": "rt-f", "result_at": NOW - 90000, "passed": False}], now=NOW + 7200)
        stored = session_panel.dismissed_results()
        self.assertNotIn("rt-a", stored)
        self.assertIn("rt-f", stored)

    def test_direction_box_follows_the_same_rule(self):
        direction = {"id": "rt-d", "title": "방향 확인", "state": "done", "direction_only": True,
                     "result_at": NOW - 1800,
                     "direction": {"state": "done", "result": "이렇게 가자", "decided": 2}}
        panel = presented([direction], self.state, human_at=NOW - 30)
        self.assertEqual([d["id"] for d in panel["directions"]], ["rt-d"])
        direction["result_at"] = NOW - 7200
        panel = presented([direction], self.state)
        self.assertEqual(panel["directions"], [])

    def test_route_count_stays_the_current_count(self):
        panel = presented([route_row("rt-r", "", 0, state="working"),
                           route_row("rt-a", "PASS", 300), route_row("rt-f", "FAIL", 300)], self.state)
        self.assertEqual(panel["route_count"], 1)
        self.assertEqual(len(panel["routes"]), 3)


SCRIPT = r"""
const assert=require('node:assert/strict'),path=require('node:path'),fs=require('node:fs');
const v=require(path.join(process.argv[1],'panel-view.cjs'));
const model=JSON.parse(fs.readFileSync(process.argv[2],'utf8'));
const chosen=v.FACES.dark.chosen;
const cfg={layout:'side',theme:'terminal',shade:'none'};
const render=(mdl,extra={})=>v.render({width:64,height:42,side:true,model:mdl,native:{},state:'working',frame:0,since:0,
  configuration:cfg,cellWidth:s=>[...s].reduce((n,c)=>n+(c.codePointAt(0)>0x2e7f?2:1),0),background:'dark',...extra});
const lines=r=>r.rows.map(row=>row.map(p=>p.text).join(''));
const action=r=>r.hits.map(h=>String(h.action));
const buttons=r=>r.rows.flatMap(row=>row).filter(p=>p.role==='button').map(p=>[p.text,p.background]);

// The newest two finished results stand as rows, the rest fold into one button row counting
// the failures among them; each shown row's ✕ carries its dismiss press, the fold its popup.
{
  const r=render(model),text=lines(r).join('\n');
  assert.ok(text.includes('+3 끝난 작업 · 실패 1'), 'the folded button counts the hidden three and their failure: '+text);
  assert.ok(action(r).includes('dismiss-result:rt-p1')&&action(r).includes('dismiss-result:rt-p2'));
  assert.ok(action(r).includes('popup:RESULTS'));
  assert.ok(buttons(r).some(([t,bg])=>t===' ✕ '&&bg===chosen), 'the tint is the faces chosen: '+JSON.stringify(buttons(r)));
  assert.ok(buttons(r).some(([t,bg])=>t.includes('+3 끝난 작업')&&bg===chosen));
}
// With nothing running the finished results still stand.
{
  const m=JSON.parse(JSON.stringify(model)); m.routes=m.routes.filter(x=>x.id!=='rt-run'); m.route_count=0;
  const text=lines(render(m)).join('\n');
  assert.ok(text.includes('방침 글 미리보기')&&text.includes('+3 끝난 작업'), text);
}
// No hue: the buttons are bracketed words with no tint behind them.
{
  const m=JSON.parse(JSON.stringify(model)); m.no_color=true;
  const r=render(m),text=lines(r).join('\n');
  assert.ok(text.includes('[✕]')&&text.includes('[+3 끝난 작업 · 실패 1]'), text);
  assert.deepEqual(buttons(r),[]);
}
// The finished-results popup's rows: every unclosed result, newest first, each ending in its
// ✕ button, beside its id.
{
  const body=v.resultsBody({model,columns:60,cellWidth:s=>[...s].reduce((n,c)=>n+(c.codePointAt(0)>0x2e7f?2:1),0),configuration:cfg});
  assert.deepEqual(body.ids,['rt-p1','rt-p2','rt-p3','rt-f1','rt-p4']);
  for(const row of body)assert.ok(row.map(p=>p.text).join('').trimEnd().endsWith('✕'), row.map(p=>p.text).join(''));
}
// STATUS and BACKLOG wear the same button shape (the bottom layout's first-row buttons, and
// beside the native area their heads in the records tab).
{
  const r=render(model,{side:false}),btns=buttons(r).map(([t])=>t);
  assert.ok(btns.some(t=>t.includes('STATUS')), JSON.stringify(btns));
  assert.ok(btns.some(t=>t.includes('BACKLOG')), JSON.stringify(btns));
  const rec=buttons(render(model,{tab:'records'})).map(([t])=>t);
  assert.ok(rec.some(t=>t.includes('STATUS')), JSON.stringify(rec));
  assert.ok(rec.some(t=>t.includes('BACKLOG')), JSON.stringify(rec));
}
// No row ends in the press arrow any more (the presses stay): the side panel, the bottom
// layout and the records tab draw no `›` affordance. (The route page's head keeps its path
// separator; these models carry no such page.)
{
  for(const extra of [{},{side:false},{tab:'records'},{side:false,tab:'records'}]){
    const text=lines(render(model,extra)).join('\n');
    assert.ok(!text.includes('›'), 'no arrow affordance: '+text);
  }
}
console.log('ok');
"""


def paint_model(state_dir):
    """The projection-shaped model for the paint: the presentation's own rows, painted parts
    for the styles the panel reads, and the host's document buttons (status/backlog)."""
    from fleet import session_panel
    from fleet.palette import style_components
    os.environ["XDG_STATE_HOME"] = str(state_dir)
    os.environ["FLEET_NOW_LANG"] = "ko"
    rows = [route_row("rt-run", "", 0, state="working", title="돌고 있는 작업"),
            route_row("rt-p1", "PASS", 300, title="방침 글 미리보기"),
            route_row("rt-p2", "PASS", 1800, title="패널 등급별 후보"),
            route_row("rt-p3", "PASS", 2400, title="세 번째 통과"),
            route_row("rt-f1", "FAIL", 3000, title="실패한 작업"),
            route_row("rt-p4", "PASS", 3300, title="네 번째 통과")]
    panel = session_panel.presentation({"route_label": "route 1"}, {"route_panels": {"claude\0s": rows}},
                                       "claude", "s", 64, now=NOW)
    keys = ["dim", "loc_repo", "lvl_g", "g_dead", "g_work", "g_idle", "plain", "zone_dispatch",
            "zoned_dispatch", "kind_code", "kindq_code", "kinds_code", "kindb_code"]
    panel["styles"] = {k: style_components(k, colors=256, no_color=False) for k in keys if style_components(k, colors=256, no_color=False)}
    for route in panel["routes"]:
        glyph = "✓" if route.get("passed") else ("✕" if route["state"] == "done" else "●")
        key = "lvl_g" if route.get("passed") else "g_dead"
        route["paint"] = {"glyph": {"text": glyph, **style_components(key, colors=256, no_color=False)}}
    panel["status_doc"] = {"word": "STATUS", "has_doc": True, "items": [], "total": 3}
    panel["backlog_doc"] = {"word": "BACKLOG", "has_doc": True, "items": [], "total": 5,
                            "counts": {"topics": 2, "items": 34}}
    from fleet.palette import style_components as _sc
    repo = [{"text": "hearting", **_sc("loc_repo", colors=256, no_color=False)}]
    panel["head"] = repo
    panel["repo"] = repo
    panel["repo_side"] = repo
    return panel


class PaintTest(unittest.TestCase):
    def test_the_paint(self):
        with tempfile.TemporaryDirectory() as tmp:
            model_path = Path(tmp) / "model.json"
            model_path.write_text(json.dumps(paint_model(Path(tmp) / "state"), ensure_ascii=False), encoding="utf-8")
            result = subprocess.run(["node", "-e", SCRIPT, str(SHELL), str(model_path)],
                                    capture_output=True, text=True, timeout=120)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)


if __name__ == "__main__":
    unittest.main()
