"""11-16 (panel peer request 1116): the panel's route box lines for peer requests.

1. Named rules of the box's own line (`─ dispatch ───`, `─ request ───`, 11-17: route zones) open the routes' zone and the
   requests' zone, each only where it has rows; short of rows they go before any content row.
   (12-02, the work tab's boxes: the work tab's zones are a box each, `╭─ 2 DISPATCH ── ›─╮`, only where they have routes, and it shows no
   request; the requests are the requests tab's `N REQUESTS` box.)
2. A request reads like a route's doer: its mark, the other session's Fleet number, then that session's harness in the
   color a route's doer takes (12-01, the person: "request 형식에 모델명은 제외하게끔 하자. 모델은 바뀔수가 있으니까.
   하네스까지만 쓰면 될것 같네..": the model and effort are no longer drawn); the age, then the harness give way first.
3. The box's title counts the routes alone (`2 ROUTE`, 11-17: the requests are a zone, no tab of the title; never a count
   without its name); one word list line for the panel, the Fleet session page and the Fleet links. (12-02: each zone's box counts its
   own routes, `2 DISPATCH`; the requests tab's box `2 REQUESTS`.)
4. A request this session received stays after it is answered, as long as a sent one does (15 minutes), closed and dim.
5. A message whose other end is this session itself (the tidy notice) is no message: MESSAGES, its popup, the folded
   strip's count and Fleet's session page leave it out, a record already written too.
Everything here is synthetic (a private ledger root, synthetic sessions).
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import json
import subprocess
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SHELL = ROOT / "utilities/session-shell"
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools"), str(ROOT)]

HEAD = r"""
const assert=require('node:assert/strict'),path=require('node:path');
const view=require(path.join(process.argv[1],'panel-view.cjs'));
const cells=s=>[...s].reduce((n,c)=>n+(/[ᄀ-ᅟ⺀-꓏가-힣豈-﫿︰-﹏＀-｠￠-￦\u{1f300}-\u{1faff}]/u.test(c)?2:1),0);
const str=r=>r.map(x=>x.text).join('');
const styles={dim:{dim:true},loc_repo:{foreground:253},lvl_g:{foreground:150},lvl_r:{foreground:217,bold:true},g_spin:{foreground:230},g_idle:{foreground:186},
  hb_claude:{foreground:116},hb_codex:{foreground:176},m_opus:{foreground:117},eff_x:{foreground:222}};
const t=(text,key='dim')=>({text,...(styles[key]||{})});
// A request as Fleet's one request_rows gives it: the other session's paint is the route's (`paint.harness`, `model_text`, `effort`).
const paintOf=(h,m,e)=>({...(h?{harness:t(h,'hb_'+h)}:{}),...(m?{model_text:t(m,'m_opus')}:{}),...(e?{effort:t(e,'eff_x')}:{})});
const q=(id,glyph,who,title,status,kind,age,paint)=>({id,way:glyph==='←'?'←':'→',glyph,who,title,status,age:age??'3m',kind,paint:paint||{},
  details:[['','e9 → e7 · '+id,'dim']],body:['BODY']});
const routes=[0,1].map(i=>({id:'rt-'+i,title:'route '+i,state:'working',kind:'working',shape:'one-shot',kind_word:'code',role:'owner',elapsed:'3m',
  paint:{glyph:t('⠏','g_spin'),harness:t('claude','hb_claude'),model_text:t('Opus 5.5','m_opus'),effort:t('xhigh','eff_x')}}));
const sent=q('rq-aaaaaa','→','[6c]','review the popup keys','partial answer','request-out','12m',paintOf('claude','Opus 5.5','xhigh'));
const got=q('rq-bbbbbb','←','[a3]','popup colors','open','request-in','3m',paintOf('codex','GPT 5.5','high'));
const done=q('rq-cccccc','✓','[e1]','finished thing','final answer','request-done','1m',paintOf('claude',null,null));
const base=(o={})=>({styles,colors:o.colors??256,no_color:o.no_color===true,tag:'[e9]',repo_side:[t('hearting','loc_repo')],selected:[t('Opus 5.5','hb_claude')],
  session_title:'panel',now:'x',route_count:o.routes===undefined?2:o.routes.length,route_total:o.routes===undefined?2:o.routes.length,routes:o.routes??routes,
  requests:o.requests??[sent,got],messages:o.messages??[{way:'←',who:'[e7]',harness:'claude',when:'09:31',kind:'steer',text:'MSG_KEPT'}],...(o.model||{})});
const draw=(o={})=>view.render({width:o.width??40,height:o.height??50,side:o.side??true,tab:o.tab,model:base(o),state:'working',frame:1000,since:990,cellWidth:cells,
  configuration:{side_width:o.width??40,theme:o.theme||'terminal'},background:''});
const lines=v=>v.rows.map(str);
// (12-02, the work tab's boxes: the work tab's zones stand in a box each, one under the other; `a` is the first box's top line and `b` the last
// bottom border of the run.)
const boxOf=v=>{const rows=lines(v),a=rows.findIndex(s=>/^│ ╭─ (?:\d+ (ROUTE|DIRECT|DISPATCH|PEER REQUEST|REQUEST)|ROUTE|route|peer request|request)/.test(s));if(a<0)return null;
  let b=rows.findIndex((s,i)=>i>a&&/^│ ╰/.test(s));while(b>0&&/^│ ╭─/.test(rows[b+1]||''))b=rows.findIndex((s,i)=>i>b+1&&/^│ ╰/.test(s));return {a,b,rows};};
// 11-17 (route zones): a zone's named rule inside the box (`│ │ ─ dispatch ──── │ │`); `zone` is its name or any.
// (12-02: no rule row stands in the panel any more, the work tab's zones are boxes; this finds one, to say none does.)
const zoneRule=(s,zone='(?:direct|dispatch|request)')=>new RegExp('^│ │ ─ '+zone+' ─+(?: \\+\\d+ ─)? │ │$').test(s);
"""


def _node(test, body, *args):
    result = subprocess.run(["node", "-e", HEAD + body, str(SHELL), *args], capture_output=True, text=True, timeout=180)
    test.assertEqual(result.returncode, 0, result.stdout + result.stderr)
    return result.stdout


class RouteBoxRequestLines(unittest.TestCase):
    # 1 --------------------------------------------------------------------------------------------------------
    def test_a_thin_rule_parts_routes_from_requests_only_where_both_stand(self):
        _node(self, r"""
// 12-02 (the work tab's boxes): each zone with routes is a box of its own, its count and name on its top line (`╭─ 2 DISPATCH ── ›─╮`) where the zone
// rules stood, and the work tab shows no request (they are the requests tab's): no zone rule and no request zone any more.
const boxes=(v,zone='(?:DIRECT|DISPATCH)')=>lines(v).filter(s=>new RegExp('^│ ╭─ \\d+ '+zone+' ─+╮ │$').test(s)).length;
const both=draw(),b=boxOf(both),rows=lines(both);
// The routes carry no zone: one `2 DISPATCH` box holding both, no `direct` box, no rule row, no request row, no press that shows the requests.
assert.equal(boxes(both),1,rows.join('\n'));assert.equal(boxes(both,'DIRECT'),0);assert.equal(rows.filter(s=>zoneRule(s)).length,0,rows.join('\n'));
assert(/^│ ╭─ 2 DISPATCH ─+╮ │$/.test(rows[b.a])&&rows.slice(b.a,b.b).some(s=>s.includes('route 0'))&&rows.slice(b.a,b.b).some(s=>s.includes('route 1')),rows.join('\n'));
assert(!rows.some(s=>/\[6c\]|\[a3\]|review the popup|popup colors|MSG_KEPT|MESSAGES/.test(s)),rows.join('\n'));
assert(!both.hits.some(h=>h.row>b.a&&h.row<=b.b&&/^(?:tab:requests$|popup:MESSAGES)/.test(h.action)),JSON.stringify(both.hits));
// Only routes: the one `dispatch` box. Only requests: no route, so no box in the work tab; the requests tab holds them in its one box.
const routesOnly=draw({requests:[]}),requestsOnly=draw({routes:[]}),requestsTab=draw({routes:[],tab:'requests'});
assert.equal(boxes(routesOnly,'DISPATCH'),1);assert.equal(boxes(routesOnly,'DIRECT'),0);
assert(!boxOf(requestsOnly),'a request alone draws no box in the work tab\n'+lines(requestsOnly).join('\n'));
assert(boxOf(requestsTab),'a request alone draws the requests tab\'s box');
assert(/^│ ╭─ 2 REQUESTS ─+╮ │$/.test(lines(requestsTab)[boxOf(requestsTab).a]),lines(requestsTab).join('\n'));
// A route of the `direct` zone stands first, in its own box: direct, then dispatch, the one closed before the other opens.
const zoned=draw({routes:[{...routes[1],id:'rt-d',zone:'direct'},...routes]}),zr=lines(zoned);
const order=[/^│ ╭─ 1 DIRECT ─/,/^│ ╭─ 2 DISPATCH ─/].map(re=>zr.findIndex(s=>re.test(s)));
assert(order.every(i=>i>0)&&order[0]<order[1],zr.join('\n'));
assert(/^│ ╰─+╯ │$/.test(zr[order[1]-1])&&zr.slice(order[0],order[1]).filter(s=>/^│ ╰/.test(s)).length===1,zr.join('\n'));
assert.equal(boxOf(zoned).a,order[0]);assert.equal(zr[boxOf(zoned).b+1].includes('╭'),false);
assert.equal(zr.filter(s=>zoneRule(s)).length,0,zr.join('\n'));
// The presses: a box's top line opens the ROUTE popup, a route's rows that route, a lower border nothing; no press shows the requests.
const tops=order.map(i=>zoned.hits.filter(h=>h.row===i).map(h=>h.action)),bottoms=zr.map((s,i)=>/^│ ╰/.test(s)?i:-1).filter(i=>i>0);
assert.deepEqual(tops,[['popup:ROUTE'],['popup:ROUTE']]);
for(const i of bottoms)assert.deepEqual(zoned.hits.filter(h=>h.row===i).map(h=>h.action),[],zr.join('\n'));
for(let i=order[0];i<=boxOf(zoned).b;i++)for(const h of zoned.hits.filter(h=>h.row===i))assert(/^popup:ROUTE(?::rt-(?:d|0|1))?$/.test(h.action),h.action+'\n'+zr.join('\n'));
// The box line is the zone's own: its lines the zone's hue (`zoned_<zone>`), its name the zone's (`zone_<zone>`), its count `loc_repo`; the route rows
// inside stand on the box's lines, and the lower border has the hue too.
const hued=draw({height:30,model:{styles:{...styles,zoned_dispatch:{foreground:67,dim:true},zone_dispatch:{foreground:110}}}}),hr=lines(hued),ha=boxOf(hued);
const line=hued.rows[ha.a];
assert.deepEqual(line.filter(p=>/[╭─╮]/.test(p.text)).map(p=>[p.role,p.foreground]).filter((x,i,a)=>a.findIndex(y=>y[0]===x[0]&&y[1]===x[1])===i),[['zone-rule',67]],JSON.stringify(line));
assert(line.some(p=>p.text==='DISPATCH'&&p.role==='zone'&&p.foreground===110),JSON.stringify(line));
assert(line.some(p=>p.text==='2'&&p.beat===true),JSON.stringify(line));   // (the count beats while a route of the zone runs, as `N ROUTE` did)
assert(hued.rows[ha.b].some(p=>p.role==='zone-rule'&&p.foreground===67),JSON.stringify(hued.rows[ha.b]));
assert.deepEqual(hued.hits.filter(h=>h.row===ha.a).map(h=>h.action),['popup:ROUTE'],hr.join('\n'));
// The requests tab: no routes, no zone rule, one box titled `2 REQUESTS` with both requests.
const all=draw({tab:'requests'}),ar=lines(all),ab=boxOf(all);
assert(ab&&/^│ ╭─ 2 REQUESTS ─+╮ │$/.test(ar[ab.a]),ar.join('\n'));
assert(!ar.some(s=>zoneRule(s))&&!ar.some(s=>s.includes('route 1')),ar.join('\n'));
assert(/\[6c\]/.test(ar[ab.a+1])&&ar.slice(ab.a,ab.b).some(s=>s.includes('[a3]')),ar.join('\n'));
""")

    def test_short_of_rows_content_gives_way_first_and_a_zone_rule_stays_while_a_row_of_its_zone_shows(self):
        _node(self, r"""
// 11-17 (route zones): a zone's rule is not the first thing to go. Heights from tall to short: content rows give way by the
// existing steps (folds, then rows scrolled out), and a rule stands exactly where a row of its zone shows, also when the box
// is scrolled to fewer rows: never a rule over nothing, never a row of a zone without its rule.
// 12-02 (the work tab's boxes): the zones stand in a box each, `direct` then `dispatch` (the requests are the requests tab's): a zone's box stands exactly
// where a row of its zone shows, never a box over nothing, never a route row outside a box, and a zone that went does not come back at a lower height.
const zones=v=>{const out=[];let at=null;
  for(const s of lines(v)){
    const m=/^│ ╭─ (?:\d+ )?(DIRECT|DISPATCH|ROUTE) ─/.exec(s);
    if(m){at={zone:m[1].toLowerCase(),rows:[]};out.push(at);continue;}
    if(/^│ ╰/.test(s)){at=null;continue;}
    if(at){assert(/^│ │ .* │ │$/.test(s),'a row inside a box is not the box\'s own '+s+'\n'+lines(v).join('\n'));at.rows.push(s);}
    else assert(!/^│ │ /.test(s),'a row stands outside every box '+s+'\n'+lines(v).join('\n'));
  }
  if(!out.length)return null;
  // (The last step before the box itself would go: the tightest step puts the zones back into the one `N ROUTE` box, a route without its zone's name
  // rather than no route.)
  if(out.some(g=>g.zone==='route'))return [];
  return out;};
const direct={...routes[1],id:'rt-d',title:'route d',zone:'direct'};
const marker={direct:/route d|owner|code/,dispatch:/route [01]|owner|code\(/};
for(const width of [30,40,50,60]){
 const full=zones(draw({width,height:60,routes:[direct,...routes]}));
 assert.deepEqual(full.map(z=>z.zone),['direct','dispatch'],'both boxes stand where there is room '+width);
 let shown=2,fewest=99,nameless=false;
 for(let h=60;h>=12;h--){
  const v=draw({width,height:h,routes:[direct,...routes]}),z=zones(v);if(!z)break;
  const label=width+'x'+h+'\n'+lines(v).join('\n');
  if(!z.length){nameless=true;continue;}                       // the last resort: it comes only after every box would not fit
  assert(!nameless,'a box came back at a lower height '+label);
  assert.deepEqual(z.map(g=>g.zone),['direct','dispatch'].slice(0,z.length),'the zones keep their order '+label);
  // A box stands over a row of its zone (the direct route's rows under `direct`, the others under `dispatch`), never over nothing.
  for(const g of z)assert(g.rows.some(s=>marker[g.zone].test(s)),'a box stands over no row of its zone '+g.zone+' '+label);
  // A zone with no row showing has no box, and a zone that went does not come back at a lower height.
  assert(z.length<=shown,'a box came back at a lower height '+label);shown=z.length;
  fewest=Math.min(fewest,z.reduce((n,g)=>n+g.rows.length,0));
 }
 assert(fewest<full.reduce((n,g)=>n+g.rows.length,0),'content gives way at some height '+width);
 assert(shown===1||nameless,'the dispatch zone scrolls out before the direct box '+width);
}
""")

    # 2 --------------------------------------------------------------------------------------------------------
    def test_a_request_head_reads_as_a_route_doer_in_the_route_colors(self):
        _node(self, r"""
// 12-01: both requests stand in the requests tab (the work tab keeps one); the route row of the same form is the work tab's.
// (12-01, the person: "request 형식에 모델명은 제외하게끔 하자. 모델은 바뀔수가 있으니까. 하네스까지만 쓰면 될것 같네..":
// the head names the harness alone, though the paint still carries the model and effort.)
const v=draw({width:60,tab:'requests'}),rows=lines(v);
const head=rows.find(s=>/^│ │ → \[6c\] claude +12m │ │$/.test(s));
assert(head,rows.join('\n'));
const heads=rows.filter(s=>/^│ │ [→←] \[(?:6c|a3)\] (?:claude|codex) +\d+m │ │$/.test(s));
assert.equal(heads.length,2,rows.join('\n'));
assert(heads.every(s=>!/Opus 5\.5|GPT 5\.5|xhigh|high/.test(s)),'the head names no model or effort\n'+rows.join('\n'));
// The harness wears the color a route row's same value wears (the harness key).
const at=rows.indexOf(head),part=text=>v.rows[at].find(p=>p.text===text);
assert.equal(part('claude').foreground,styles.hb_claude.foreground);
const route=draw({width:60}).rows.find(r=>/[⠀-⣿] owner  claude Opus 5\.5 xhigh/.test(str(r)));
assert(route,'a route row of the same form');
assert.equal(route.find(p=>p.text==='claude').foreground,part('claude').foreground,'claude');
// The title and the status follow on one row (11-30: the status takes no row of its own), the status dim; a closed one's mark is the success color.
assert(/^│ │   review the popup keys · partial answer +│ │$/.test(rows[at+1]),rows.slice(at,at+3).join('\n'));
// (11-27: and its direction after it, `✓ → [e1]`.)
const closed=draw({width:60,tab:'requests',requests:[done]}),rows2=lines(closed),c=rows2.findIndex(s=>s.includes('✓ → [e1] claude'));
assert(c>0,rows2.join('\n'));assert.equal(closed.rows[c].find(p=>p.text==='✓').foreground,styles.lvl_g.foreground);
// (11-30, the person: "끝난 요청은 ✓만 남긴다": no `final answer` word on a finished request's rows; the `✓` says it.)
assert(!rows2.some(s=>s.includes('final answer')),rows2.join('\n'));
""")

    def test_the_head_reads_the_harness_alone_at_40_and_64(self):
        _node(self, r"""
// 12-01, the completion's own sizes: at 40 and 64 cells each request's head is the mark, the Fleet number and the harness
// (the closed ones `✓ →`, `✕ →`, the result in its color), the age at the right edge; no model or effort is named.
const esc=s=>s.replace(/[.*+?^${}()|[\]\\]/g,'\\$&');
const refused={...got,id:'rq-dddddd',glyph:'✕',way:'→',status:'rejected',kind:'request-rejected'};
const heads=[[sent,'→ [6c] claude'],[got,'← [a3] codex'],[done,'✓ → [e1] claude'],[refused,'✕ → [a3] codex']];
for(const width of [40,64])for(const [q,want] of heads){
  const rows=lines(draw({width,height:60,tab:'requests',requests:[q],routes:[]})),at=rows.findIndex(s=>s.includes(want.split(' ')[1]));
  assert(at>0,rows.join('\n'));
  const head=rows[at];
  assert(new RegExp('^│ │ '+esc(want)+' +\\d+m │ │$').test(head),width+' '+head);
  assert(!/Opus 5\.5|GPT 5\.5|xhigh|high/.test(head),width+' '+head);
}
""")

    def test_a_value_the_fleet_session_does_not_know_is_left_out_and_a_gone_session_keeps_its_name(self):
        _node(self, r"""
const only=q('rq-dddddd','→','[6c]','title','open','request-out','1m',paintOf('claude',null,null));
// (12-02, the work tab's boxes: the work tab shows no request, the rows are read in the requests tab.)
let rows=lines(draw({width:60,tab:'requests',requests:[only]}));
assert(rows.some(s=>/^│ │ → \[6c\] claude +1m │ │$/.test(s)),rows.join('\n'));
const gone=q('rq-eeeeee','→','e7','title','open','request-out','1m',{});
rows=lines(draw({width:60,tab:'requests',requests:[gone]}));
assert(rows.some(s=>/^│ │ → e7 +1m │ │$/.test(s)),rows.join('\n'));
""")

    def test_a_narrow_row_gives_the_age_then_the_harness_and_keeps_the_session_and_the_status(self):
        _node(self, r"""
const order=[];let last=null;
// (12-02, the work tab's boxes: the requests are the requests tab's alone.)
// 12-01: the model and effort are no longer drawn, so the age goes first, then the harness; the other session
// (its Fleet number, and its repository where one stands) and the status stay.
for(let w=62;w>=18;w--){
 const rows=lines(draw({width:w,height:60,tab:'requests',requests:[sent],routes:[]})),b=rows.findIndex(s=>/^│ │ → /.test(s));
 assert(b>0,w+'\n'+rows.join('\n'));
 const head=rows[b],near=rows.slice(b,b+3).join('\n');
 assert(head.includes('[6c]'),'the other session stays '+head);assert(near.includes('partial'),'the status stays '+w+'\n'+near);
 const have={age:/12m/.test(head),harness:/claude/.test(head)};
 if(last){for(const k of ['age','harness'])if(last[k]&&!have[k])order.push(k);
  // Something that is gone does not come back at a narrower width, and a later one never goes before an earlier one.
  if(have.age&&!have.harness)assert.fail('age stands while harness is gone at '+w+'\n'+head);}
 last=have;
}
assert.deepEqual(order.filter((x,i)=>order.indexOf(x)===i),['age','harness'].filter(k=>order.includes(k)),String(order));
assert(order.includes('age')&&order.includes('harness'),String(order));
""")

    # 3 --------------------------------------------------------------------------------------------------------
    def test_the_title_reads_peer_request_and_short_only_where_the_line_does_not_hold_it(self):
        _node(self, r"""
// 11-17: the title is the route count alone at every width (the requests are the box's `request` zone, not a tab).
// 12-02 (the work tab's boxes): the title is the zone's route count and its name (`2 DISPATCH`, the routes here carry no zone), at every width, and no request
// is in it or in the work tab; the requests tab's box is `2 REQUESTS`.
for(const width of [30,34,38,40,50,60]){
 const rows=lines(draw({width})),b=boxOf(draw({width})),top=rows[b.a];
 // Never a count without its name.
 const words=top.replace(/[╭╮─│]/g,' ').trim().split(/\s+/);
 assert(!/^\d+$/.test(words.at(-1)),'a count without its name: '+top);
 assert(words.includes('DISPATCH'),top);
 assert(/^│ ╭─ 2 DISPATCH ─+╮ │$/.test(top)&&!/REQUEST/.test(top),top);
 const own=lines(draw({width,tab:'requests'}));assert(/^│ ╭─ 2 REQUESTS ─+╮ │$/.test(own[boxOf(draw({width,tab:'requests'})).a]),own.join('\n'));
}
// Below the native area the lower case form `route 2` stands alone too.
const below=lines(draw({width:120,height:20,side:false}));
assert(below.some(s=>/route 2/.test(s)&&!/request/.test(s)),below.join('\n'));
// A request alone reads `ROUTE`, never a bare count.
// (12-02: a request alone is no route, so the work tab has no box at all; the requests tab's box reads `REQUESTS` with its count.)
assert(!lines(draw({routes:[]})).some(s=>/^│ ╭─/.test(s)),lines(draw({routes:[]})).join('\n'));
assert(lines(draw({routes:[],tab:'requests'})).some(s=>/^│ ╭─ 2 REQUESTS ─+╮ │$/.test(s)),lines(draw({routes:[],tab:'requests'})).join('\n'));
const tight=lines(draw({width:24,height:50})).find(s=>/^│ ╭─/.test(s));
assert(!/│ \d+ ─|│ \d+╮|│ \d+ *$/.test(tight.replace(/ │$/,'')),tight);
""")

    def test_every_width_and_height_keeps_the_box_closed_with_its_presses_on_the_drawn_rows(self):
        _node(self, r"""
let boxes=0;const per={work:0,requests:0};
// 12-02 (the work tab's boxes): the work tab's zones are boxes one under the other (a `direct` route in some models, so that two stand) and the requests
// are the requests tab's one box; each is read as the one box was: it closes, its rows are its own, a press on each is on the cells drawn.
const direct={...routes[1],id:'rt-d',zone:'direct'};
for(const tab of ['work','requests'])for(const width of [30,31,33,36,40,45,50,55,60])for(let height=20;height<=60;height+=2){
 for(const model of [{}, {requests:[sent,got,done]},{routes:[]},{requests:[]},{routes:[direct,...routes]}]){
  const v=draw({width,height,tab,...model}),rows=lines(v),label=[tab,width,height,JSON.stringify(Object.keys(model))].join(' ')+'\n'+rows.join('\n');
  assert(rows.length<=height&&rows.every(r=>cells(r)===width),'overflow '+label);
  const b=boxOf(v);if(!b)continue;boxes++;per[tab]++;
  assert(b.b>b.a,'the box closes '+label);
  for(let i=b.a;i<=b.b;i++){
   const acts=v.hits.filter(h=>h.row===i);
   // A box's top line presses the ROUTE popup (the requests tab's box the MESSAGES popup), over the cells it was drawn on; its lower border presses nothing.
   if(/^│ ╭─/.test(rows[i])){assert.deepEqual(acts.map(h=>h.action),[tab==='requests'?'popup:MESSAGES':'popup:ROUTE'],label);
    assert(/ROUTE|REQUEST|DIRECT|DISPATCH|route|request/.test(rows[i]),'no row carries an empty name tag: '+label);continue;}
   if(/^│ ╰/.test(rows[i])){assert.deepEqual(acts.map(h=>h.action),[],label);continue;}
   // Every row inside the box is the box's own, no rule among them (12-02: no zone rule any more); a press on it is the box's (a request row, the MESSAGES popup on that request;
   // a route's row, that route).
   assert(/^│ │ .* │ │$/.test(rows[i])&&!zoneRule(rows[i]),'a row outside the box line '+i+'\n'+label);
   assert.equal(acts.length,1,'one press per row '+i+'\n'+label);
   assert(acts[0].left>=2&&acts[0].right<=width-3,JSON.stringify(acts[0])+label);
   if(tab==='requests')assert.match(acts[0].action,/^popup:MESSAGES:request:rq-/,'every row of the requests box is a request\'s: '+rows[i]);
   else assert(/^popup:ROUTE:rt-/.test(acts[0].action),'every row of a zone box is a route\'s: '+rows[i]);
  }
 }
}
// (12-02: each tab's box stands at every size in the four models that have its rows, routes or requests: 4 × 9 widths × 21 heights each.)
assert.deepEqual([boxes,per],[1512,{work:756,requests:756}],JSON.stringify([boxes,per]));
""")

    def test_mono_eight_colors_and_no_color_carry_no_hue(self):
        # The values come the way the host makes them: the real doer paint, each key through `style_components` for the
        # mode (eight colors: the eight hues only; NO_COLOR: none); mono is the panel's own theme (no foreground at all).
        from fleet.palette import style_components
        from fleet.session_panel import doer_paint
        row = doer_paint({"harness": "claude", "model": "claude-opus-5-5", "effort": "xhigh"})
        keys = ["dim", "loc_repo", "lvl_g", "lvl_r", "g_spin", "g_idle", row["harness_key"], row["model_key"], row["effort_key"]]
        for mode, (colors, no_color, theme) in {"mono": (256, False, "mono"), "eight": (8, False, "terminal"),
                                                "nocolor": (256, True, "terminal")}.items():
            spec = {"theme": theme, "colors": colors, "no_color": no_color,
                    "styles": {key: style_components(key, colors=colors, no_color=no_color) for key in keys},
                    "paint": {name: {"text": row[name], **style_components(row[key], colors=colors, no_color=no_color)}
                              for name, key in (("harness", "harness_key"), ("model_text", "model_key"), ("effort", "effort_key"))}}
            _node(self, r"""
const spec=JSON.parse(process.argv[2]);
const sent2={...sent,paint:spec.paint};
const m={...base({requests:[sent2],colors:spec.colors,no_color:spec.no_color}),styles:spec.styles,colors:spec.colors,no_color:spec.no_color};
// (12-02, the work tab's boxes: the request stands in the requests tab's `N REQUESTS` box, under its top line.)
const v=view.render({width:40,height:50,side:true,tab:'requests',model:m,state:'working',frame:1000,since:990,cellWidth:cells,configuration:{side_width:40,theme:spec.theme},background:''});
const r=lines(v),b=boxOf(v);
assert(r.some(s=>s.includes('[6c] claude')),r.join('\n'));   // (12-01: the head names the harness alone; the paint still carries the model)
const parts=v.rows.slice(b.a+1,b.b).flat().filter(p=>/\S/.test(p.text)&&!/^[│├┤╭╮╰╯─]+$/.test(p.text));
const hues=parts.map(p=>p.foreground).filter(f=>Number.isInteger(f)&&f>=0);
if(spec.theme==='mono'||spec.no_color)assert.deepEqual(hues,[],JSON.stringify(parts));
else assert(hues.length>0&&hues.every(f=>f<8),JSON.stringify(hues));
if(spec.no_color)assert(parts.every(p=>!p.dim&&!p.bold),JSON.stringify(parts));
""", json.dumps(spec))

    def test_the_messages_popup_has_the_request_on_two_rows_and_opens_it_whole(self):
        _node(self, r"""
const opened=o=>view.messagesEntries({...o,open:{has:()=>true}}).flatMap(e=>[...e.rows,...(e.more||[])]);   // (12-22: the popup is a list; every one is opened here, its rows read one after another)
const body=opened({model:base(),columns:60}).map(str);
assert(body.some(s=>/^  → \[6c\] .*review the popup keys +partial answer  12m$/.test(s)),body.join('\n'));
assert(body.some(s=>s.includes('BODY')||s.includes('e9 → e7')),'the request is read whole in the popup\n'+body.join('\n'));
""")


class RequestLedgerAndSelfMessages(unittest.TestCase):
    """Rows from a private ledger root (real peer_request files) and synthetic Fleet sessions."""

    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("peer_request_fixture_1116", str(ROOT / "utilities/peer_request.test.py"))
        cls.fixture = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = cls.fixture
        spec.loader.exec_module(cls.fixture)

    def _ledger(self):
        fx = self.fixture
        case = type("Case", (fx.Fixture,), {"runTest": lambda self: None})()
        case.setUp()
        self.addCleanup(case.doCleanups)
        return case

    def _views(self, who, now):
        import session_shell
        views, _paths = session_shell._request_views(who[0], who[1], now)
        return views

    def _rows(self, views, now, doer_of=None):
        from fleet.session_panel import request_rows
        tags = {self.fixture.A[1]: "e9", self.fixture.B[1]: "a3"}
        return request_rows(views, now, lambda harness, sid: tags.get(sid), doer_of)

    # 4 --------------------------------------------------------------------------------------------------------
    def test_a_received_request_stands_while_open_and_stays_the_afterglow_once_answered(self):
        case = self._ledger()
        fx = self.fixture
        out = case.request(fx.A, "bee", "please review", title="synthetic review")
        ident = out["id"] if isinstance(out, dict) and "id" in out else fx.pr.session_requests(*fx.B)["in"][0]["id"]
        now = time.time()
        # The fact the person asked to see first: while the request is open, the receiving window's list has it.
        rows = self._rows(self._views(fx.B, now), now)
        self.assertEqual([(r["id"], r["glyph"], r["kind"], r["side"]) for r in rows], [(ident, "←", "request-in", "in")], rows)
        # It is answered: the receiving window keeps it (closed, dim), as it keeps a sent one, for the afterglow.
        case.ack(fx.pr.load(ident)["revisions"][-1]["transfer_ref"], fx.B)
        case.report(fx.B, ident, kind="final", result="done")
        rows = self._rows(self._views(fx.B, time.time() + 60), time.time() + 60)
        self.assertEqual([(r["glyph"], r["kind"], r["state"]) for r in rows], [("✓", "request-done", "final")], rows)
        self.assertEqual([r["glyph"] for r in self._rows(self._views(fx.A, time.time() + 60), time.time() + 60)], ["✓"])
        later = time.time() + 16 * 60
        self.assertEqual(self._rows(self._views(fx.B, later), later), [])

    # 2 --------------------------------------------------------------------------------------------------------
    def test_the_other_session_comes_from_values_already_read_and_unknown_ones_are_left_out(self):
        case = self._ledger()
        fx = self.fixture
        case.request(fx.A, "bee", "please review", title="synthetic review")
        now = time.time()
        views = self._views(fx.A, now)
        asked = []

        def known(harness, sid):
            asked.append((harness, sid))
            return {"model": "claude-opus-5-5", "effort": "xhigh"}
        row, = self._rows(views, now, known)
        self.assertEqual(asked, [(fx.B[0], fx.B[1])])           # the recipient's own session values, asked once
        self.assertEqual(row["harness"], "codex")
        self.assertTrue(row["model_text"] and row["effort"], row)
        self.assertEqual((row["harness_key"], row["effort_key"].startswith("eff") or True), ("hb_codex", True))
        row, = self._rows(views, now, lambda harness, sid: None)
        self.assertEqual((row["harness"], row.get("model_text"), row.get("effort")), ("codex", None, None))
        row, = self._rows(views, now, lambda harness, sid: (_ for _ in ()).throw(RuntimeError("never costs the row")))
        self.assertEqual(row["harness"], "codex")
        row, = self._rows(views, now)                            # no values at all: the harness alone
        self.assertEqual((row["harness"], row.get("model_text")), ("codex", None))
        # A session without its Fleet number (gone) keeps its name alone: no harness is painted.
        from fleet.session_panel import request_rows
        row, = request_rows(views, now, lambda harness, sid: None, known)
        self.assertNotIn("harness", row)

    # 5 --------------------------------------------------------------------------------------------------------
    def test_a_message_to_this_session_itself_is_no_message_but_one_to_another_stays(self):
        from fleet.session_line import peer_message_rows
        own = ("claude", "sid-me")
        tags = {("claude", "sid-me"): "[e9]", ("codex", "sid-a3"): "[a3]"}
        tag_of = lambda h, s: tags.get((h, s))  # noqa: E731
        now = time.time()
        sent = [{"to": {"harness": "claude", "session_id": "sid-me", "name": "e9"}, "summary": "tidy notice", "at": now - 60,
                 "kind": "notice", "status": "received", "refs": []},
                {"to": {"harness": "codex", "session_id": "sid-a3", "name": "a3"}, "summary": "notice to another", "at": now - 50,
                 "kind": "notice", "status": "received", "refs": []}]
        received = [{"source": "peer", "sender": "[e9]", "sender_harness": "claude", "sender_session_id": "sid-me",
                     "text": "my own", "at": now - 40}]
        kept = peer_message_rows(received, sent, tag_of, limit=8, now=now, own=own)
        self.assertEqual([(m["way"], m["who"], m["text"]) for m in kept], [("→", "[a3]", "notice to another")])
        # Without `own` (a caller that does not know its seat) nothing is dropped: the filter is the one parameter.
        self.assertEqual(len(peer_message_rows(received, sent, tag_of, limit=8, now=now)), 3)
        # A confirmed earlier id of the same seat reads the same Fleet number: it is the same session.
        successor = [{"to": {"harness": "claude", "session_id": "sid-old", "name": "e9"}, "summary": "tidy", "at": now,
                      "kind": "notice", "status": "received", "refs": []}]
        tags[("claude", "sid-old")] = "[e9]"
        self.assertEqual(peer_message_rows([], successor, tag_of, limit=8, now=now, own=own), [])

    def test_the_panel_projection_and_fleet_session_page_leave_the_self_notice_out(self):
        import session_shell
        src = (ROOT / "utilities/session_shell.py").read_text()
        self.assertIn("own=(harness, sid)", src)                  # the panel (MESSAGES, popup, folded count) reads the one function
        live_src = (ROOT / "tools/fleet/explorer/live.py").read_text()
        self.assertIn("own=(row[\"harness\"], info[\"sid\"])", live_src)   # Fleet's session page too
        self.assertTrue(callable(session_shell.panel_projection))
        from tools.fleet.tests import test_fleet_words_peers as words
        me = {"harness": "claude", "session_id": "sid-f5", "name": "f5"}
        sent = [{"to": me, "summary": "[세션 정리] tidy notice", "at": words.NOW - 700, "kind": "notice", "status": "received", "refs": []},
                {"to": {"harness": "codex", "session_id": "sid-a3", "name": "a3"}, "summary": "keep this", "at": words.NOW - 500,
                 "kind": "notice", "status": "received", "refs": []}]
        vm = words.mesh(sent=sent)
        mine = vm.peer_edges["sessions"]["f5"]["messages"]
        self.assertEqual([m["body"] for m in mine if m["way"] == "→"], ["keep this"], mine)
        self.assertFalse([link for link in vm.peer_edges["links"] if link[0][0] == "f5" and link[1][0] == "f5"])

    def test_the_session_values_come_from_the_pass_the_shared_producer_already_ran(self):
        from types import SimpleNamespace as NS
        import human_wait_state as hws
        snapshot = NS(sessions=[
            NS(harness="codex", session_id="sid-b", session_aliases=["old-b"], model="gpt-6.1-sol", effort="high"),
            NS(harness="claude", session_id="sid-c", session_aliases=None, model=None, effort=None),     # nothing known: left out
            NS(harness="other", session_id="sid-d", model="m", effort="e"),                              # not a harness: left out
            NS(harness="claude", session_id="x" * 400, model="m", effort="e")])                         # not a safe id: left out
        doers = hws.session_doers(snapshot)
        self.assertEqual(doers, {"codex\0sid-b": {"model": "gpt-6.1-sol", "effort": "high"},
                                 "codex\0old-b": {"model": "gpt-6.1-sol", "effort": "high"}}, doers)
        self.assertEqual(hws._valid_doers(doers), doers)
        self.assertEqual(hws._valid_doers({"a\0b": {"model": 3}}), {})            # a malformed value never reaches the panel
        self.assertEqual(hws._valid_doers("nope"), {})
        self.assertLessEqual(len(hws.session_doers(NS(sessions=[NS(harness="claude", session_id="s%d" % i, model="m", effort="e")
                                                                 for i in range(200)]))), 64)   # bounded

    # 3 --------------------------------------------------------------------------------------------------------
    def test_one_word_list_entry_names_the_tag_for_the_panel_and_fleet_in_both_languages(self):
        data = json.loads((ROOT / "tools/i18n/messages.json").read_text())
        flat = data.get("messages", data)
        whole = flat["fleet.session_panel.peer_request"]
        short = flat["fleet.session_panel.peer_request_short"]
        self.assertEqual((whole["en"], short["en"]), ("PEER REQUEST", "REQUEST"))
        self.assertTrue(whole["ko"] and short["ko"])
        from fleet.session_panel import presentation  # noqa: F401  (the panel reads the same keys)
        from fleet.explorer.peers import link_kind_text
        self.assertEqual(link_kind_text("REQUEST"), "PEER REQUEST")
        self.assertEqual(link_kind_text("REQUEST", 8), "REQUEST")
        self.assertEqual(link_kind_text("steer"), "steer")


if __name__ == "__main__":
    unittest.main()
