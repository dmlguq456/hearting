"""12-01 (backlog, Panel): the route box measures each route once, so a panel of many routes draws in time and draws the same rows.

Short of rows the route box shows a window of the routes and takes the rows of its tallest window (each zone's named rule
counted where the window shows a row of that zone). Each window used to measure its routes again, at every step the panel took
to fit (1,300 routes took 7.5-8.5 s; 3,000 took 85 s). Now each route is measured once per form and the window slides.

1. The rows stay: at each height from the smallest up, the route box takes the rows it took before and hides the routes it hid
   before, beside the native area and under it, with and without requests (a second zone). The table was drawn by main
   (fda108ac6) before the change.
2. 5,000 routes beside the native area draw within the node time limit (main: minutes).
3. Under the native area a row no longer measures every route's title again (the follow-up: the two widths made once).
Everything is synthetic.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHELL = ROOT / "utilities/session-shell"

HEAD = r"""
const assert=require('node:assert/strict'),path=require('node:path');
const view=require(path.join(process.argv[1],'panel-view.cjs'));
const P=t=>({text:t});
const called=u=>({kind:'working',unit_word:u,elapsed:'3m',title:'review',kind_word:'code',kind_field:'code',
  paint:{glyph:P('⠸'),harness:P('claude'),model_text:P('Opus 5.5'),effort:P('xhigh')}});
const worker=(h,m,o={})=>({kind:'working',role:'worker',stage:'execute',elapsed:'12m',...o,
  paint:{glyph:P('⠸'),harness:P(h),model_text:P(m),effort:P('high'),ctx:P('12%'),now:'editing panel-view.cjs'}});
const route=(i,o={})=>({id:'rt-'+String(i).padStart(16,'0'),title:'Route '+i,kind:'idle',state:'working',elapsed:'9m',shape:'one-shot-owner',
  stages:[{name:'one-shot',current:true,mark:'●'}],kind_word:'code',kind_field:'code',intensity:'quick',role:'owner',
  paint:{glyph:P('●'),harness:P('claude'),model_text:P('Opus 5.5'),effort:P('xhigh')},workers_live:[],...o});
// (12-22: the empty row over the tab row, `session_shell_panel_tab_gap_1222`, is set aside here: with it the panel is the one a row lower without it.)
const draw=(width,height,side,model)=>view.render({width,height,side,fill:side,tabGap:false,harness:'claude',frame:0,state:'working',configuration:{},
  model:{messages:[],styles:{},...model}}).rows.map(r=>r.map(p=>p.text).join(''));
"""


def node(test, body):
    result = subprocess.run(["node", "-e", HEAD + body, str(SHELL)], capture_output=True, text=True, timeout=60)
    test.assertEqual(result.returncode, 0, result.stdout + result.stderr)
    return result.stdout


class RouteWindowRowsTest(unittest.TestCase):
    def test_the_box_takes_the_rows_of_its_tallest_window_at_every_height(self):
        node(self, r"""
// Two routes with a worker box (a NOW row each, a called unit under one) among one-row ones, a title that takes a second row,
// and, in half the cases, two requests (the request zone and its rule).
const tall=i=>route(i,{kind:'working',shape:'staged',intensity:'standard',stages:[{name:'plan',mark:'✓'},{name:'execute',mark:'●',current:true}],
  workers_live:[worker('codex','gpt-5.5',{called:[called('code-review')]}),worker('claude','Sonnet 5.5')]});
const request=i=>({id:'rq-'+i,way:'←',glyph:'←',who:'[b'+i+']',title:'request '+i,status:'open',age:'9m',kind:'request-in',side:'in',
  paint:{harness:P('codex')},details:[],body:[]});
const routes=[route(0),tall(1),route(2,{title:'Route 2 has a title long enough to take a second row'}),route(3),tall(4),route(5)];
// The box's rows (its borders included) and the routes its lower border says are hidden, at one height; `-` where it is not drawn.
const boxOf=(width,height,side,requests)=>{
  const rows=draw(width,height,side,{routes,route_count:6,route_total:6,route_label:'route 6',requests:Array.from({length:requests},(_,i)=>request(i))});
  const top=rows.findIndex(s=>/│ ╭─ (6 ROUTE|6 DISPATCH|route 6)/.test(s)),end=rows.findIndex((s,i)=>i>top&&/│ ╰/.test(s));
  if(top<0||end<0)return '-';
  const more=(rows[end].match(/↓ ?(\d+)/)||[])[1];
  return (end-top+1)+(more?'↓'+more:'');
};
// Drawn by main (fda108ac6), heights 8-40 beside the native area, 6-20 under it. (12-01, the tabs: beside the native area the work tab is drawn —
// the tab row and its empty row, the request zone of one request, the frame counting the middle as eight rows — so the side rows were drawn
// again by the same windows; under the native area they are main's. 12-02: the frame's two rows without a word here, the empty row under the
// tab row and the rule under the head, give way to the box where it stands larger for them, so each window comes two rows lower. 12-02, the
// work tab's boxes: the routes' one zone is a box of its own, `6 DISPATCH`, with no rule, and the work tab shows no request, so beside the native
// area each window takes a row fewer and comes a row lower, with requests as without.)
const want={
 'side 36 requests 0':'3↓5 4↓4 5↓3 6↓2 7↓1 8 8 8 8 8 8 8 8 8 8 8 8 20 20 22 22 22 22 26 26 26 26 30 30 32 33 33 33',
 'side 36 requests 2':'3↓5 4↓4 5↓3 6↓2 7↓1 8 8 8 8 8 8 8 8 8 8 8 8 20 20 22 22 22 22 26 26 26 26 30 30 32 33 33 33',
 'side 44 requests 0':'3↓5 4↓4 5↓3 6↓2 7↓1 8 8 8 8 8 8 8 8 8 8 8 8 20 20 22 22 22 22 26 26 26 26 30 30 32 32 34 35',
 'side 44 requests 2':'3↓5 4↓4 5↓3 6↓2 7↓1 8 8 8 8 8 8 8 8 8 8 8 8 20 20 22 22 22 22 26 26 26 26 30 30 32 32 34 35',
 'bottom 60 requests 0':'- 3↓5 4↓5 5↓4 6↓3 7↓2 8↓1 9 9 11 11 11 11 11 11',
 'bottom 60 requests 2':'- 3↓7 4↓7 5↓7 5↓6 6↓5 7↓4 8↓3 9↓2 11↓1 12 12 14 14 14'};
for(const [side,width,low,high] of [[true,36,8,40],[true,44,8,40],[false,60,6,20]])for(const requests of [0,2]){
  const key=`${side?'side':'bottom'} ${width} requests ${requests}`;
  assert.equal(Array.from({length:high-low+1},(_,k)=>boxOf(width,low+k,side,requests)).join(' '),want[key],key);
}
""")


class ManyRoutesTest(unittest.TestCase):
    def test_five_thousand_routes_draw_within_the_node_time_limit(self):
        node(self, r"""
const n=5000,routes=Array.from({length:n},(_,i)=>({id:'rt-'+String(i).padStart(16,'0'),title:'Route '+i,state:'idle',kind:'idle',paint:{glyph:P('●')}}));
const rows=draw(36,33,true,{routes,route_count:n,route_total:n,route_label:'route '+n});
assert.equal(rows.length,33);
assert(rows.some(s=>/╭─ 5000 DISPATCH/.test(s))&&rows.some(s=>/↓ \d+ more ─╯/.test(s)),rows.join('\n'));
""")

    def test_under_the_native_area_each_title_is_measured_as_often_whatever_the_number_of_routes(self):
        node(self, r"""
// Under the native area, where no stage form fits, each row shared the title and the stage text by the widest of every route,
// measured again for each row (a title read n+3 times a draw). The two widths are made once for the box.
const reads=n=>{let count=0;
  const routes=Array.from({length:n},(_,i)=>Object.defineProperty({id:'rt-'+String(i).padStart(16,'0'),state:'idle',kind:'idle',paint:{glyph:P('●')}},
    'title',{enumerable:true,get(){count++;return 'Route '+i;}}));
  const rows=draw(60,14,false,{routes,route_count:n,route_total:n,route_label:'route '+n});
  assert(rows.some(s=>s.includes('route '+n)),rows.join('\n'));
  return count/n;};
const few=reads(100),many=reads(400);
assert.equal(many,few,`a title is read ${few} times among 100 routes and ${many} among 400`);
assert(few<=8,String(few));
""")


if __name__ == "__main__":
    unittest.main(verbosity=2)
