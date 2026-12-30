"""11-21 (the person: "버튼을 REPO의 아래에 각각을 두고 +? 숫자 띄우고 백로그랑 현황을 나열하자" / "각각 3줄 정도씩 목록으로 만들고 추가분을 +? 형식으로"):
the panel's STATUS part and BACKLOG part under the REPO group, and the BACKLOG popup.

1. Beside the native area the REPO group ends in two parts, each a section head (`STATUS +2 ──── ›`, a press opens that popup) and its first three items (one row each,
   `!` before what waits, `·` before the rest; a press on one opens the popup standing on it). `+N` on the head counts the items not shown, as MESSAGES' does (none for
   zero). No item: the head alone. No document: the word dim, nothing under it, still pressable. The `STATUS ›` button on the REPO row is gone.
2. Short of rows the BACKLOG items go first (3, 2, 1, none), then the order MESSAGES and MEM already had, then the STATUS items; NOW, QUESTIONS and the route box
   never give up a row for the new parts (they go on MESSAGES, MEM, the SESSION head, then Git, PEERS and the two heads together: a head never stands without Git).
3. The bottom layout has no list: its first row ends in `STATUS +N ›  BACKLOG +N ›` and the panel is no taller.
4. The two parts' items come with the status value (one read, the document read again only where it changed: `have`), and the panel's drawing reads no file.
5. The BACKLOG popup is the status popup's list screen (`status-list.cjs`) over `<artifact root>/backlog.md` (11-26: the board of scheme A, its own tests in
   `utilities/session_shell_backlog_board_1126.test.py`); its campaigns are the document's `##` headings as written.
6. (From the review of #1793) a list dropped for its size leaves no stale style index; the document's rows are made only where the list is dropped.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import json
import shutil
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SHELL = ROOT / "utilities/session-shell"
NODE = shutil.which("node")
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]

HEAD = r"""
const assert=require('node:assert/strict'),path=require('node:path'),fs=require('node:fs');
const view=require(path.join(process.argv[1],'panel-view.cjs'));
const cells=s=>[...s].reduce((n,c)=>n+(/[ᄀ-ᅟ⺀-꓏가-힣豈-﫿︰-﹏＀-｠￠-￦\u{1f300}-\u{1faff}]/u.test(c)?2:1),0);
const str=r=>r.map(x=>x.text).join('');
const styles={dim:{dim:true},loc_repo:{foreground:253},lvl_g:{foreground:150},lvl_y:{foreground:186},lvl_r:{foreground:217,bold:true},
  g_blocked:{foreground:217},g_spin:{foreground:230},hb_claude:{foreground:116}};
const t=(text,key='dim')=>({text,...(styles[key]||{dim:key==='dim'})});
const MSGS=Array.from({length:7},(_,i)=>i+1).map(n=>({way:n%2?'←':'→',who:'[7'+n+']',harness:'claude',when:'09:0'+n,kind:'report',text:'시험용 메시지 '+n,body:'시험용 메시지 '+n,delivery:null}));
const MEMS=Array.from({length:5},(_,i)=>i+1).map(n=>({kind:'decision',age:n+'m',text:'시험용 기억 '+n+' 제목',tier:'durable',scope:'project',body:''}));
const route=i=>({id:'rt-'+i,title:'시험용 작업 '+i,kind:'working',state:'working',shape:'one-shot-owner',kind_word:'code',elapsed:(10+i)+'m',tool:'Edit',role:'owner',
  paint:{glyph:t('⠏','g_spin'),harness:t('claude','hb_claude'),model_text:t('Opus 5.5','hb_claude'),effort:t('xhigh','dim'),ctx:t('52%','lvl_g'),gauge5:[t('━━━','lvl_g'),t('──'),t(' '),t('52%','lvl_g')]}});
// The two parts' values as the host holds them: `{word, has_doc, items: [{mark, text, key}], total}`.
const SI=[{mark:'!',text:'시험용 정할 것 하나',key:'i:a1'},{mark:'',text:'시험용 하는 일 하나 · #101',key:'i:a2'},{mark:'',text:'시험용 하는 일 둘 — 제목이 길면 이렇게 잘린다 이렇게 길게 이어지는 시험용 제목입니다',key:'i:a3'}];
// (11-26, panel B: the BACKLOG items are the ones the backend chose by the person's priority, each with its four values.)
const BI=[{mark:'',text:'시험용 나중 일 하나',key:'i:b1',kind:'task',state:'ready',area:'Panel',date:'2026-11-26'},{mark:'',text:'시험용 나중 일 둘',key:'i:b2',kind:'fix',state:'discuss',date:'2026-11-20'},
  {mark:'',text:'시험용 나중 일 셋',key:'i:b3',kind:'note',date:'2025-12-01'}];
const part=(word,list,n,total,has=true)=>({word,has_doc:has,items:list.slice(0,n),total,...(word==='BACKLOG'?{year:2026,counts:{topics:total}}:{})});
const status=(n=3,total=5,has=true)=>part('STATUS',SI,n,total,has),backlog=(n=3,total=14,has=true)=>part('BACKLOG',BI,n,total,has);
function model(o={}){
  const routes=Array.from({length:o.routes??0},(_,i)=>route(i+1));
  return {styles,colors:256,tag:'[e9]',repo_side:[t('hearting','loc_repo')],worktrees:[t('wt 12')],repo:[t('hearting','loc_repo')],git_side:[t('branch'),t(' ✓','lvl_g')],git:[t('branch')],
    selected:[t('Opus 5.5','hb_claude'),t(' xhigh')],context_side:[t('━━━━','lvl_g'),t('────'),t(' 41%')],context:[t('ctx 41%','lvl_g')],quota:[t('5h ','dim'),t('23%','lvl_g')],
    session_title:'시험용 세션',now:'시험용 NOW 한 줄',route_label:routes.length?'route '+routes.length:undefined,route_count:routes.length,route_total:routes.length,routes,
    messages:MSGS.slice(-(o.messages??0)),memory_items:MEMS.slice(0,o.mem??0),
    ...(o.status!==undefined?{status_doc:o.status}:{}),...(o.backlog!==undefined?{backlog_doc:o.backlog}:{}),
    ...(o.peers===false?{}:{peers:{groups:[{steward:{tag:'e9',key:'hb_claude',me:true},members:[{tag:'d4',key:'hb_codex'}]}]}})};
}
// Two waits in the question box, one row each.
const brief=()=>({count:2,answerable:true,label:'QUESTIONS',waits:['시험용 질문?','시험용 둘째 질문?'].map((x,i)=>({word:'답 대기',answerable:true,open:'S4:t'+i+'@r',line:[t(x,'loc_repo')]}))});
const draw=(o={})=>view.render({width:o.width??59,height:o.height??40,side:o.side??true,tab:o.tab,model:model(o),state:'working',harness:'claude',frame:1000,since:990,
  brief:o.question?brief:undefined,sent:()=>[],cellWidth:cells,configuration:{side_width:o.width??59,rule_motion:'off',theme:'terminal',position:'right'}});
const lines=v=>v.rows.map(str);
const inside=v=>lines(v).map(l=>l.slice(2,-2).trimEnd());
const count=(v,re)=>inside(v).filter(l=>re.test(l)).length;
"""


@unittest.skipUnless(NODE, "needs node")
class PanelListsTest(unittest.TestCase):
    def node(self, body):
        result = subprocess.run([NODE, "-e", HEAD + body, str(SHELL)], capture_output=True, text=True, timeout=300)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def test_the_picture_under_the_repo_group_and_the_count_of_what_is_not_shown(self):
        # 11-26 (panel B): STATUS its head alone with the board's whole count, BACKLOG its head (`+N` the items not shown) and the chosen items state first.
        # 12-01 (the tabs): the parts stand in the records tab, right under QUESTIONS (top-anchored, the head at the row's start); the REPO group (one row, its Git words
        # in parentheses) carries neither them nor a button.
        self.node(r"""
const v=draw({status:status(),backlog:backlog(),routes:1,messages:3,mem:2,height:40,tab:'records'}),ls=lines(v);
assert.equal(ls[1],'│  REPO   hearting (branch ✓)  wt 12                      │');
assert.equal(ls[2],'│  PEERS  [e9] ⚑  ─ [d4]                                  │');
assert(/^│ +│$/.test(ls[7])&&/^│  작업/.test(ls[8]),ls.join('\n'));   // (12-22: one empty row over the tab row)
const want=[
'│  STATUS 5                                               │',
'│  BACKLOG +14                                            │',
'│   · Ready   TASK 11-26    Panel    시험용 나중 일 하나  │',
'│   · Discuss FIX  11-20    —        시험용 나중 일 둘    │',
'│   · —       NOTE 25-12-01 —        시험용 나중 일 셋    │'];
assert.deepEqual(ls.slice(10,15),want,ls.join('\n'));
assert(ls.every(l=>cells(l)===59));
assert(!v.hits.some(h=>/^popup:STATUS:/.test(h.action)),'no STATUS item and no press on one');
// The counts in the MESSAGES head's colour (`loc_repo`); the states the caution yellow, bold (Discuss, Waiting), Ready dim; the kinds the colour table's.
{const st=v.rows[10].find(p=>p.role==='button'),bk=v.rows[11].find(p=>p.role==='button');assert(st&&st.foreground===253&&bk&&bk.foreground===253,JSON.stringify([v.rows[10],v.rows[11]]));}
{const ready=v.rows[12].find(p=>/^Ready/.test(p.text)),talk=v.rows[13].find(p=>/^Discuss/.test(p.text)),task=v.rows[12].find(p=>p.text==='TASK'),fix=v.rows[13].find(p=>p.text==='FIX ');
 assert(ready.dim===true&&talk.foreground===186&&talk.bold===true&&task.foreground===150&&fix.foreground===186,JSON.stringify([v.rows[12],v.rows[13]]));}
// No `+N` where every item shows (the total is the two), and STATUS's count is the whole one.
{const a=inside(draw({status:status(3,3),backlog:backlog(2,2),height:40,tab:'records'}));
 assert(a.some(l=>/^\s*STATUS 3 *$/.test(l))&&a.some(l=>/^\s*BACKLOG \+2 *$/.test(l))&&a.filter(l=>/^  [!·] /.test(l)).length===2,a.join('\n'));}
// A total that was not told: STATUS counts what came, BACKLOG has no item and no count.
{const a=inside(draw({status:{word:'STATUS',has_doc:true,items:SI},backlog:{word:'BACKLOG',has_doc:true},height:40,tab:'records'}));
 assert(a.some(l=>/^\s*STATUS 3 *$/.test(l))&&a.some(l=>/^\s*BACKLOG *$/.test(l))&&a.filter(l=>/^  [!·] /.test(l)).length===0,a.join('\n'));}
// No item: the head alone (no empty row under it).
{const a=inside(draw({status:status(0,0),backlog:backlog(0,0),height:40,tab:'records'}));
 const at=a.findIndex(l=>/^\s*STATUS/.test(l));assert(/^\s*STATUS *$/.test(a[at])&&/^\s*BACKLOG \+0 *$/.test(a[at+1])&&a[at+2]==='',a.join('\n'));}
{const a=inside(draw({status:status(0,7),backlog:backlog(0,9),height:40,tab:'records'}));assert(a.some(l=>/^\s*STATUS 7 *$/.test(l))&&a.some(l=>/^\s*BACKLOG \+9 *$/.test(l)),a.join('\n'));}
// The REPO row has no button (in any tab), and the heads stand after PEERS.
for(const tab of ['work','records']){const a=inside(draw({status:status(),backlog:backlog(),height:40,tab}));assert(!a[1].includes('›')&&/^ REPO   hearting \(branch ✓\)  wt 12$/.test(a[1]),a[1]);
 const at=re=>a.findIndex(l=>re.test(l));
 if(tab==='records')assert(at(/^ PEERS/)<at(/^\s*STATUS/)&&at(/^\s*STATUS/)<at(/^\s*BACKLOG/));
 else assert(at(/^ ?STATUS/)<0&&at(/^ ?BACKLOG/)<0);}
""")

    def test_a_missing_document_is_a_dim_word_and_no_root_has_no_part(self):
        self.node(r"""
// 12-01 (the tabs): the parts are drawn in the records tab. No document: the word plain dim (not the title role), `›` dim, no item, and a press still opens the popup.
{const v=draw({status:status(0,0,false),backlog:backlog(0,0,false),height:40,tab:'records'}),a=inside(v);
 for(const [word,action] of [['STATUS','popup:STATUS'],['BACKLOG','popup:BACKLOG']]){
  const at=a.findIndex(l=>l.trimStart().startsWith(word));assert(at>0);
  const w=v.rows[at].find(p=>p.role==='button');
  assert(w.dim===true&&w.text.includes(word)&&!v.rows[at].some(p=>p.text==='›'),JSON.stringify(v.rows[at]));
  assert(v.hits.some(h=>h.row===at&&h.action===action));}
 assert(!a.some(l=>/^ *[!·] /.test(l)));}
// With a document the word has the title role (as the other sections' heads).
{const v=draw({status:status(),backlog:backlog(),height:40,tab:'records'});const at=inside(v).findIndex(l=>l.trimStart().startsWith('STATUS'));assert.equal(v.rows[at].find(p=>p.role==='button')?.role,'button');}
// Only one of the two parts has a value: only that one stands. No value at all (no artifact root): nothing, no press.
{const a=inside(draw({status:status(),height:40,tab:'records'}));assert(a.some(l=>l.trimStart().startsWith('STATUS'))&&!a.some(l=>l.trimStart().startsWith('BACKLOG')));}
for(const status_doc of [undefined,null,{word:'',has_doc:true}]){const v=draw({status:status_doc,backlog:status_doc,height:40,tab:'records'}),a=inside(v);
 assert(!a.some(l=>/^ *(STATUS|BACKLOG)/.test(l)),JSON.stringify(status_doc));assert(!v.hits.some(h=>/STATUS|BACKLOG/.test(h.action)));}
""")

    def test_presses_on_a_head_open_its_popup_and_on_an_item_open_it_standing_on_that_item(self):
        self.node(r"""
const v=draw({status:status(),backlog:backlog(),height:40,tab:'records'}),a=inside(v);
const at=re=>a.findIndex(l=>re.test(l));
const sh=at(/^\s*STATUS/),bh=at(/^\s*BACKLOG/);
const acts=v.hits.filter(h=>/popup:(STATUS|BACKLOG)/.test(h.action)).map(h=>[h.row,h.action]);
// 11-26 (panel B): STATUS is its head alone (no item, no press on one); BACKLOG's chosen items open the board standing on them.
assert.deepEqual(acts,[[sh,'popup:STATUS'],[bh,'popup:BACKLOG'],[bh+1,'popup:BACKLOG:i:b1'],[bh+2,'popup:BACKLOG:i:b2'],[bh+3,'popup:BACKLOG:i:b3']],JSON.stringify(acts));
assert.equal(bh,sh+1);
// A press stands for the whole row; no press on the REPO, PEERS or SESSION rows.
assert(v.hits.filter(h=>/popup:(STATUS|BACKLOG)/.test(h.action)).every(h=>h.left===2&&h.right===56));
assert(!v.hits.some(h=>h.row<sh&&/STATUS|BACKLOG/.test(h.action)));
// An item with no key opens the popup at its top: the head's own press.
{const w=draw({status:status(),backlog:{...backlog(),items:[{mark:'',text:'시험용 키 없음'}]},height:40,tab:'records'});
 assert(w.hits.some(h=>h.action==='popup:BACKLOG'&&/^  · —       TBD  —     —        시험용 키 없음$/.test(inside(w)[h.row])),JSON.stringify(w.hits)+'\n'+inside(w).join('\n'));}
""")

    def test_narrow_panels_cut_the_head_and_the_items(self):
        self.node(r"""
for(const width of [59,44,40,36,32,30]){
  const v=draw({width,status:status(),backlog:backlog(),height:50,tab:'records'}),ls=lines(v),a=inside(v);
  assert(ls.every(l=>cells(l)===width),width+'\n'+ls.join('\n'));
  const sh=a.findIndex(l=>/^\s*STATUS/.test(l)),bh=a.findIndex(l=>/^\s*BACKLOG/.test(l));
  assert(sh>0&&bh===sh+1,width+'\n'+ls.join('\n'));   // (11-26, panel B: STATUS lists nothing)
  assert(/^\s*STATUS 5 *$/.test(a[sh])&&/^\s*BACKLOG \+14 *$/.test(a[bh]),a[sh]+'|'+a[bh]);
  // The items state first; the area from 55 cells inside; the title is cut at the width. The date column is as wide as the widest date shown (one of
  // another year here, eight cells), so under 36 cells it goes before the title is left under three cells (a date of this year alone stays at 30: below).
  if(width>=36)assert(/^  · Ready   TASK 11-26 /.test(a[bh+1])&&/^  · Discuss FIX  11-20 /.test(a[bh+2])&&/^  · —       NOTE 25-12-01 /.test(a[bh+3]),width+'\n'+a.join('\n'));
  else assert(/^  · Ready   TASK 시험용/.test(a[bh+1])&&/^  · —       NOTE 시험용/.test(a[bh+3]),width+'\n'+a.join('\n'));
  assert.equal(a[bh+1].includes('Panel'),width>=59,a[bh+1]);
  if(width<=44)assert(a[bh+1].endsWith('…'),a[bh+1]);
}
{const a=inside(draw({width:30,status:status(),backlog:backlog(2,14),height:50,tab:'records'}));assert(/^  · Ready   TASK 11-26 시…$/.test(a.find(l=>/^  · Ready/.test(l))),a.join('\n'));}
// The least a head is: `STATUS 5 ›` (the count gives way to nothing but a space and `›` before the word does).
{const v=draw({width:24,status:status(),backlog:backlog(),height:50,tab:'records'}),a=inside(v);assert(a.some(l=>/^\s*STATUS( 5)? *$/.test(l))&&lines(v).every(l=>cells(l)===24),a.join('\n'));}
// Hangul is two cells: a row never passes the panel.
{const v=draw({width:30,status:status(),backlog:{...backlog(),items:[{...BI[0],text:'한글로만 이루어진 아주 긴 제목이라서 잘려야 합니다 한글로만',key:'i:x'}]},height:50,tab:'records'});
 assert(lines(v).every(l=>cells(l)===30));}
""")

    # The one rule (11-22): the lists are the first to give way and the rest of the panel is what it is without them. The helper below draws a panel
    # (messages 0 is none) and sorts its rows by what each is, from the rows' own presses: `list` (a head or an item of STATUS or BACKLOG), `blank`, `mm-head`, `mm-item`
    # (MESSAGES' and MEM's rows under their head), the REPO row, and any other row.
    SORT = r"""
const drawN=o=>view.render({width:o.width,height:o.height,side:true,tab:o.tab,model:{...model(o),messages:MSGS.slice(7-(o.messages??0))},state:'working',harness:'claude',frame:1000,since:990,
  brief:o.question?brief:undefined,sent:()=>[],cellWidth:cells,configuration:{side_width:o.width,rule_motion:'off',theme:'terminal',position:'right'}});
function sort(v){
  const ins=lines(v).map(l=>l.slice(2,-2)),act=new Map();
  for(const h of v.hits){if(!act.has(h.row))act.set(h.row,[]);act.get(h.row).push(h.action);}
  const out=[];let prev='';
  for(let i=1;i<ins.length-1;i++){
    const first=(act.get(i)||[])[0]||'';let k='row';
    if(i===1)k='repo';
    else if(/^popup:(STATUS|BACKLOG)/.test(first))k='list';
    else if(/^popup:(MESSAGES|MEM)/.test(first)){const n=first.startsWith('popup:MESSAGES')?'MESSAGES':'MEM';k=prev===n?'mm-item':'mm-head:'+n;prev=n;}
    else if(!ins[i].trim())k='blank';
    if(!k.startsWith('mm-'))prev='';
    out.push({k,t:ins[i]});
  }
  return {lines:lines(v),rows:out};
}
// What the panel is apart from the lists, the empty rows and the rows under MESSAGES' and MEM's heads (their heads stand, their words are not compared: a count in them moves).
const rest=p=>p.rows.filter(r=>!['list','blank','mm-item'].includes(r.k)).map(r=>r.k==='repo'?'REPO':r.k.startsWith('mm-head')?r.k:r.t);
// (12-02, the work tab's boxes: the frame's three rows without a word give way where any tab's middle stands larger with them, the records tab's
// with its lists too: what is compared of the rest is its rows with words.)
const said=p=>rest(p).filter(x=>!/^[─━ ]*$/.test(x));
const items=(p,name)=>{let on=false,n=0;for(const r of p.rows){if(r.k==='list'){if(/^\s*(STATUS|BACKLOG)\b/.test(r.t))on=r.t.trimStart().startsWith(name);else if(on)n++;}else on=false;}return n;};
const mmRows=(p,name)=>{let on=false,n=0;for(const r of p.rows){if(r.k==='mm-head:'+name)on=true;else if(on&&r.k==='mm-item')n++;else on=false;}return n;};
"""

    def test_the_lists_never_move_the_rest_of_the_panel(self):
        # 12-01 (the tabs): the lists stand in the records tab; there the REPO row has no button and every other row is as without them.
        # Every list state at every height from 6 to 60, at the four widths: with the lists up the panel, but for their rows, the empty rows and the rows under MESSAGES' and
        # MEM's heads, is the panel without them; where the heads are not up the whole panel is, byte for byte (the REPO row has no button).
        self.node(self.SORT + r"""
const lists=[[status(3,5),backlog(3,14)],[status(1,1),backlog(1,1)],[status(0,0),backlog(0,0)],[status(0,0,false),backlog(0,0,false)],[status(3,5),undefined]];   // the last: no BACKLOG value at all (the older host)
const frame=p=>said(p).filter(r=>!r.startsWith('mm-head'));
let cases=0,up=0,off=0,short=0;
for(const width of [59,44,40,30])for(let height=6;height<=60;height++)for(const question of [false,true])for(const routes of [0,3])for(const messages of [0,7])for(const mem of [0,5]){
  const peers=height%2===0,o={width,height,question,routes,messages,mem,peers,tab:'records'},base=sort(drawN({...o,status:undefined,backlog:undefined}));
  lists.forEach(([s,b],n)=>{
    if(n>=3&&(height%3||width!==44))return;   // the mixed document states: a third of the heights
    const v=drawN({...o,status:s,backlog:b}),p=sort(v),where=JSON.stringify(o)+n+'\n'+p.lines.join('\n')+'\n'+base.lines.join('\n');
    assert.equal(p.lines.length,height,where);assert(p.lines.every(l=>cells(l)===width),where);cases++;
    const heads=p.rows.filter(r=>r.k==='list'&&/^\s*(STATUS|BACKLOG)\b/.test(r.t)).length;
    if(heads){
      up++;assert(heads>=1&&heads<=(n===4?1:2),where);
      assert.deepEqual(frame(p),frame(base),where);   // (MEM shares the tab's middle with the lists: its head may stand or give way)
      // The BACKLOG items are never short while an empty row is left (a fold that frees several rows at once leaves some: the items stand on them again), and the STATUS items come first.
      const have=[3,1,0,0,0][n],bItems=items(p,'BACKLOG'),sItems=items(p,'STATUS'),blank=p.rows.filter(r=>r.k==='blank').length;
      if(bItems<have)short++;
      assert(!(bItems<have&&blank>0),'a BACKLOG item short with an empty row\n'+where);
      assert.equal(sItems,0,'no STATUS item at any size (11-26, panel B)\n'+where);
      assert(!v.hits.some(h=>h.row===1&&/^popup:(STATUS|BACKLOG)/.test(h.action)),'no buttons beside the heads\n'+where);
    }else{
      off++;
      assert.deepEqual(p.lines,base.lines,where);
      assert(!v.hits.some(h=>h.row===1&&/^popup:(STATUS|BACKLOG)/.test(h.action)),where);
    }
  });
}
assert(up>1000&&off>500&&short>100,[cases,up,off,short].join(' '));
""")

    def test_the_lists_give_way_first_and_in_their_order_as_the_height_falls(self):
        # 11-26 (panel B): STATUS lists nothing; the BACKLOG items the person ranked stand under their head.
        # 12-01 (the tabs): the records tab holds STATUS, BACKLOG and MEM as peers under QUESTIONS, and the frame gives way as though the middle took 8 rows, so the frame
        # rows are the same with and without the lists. Height by height: MEM's rows fold, then MEM's head, then the BACKLOG items (the last first), then the BACKLOG
        # head, then the STATUS head. (MESSAGES lives in the requests tab and no longer folds here.)
        self.node(self.SORT + r"""
const o={width:44,question:true,routes:3,messages:7,mem:5,peers:true,tab:'records'};
const seen=[];
for(let h=70;h>=14;h--){
  const p=sort(drawN({...o,height:h,status:status(),backlog:backlog()})),base=sort(drawN({...o,height:h}));
  const kinds=p.rows.filter(x=>x.k==='list'&&/^\s*(STATUS|BACKLOG)\b/.test(x.t)).map(x=>x.t.trimStart().slice(0,3));
  const r={h,b:items(p,'BACKLOG'),s:items(p,'STATUS'),heads:kinds.length,status:kinds.includes('STA'),backlog:kinds.includes('BAC'),mem:mmRows(p,'MEM'),
    memHead:p.rows.some(x=>x.k==='mm-head:MEM'),mem0:mmRows(base,'MEM')};
  seen.push(r);const w=JSON.stringify(r)+'\n'+p.lines.join('\n');
  assert.deepEqual(said(p).filter(x=>!x.startsWith('mm-head')),said(base).filter(x=>!x.startsWith('mm-head')),w);
  assert.equal(r.s,0,'no STATUS item at any size (11-26, panel B)\n'+w);
  assert(!r.memHead||r.heads===2,'MEM keeps its head only while both heads stand\n'+w);
  // The BACKLOG items give way only once MEM has no row left; the BACKLOG head, only once no BACKLOG item is.
  if(r.b<3)assert(r.mem===0,w);
  if(!r.backlog)assert.equal(r.b,0,w);
  if(!r.status)assert(!r.backlog,'the STATUS head is the last to go\n'+w);
}
// Falling, nothing comes back.
for(let i=1;i<seen.length;i++){
  const a=seen[i-1],b=seen[i];
  assert(b.b<=a.b&&b.heads<=a.heads&&b.mem<=a.mem&&(!b.memHead||a.memHead),JSON.stringify([a,b]));
}
// And the steps all stand in this run, in this order: MEM's rows, MEM's head, the BACKLOG items, the BACKLOG head, the STATUS head (sampled to 6 rows).
for(let h=13;h>=6;h--){const p=sort(drawN({...o,height:h,status:status(),backlog:backlog()})),k=p.rows.filter(x=>x.k==='list'&&/^\s*(STATUS|BACKLOG)\b/.test(x.t)).map(x=>x.t.trimStart().slice(0,3));
  seen.push({h,b:items(p,'BACKLOG'),s:0,heads:k.length,status:k.includes('STA'),backlog:k.includes('BAC'),mem:mmRows(p,'MEM'),memHead:p.rows.some(x=>x.k==='mm-head:MEM')});}
const first=f=>seen.findIndex(f);
const at=[first(r=>r.mem<r.mem0),first(r=>!r.memHead),first(r=>r.b<3),first(r=>!r.backlog),first(r=>!r.status)];
assert(at.every(x=>x>0)&&at.every((x,i)=>i===0||at[i-1]<=x),JSON.stringify({at}));
assert(at[0]<at[2]&&at[2]<at[3]&&at[3]<at[4],JSON.stringify({at}));
// The full panel stands whole and the same at a height with room to spare.
assert.deepEqual([seen[0].b,seen[0].s,seen[0].heads],[3,0,2]);
""")

    def test_repo_buttons_and_message_count_at_the_question_box_transition(self):
        # 12-01 (the tabs): the REPO row's two buttons are gone (STATUS and BACKLOG are the records tab's heads), so at the question box's transition the row carries no press;
        # the count on MESSAGES' head (the requests tab's) still says what the rows do not show.
        self.node(self.SORT + r"""
const o={width:44,question:true,routes:3,messages:7,mem:5,peers:true};
const result=[];
for(const height of [27,26,25]){
  const v=drawN({...o,height,status:status(),backlog:backlog(),tab:'requests'}),p=sort(v);
  const buttons=v.hits.filter(h=>/^popup:(STATUS|BACKLOG)/.test(h.action)),repoPresses=v.hits.filter(h=>h.row===1);
  const messageHead=inside(v).find(l=>/^MESSAGES\b/.test(l));
  result.push({height,buttons:buttons.length,repoPresses:repoPresses.length,
    messages:mmRows(p,'MESSAGES'),count:Number(/\+(\d+)/.exec(messageHead||'')?.[1])});
}
for(const {buttons,repoPresses,messages,count} of result){
  assert.equal(buttons,0,JSON.stringify(result));
  assert.equal(repoPresses,0,JSON.stringify(result));
  assert.equal(count,7-messages,JSON.stringify(result));
}
assert.deepEqual([result[1].messages,result[1].count],[5,2],JSON.stringify(result));   // (12-02: five at most, three from 11-20)
""")

    def test_the_repo_row_ends_in_the_two_buttons_where_the_heads_go_and_gives_way_as_the_bottom_row_does(self):
        # 11-26 (panel B): the row's value is the repository row's, its Git words in parentheses; it stays whole (`wt` and the label's column go first).
        # 12-01 (the tabs): the two buttons are gone from the row in every tab and at every height (STATUS and BACKLOG are the records tab's heads, or nothing where
        # it has no room): the row carries no press, and the bottom layout alone keeps the two buttons (next test).
        self.node(self.SORT + r"""
for(const [w,want] of [[59,/^ REPO   hearting \(branch ✓\)  wt 12$/],[50,/^ REPO   hearting \(branch ✓\)  wt 12$/],[44,/^ REPO   hearting \(branch ✓\)  wt 12$/],
  [40,/^ REPO   hearting \(branch ✓\)  wt 12$/],[30,/^ REPO hearting \(branch ✓\)$/]])for(const tab of ['work','requests','records'])for(const height of [14,24,40]){
  const v=drawN({width:w,height,question:true,routes:3,messages:7,mem:5,peers:true,status:status(),backlog:backlog(),tab}),p=sort(v);
  assert.match(p.rows[0].t.trimEnd(),want,w+' '+tab+' '+p.rows[0].t);
  assert(!/›/.test(p.lines[1]),p.lines[1]);
  assert(p.lines.every(l=>cells(l)===w));
  assert(!v.hits.some(h=>h.row===1),w+' '+tab+' '+JSON.stringify(v.hits.filter(h=>h.row===1)));
}
// Only the STATUS value (no backlog value): the row still carries no press.
{const v=drawN({width:44,height:14,question:true,routes:3,messages:7,mem:5,peers:true,status:status(3,5),tab:'records'});
 assert(!v.hits.some(h=>h.row===1));}
""")

    def test_the_bottom_layout_has_two_buttons_and_no_list_and_is_no_taller(self):
        self.node(r"""
const two=(w,h,s,b,o={})=>draw({side:false,width:w,height:h,status:{word:'STATUS',has_doc:true,items:SI,total:s},backlog:{word:'BACKLOG',has_doc:true,items:BI,total:b,counts:{topics:b}},...o});
for(const w of [120,80,60]){const v=two(w,8,5,14),ls=lines(v);
  assert(/STATUS(?: \+\d+)? +BACKLOG(?: \+\d+)? +│$/.test(ls[1])||/ ›  › │$/.test(ls[1]),w+' '+ls[1]);
  assert(ls.every(l=>cells(l)===w));
  assert(!ls.some(l=>/^│ [!·] /.test(l)),ls.join('\n'));
  const [a,b]=['popup:STATUS','popup:BACKLOG'].map(x=>v.hits.find(h=>h.row===1&&h.action===x));
  assert(a&&b&&a.left===2&&b.right===w-3&&a.right+1===b.left,JSON.stringify(v.hits));
  // No taller than the panel without them, whatever the height.
  for(const h of [3,4,5,6,8,12]){assert.equal(lines(two(w,h,5,14)).length,lines(draw({side:false,width:w,height:h})).length);}}
// The counts go first, then the words: 120 and 80 whole, 60 the words only, 52 the arrows only.
assert.match(lines(two(120,8,5,14))[1],/ctx 41% +STATUS \+5 +BACKLOG \+14 +│$/);
assert.match(lines(two(80,8,5,14))[1],/ctx 41% +STATUS \+5 +BACKLOG \+14 +│$/);
assert.match(lines(two(60,8,5,14))[1],/ctx 41% +STATUS +BACKLOG +│$/);
assert.match(lines(two(52,8,5,14))[1],/… +STATUS +BACKLOG +│$/);
// A zero count is not written.
assert.match(lines(two(120,8,0,0))[1],/ctx 41% +STATUS +BACKLOG \+0 +│$/);
""")

    def test_a_backlog_longer_than_is_read_says_so_with_a_plus_after_its_count(self):
        self.node(r"""
const more=(n,total,has=true)=>({...backlog(n,total,has),more:true});
const heads=(b,o={})=>inside(draw({status:status(),backlog:b,height:40,tab:'records',...o})).filter(l=>/^\s*BACKLOG/.test(l));
// `+N` is what the rows do not show, and the `+` after it that the file has more than was read.
assert(/^\s*BACKLOG \+3000\+ *$/.test(heads(more(3,3000))[0]),heads(more(3,3000))[0]);
assert(/^\s*BACKLOG \+3000 *$/.test(heads(backlog(3,3000))[0]));
// Nothing hidden by the rows and still more in the file: `+` alone.
assert(/^\s*BACKLOG \+3\+ *$/.test(heads(more(3,3))[0]),heads(more(3,3))[0]);
// The items go first and the count grows with them, the `+` stays.
{const ls=inside(draw({status:status(),backlog:more(3,3000),routes:1,messages:3,mem:2,height:34,tab:'records'}));
 assert(ls.some(l=>/^\s*BACKLOG \+\d+\+ *$/.test(l)),ls.join('\n'));}
// The bottom layout's button.
const two=(w,s,b)=>draw({side:false,width:w,height:8,status:{word:'STATUS',has_doc:true,items:SI,total:s},backlog:{...b,word:'BACKLOG',has_doc:true,items:[],counts:{topics:b.total}}});
assert.match(lines(two(120,5,{total:2997,more:true}))[1],/STATUS \+5 +BACKLOG \+2997\+ +│$/);
assert.match(lines(two(120,5,{total:0,more:true}))[1],/STATUS \+5 +BACKLOG \+0\+ +│$/);
assert.match(lines(two(120,5,{total:2997,more:false}))[1],/BACKLOG \+2997 +│$/);
""")

    def test_the_drawing_reads_no_file_and_asks_nothing(self):
        out = self.node(r"""
const calls=[];
for(const name of Object.getOwnPropertyNames(fs))if(typeof fs[name]==='function'&&/^(read|stat|lstat|open|access|exists|readdir|realpath)/.test(name)){
  const real=fs[name];fs[name]=function(...a){calls.push(name);return real.apply(this,a);};}
for(let i=0;i<60;i++)for(const side of [true,false])draw({side,width:side?59:100,height:side?34:8,status:status(),backlog:backlog(),routes:1,messages:3,mem:2});
console.log(JSON.stringify({file_reads:calls.length}));
""")
        self.assertEqual(json.loads(out.strip().splitlines()[-1]), {"file_reads": 0})


# -- the backend: the two short lists, the backlog document and its popup -------------------------------------------------------

BACKLOG = """# 시험용 백로그
갱신 2026-11-21 11:02

## 2026-11-02_some-campaign
- 일 하나
  date: 2026-11-20
  source: 어딘가
  note: 맥락 하나
- 일 둘
  - 하위 항목은 일이 아니다

## 2026-10-01_other-campaign
- 다른 일

```
## 코드 울타리 안
- 세지 않는다
```

## Unassigned
- 정해지지 않은 일
"""

# 11-26 (panel B): the same document with the order the person gave (`priority:`, 1 first; the same number in the document's order). The panel's items
# are these alone: 일 둘 (1), 일 하나 (2, first in the document), 다른 일 (2); the item with no priority is never chosen.
RANKED = (BACKLOG.replace("  date: 2026-11-20\n", "  date: 2026-11-20\n  priority: 2\n").replace("- 일 둘\n", "- 일 둘\n  priority: 1\n")
          .replace("- 다른 일\n", "- 다른 일\n  priority: 2\n"))

STATUS_PAGE = """<!-- hearting:campaign-document v1 -->
# 시험용 캠페인

갱신 2026-11-21 11:02

## 하는 중
- 하는 일 A
- 하는 일 B
- 하는 일 C
- 하는 일 D

## 최근에 끝난 것
- 끝난 일
앞서 끝난 기록 3개는 접어 둠.
"""
# An older generated page still has the section the generator wrote before 11-22 (a question stands on the question screens only).
STATUS_PAGE_OLD = STATUS_PAGE.replace("## 최근에 끝난 것", "## 기다리는 것\n- 정할 것 하나\n- 정할 것 둘\n\n## 최근에 끝난 것")


class BackendTest(unittest.TestCase):
    def setUp(self):
        from fleet import session_status
        import session_shell
        self.status, self.shell = session_status, session_shell
        self._tmp = tempfile.TemporaryDirectory(prefix="rl")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()
        patch = mock.patch.object(session_status, "_root", lambda cwd, now: str(self.root))
        patch.start()
        self.addCleanup(patch.stop)
        self.cwd = str(self.root)

    def backlog(self, text=BACKLOG):
        path = self.root / "backlog.md"
        path.write_text(text, encoding="utf-8")
        return path

    def page(self, name="2026-11-02_some-campaign", text=STATUS_PAGE):
        folder = self.root / "campaigns" / name
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "campaign.md").write_text(text, encoding="utf-8")
        return {"path": str(folder / "campaign.md"), "has_doc": True}

    # (rule 5 of the form) ##-headings are the groups as written; a top bullet is an item; indented lines are its detail; fences are not read.
    def test_the_backlog_is_read_by_its_headings_bullets_and_indented_lines(self):
        parsed = self.status.parse_backlog(BACKLOG.splitlines())
        self.assertEqual(parsed["title"], "시험용 백로그")
        self.assertEqual(parsed["updated"], (2026, 11, 21, 11, 2))
        self.assertEqual([(g["name"], [i["text"] for i in g["items"]]) for g in parsed["groups"]],
                         [("2026-11-02_some-campaign", ["일 하나", "일 둘"]), ("2026-10-01_other-campaign", ["다른 일"]), ("Unassigned", ["정해지지 않은 일"])])
        self.assertEqual(parsed["groups"][0]["items"][0]["detail"], ["date: 2026-11-20", "source: 어딘가", "note: 맥락 하나"])
        self.assertEqual(parsed["groups"][0]["items"][1]["detail"], ["- 하위 항목은 일이 아니다"])      # a sub-bullet is detail, not an item
        # A document of another form does not break: what is read is shown, and no headings or no bullets is no item.
        for body in ("", "그냥 글\n", "- 머리말 없는 글머리표\n", "## 머리말만\n", "# 제목만\n\n갱신 2026-11-21 11:02\n", "\x00\x01 ## \n- \n"):
            parsed = self.status.parse_backlog(body.splitlines())
            self.assertEqual(sum(len(g["items"]) for g in parsed["groups"]), 0, body)
        # The same heading twice: two groups in the document's order.
        parsed = self.status.parse_backlog("## A\n- 1\n## A\n- 2\n- 3\n".splitlines())
        self.assertEqual([[i["text"] for i in g["items"]] for g in parsed["groups"]], [["1"], ["2", "3"]])

    def test_the_panels_backlog_items_are_the_newest_whatever_the_window_and_the_count_is_the_whole_documents(self):
        # 11-26 (panel B; the person: "백로그는 사용자가 말한 우선순위로 최대 3개 정도만 띄우고"): the items with a `priority:` line, the smallest first,
        # whichever this window's campaign is; the count is the whole document's. 12-03 ("애초에 백로그에 최근것 + 중요도가 모두 고려되어야할것 같은데"):
        # the same number the newest first (no date last, then the document's order), then the unranked ones the same way, five at most.
        parsed = self.status.parse_backlog(RANKED.splitlines())
        for own in ("2026-11-02_some-campaign", "2026-10-01_other-campaign", "", "2026-11-02_some-campaign-2"):
            items, total = self.status.panel_backlog_items(parsed, own)
            self.assertEqual([i["text"] for i in items], ["일 둘", "일 하나", "다른 일", "정해지지 않은 일"], own)
            self.assertEqual(total, 4)
        self.assertTrue(all(i["mark"] == "" and i["key"].startswith("i:") for i in items))
        self.assertEqual([(i["date"], i["kind"], i["state"], i["area"]) for i in items], [("", "tbd", "", ""), ("2026-11-20", "tbd", "", ""), ("", "tbd", "", ""), ("", "tbd", "", "")])
        self.assertTrue(all("priority" not in i for i in items))                  # the number is not drawn, so it is not sent
        # No item ranked (12-03): the dated one first, then the undated in the document's order. Five at most (12-02; three until then).
        self.assertEqual([i["text"] for i in self.status.panel_backlog_items(self.status.parse_backlog(BACKLOG.splitlines()), "")[0]], ["일 하나", "일 둘", "다른 일", "정해지지 않은 일"])
        four = RANKED.replace("- 정해지지 않은 일\n", "- 정해지지 않은 일\n  priority: 1\n")
        self.assertEqual([i["text"] for i in self.status.panel_backlog_items(self.status.parse_backlog(four.splitlines()), "")[0]], ["일 둘", "정해지지 않은 일", "일 하나", "다른 일"])
        # A wrong value leaves the item unranked, after the ranked one (12-03), and the document opens (0, a sign, a fraction, a word, two different
        # numbers); the same number twice is it.
        for value in ("0", "-1", "1.5", "first", "1 2"):
            body = "## A\n- 하나\n  priority: %s\n- 둘\n  priority: 3\n" % value
            self.assertEqual([i["text"] for i in self.status.panel_backlog_items(self.status.parse_backlog(body.splitlines()), "")[0]], ["둘", "하나"], value)
        body = "## A\n- 하나\n  priority: 2\n  priority: 1\n- 둘\n  priority: 3\n  priority: 3\n"
        self.assertEqual([i["text"] for i in self.status.panel_backlog_items(self.status.parse_backlog(body.splitlines()), "")[0]], ["둘", "하나"])

    def test_the_panels_status_items_are_the_list_screens_order_what_runs_with_its_keys_and_no_question(self):
        for page in (STATUS_PAGE, STATUS_PAGE_OLD):              # the older page, with its `기다리는 것`, gives the same items
            lines = page.splitlines()
            parsed = self.status.parse_listing(lines)
            items, total = self.status.panel_items(parsed)
            self.assertEqual([(i["mark"], i["text"]) for i in items], [("", "하는 일 A"), ("", "하는 일 B"), ("", "하는 일 C")])
            self.assertEqual(total, 4)                                                     # in progress 4; the finished, the folded and a question count nothing
            # The keys are the list screen's own: a press on the item can stand on it there.
            entries = self.status.listing_entries(parsed, 80)
            have = {entry["key"] for entry in entries if entry.get("key")}
            self.assertTrue({i["key"] for i in items} <= have)
            # One reading: the same items as the list screen draws, in the order it draws them.
            drawn = [text_of(entry["rows"][0]) for entry in entries if entry.get("key", "").startswith("i:")]
            self.assertEqual([t.strip() for t in drawn[:3]], [i["text"] for i in items])
            self.assertFalse([t for t in drawn if "정할 것" in t or "!" in t])

    def test_the_lists_are_read_with_the_value_and_a_document_that_did_not_change_is_not_read_again(self):
        view = self.page()
        self.backlog()
        got = self.status.panel_lists(self.cwd, view, {}, now=time.time())
        self.assertEqual(got["status"]["total"], 4)
        self.assertEqual(len(got["status"]["items"]), 3)
        self.assertEqual((got["backlog"]["has_doc"], got["backlog"]["total"]), (True, 4))
        # Asked again with the signs it gave: nothing is read or parsed.
        have = {"status": got["status"]["sign"], "backlog": got["backlog"]["sign"]}
        with mock.patch.object(self.status, "read_text", side_effect=AssertionError("read")), \
                mock.patch.object(self.status, "read_backlog", side_effect=AssertionError("read")), \
                mock.patch.object(self.status, "parse_listing", side_effect=AssertionError("parsed")), \
                mock.patch.object(self.status, "parse_backlog", side_effect=AssertionError("parsed")):
            again = self.status.panel_lists(self.cwd, view, have, now=time.time())
        self.assertEqual(again, {"status": {"same": True}, "backlog": {"same": True}})
        # A change (modification time or size) reads it again; the sign is text (a time in nanoseconds does not pass JSON numbers).
        self.assertIsInstance(got["backlog"]["sign"], str)
        path = self.backlog(BACKLOG + "- 더\n")
        os.utime(path, (1_800_000_000, 1_800_000_000))
        self.assertNotEqual(self.status.panel_lists(self.cwd, view, have, now=time.time())["backlog"], {"same": True})

    def test_no_backlog_an_unreadable_one_and_a_strange_one_stand_as_no_document_and_never_raise(self):
        view = self.page()
        got = self.status.panel_lists(self.cwd, view, {})
        self.assertEqual((got["backlog"]["has_doc"], got["backlog"]["items"], got["backlog"]["total"]), (False, [], 0))
        (self.root / "backlog.md").mkdir()                                                   # a folder of that name
        got = self.status.panel_lists(self.cwd, view, {})
        self.assertEqual((got["backlog"]["has_doc"], got["backlog"]["total"]), (False, 0))
        (self.root / "backlog.md").rmdir()
        (self.root / "backlog.md").symlink_to(self.root / "elsewhere.md")                    # a link (and a dangling one)
        self.assertEqual(self.status.panel_lists(self.cwd, view, {})["backlog"]["has_doc"], False)
        (self.root / "backlog.md").unlink()
        (self.root / "backlog.md").write_bytes(b"\xff\xfe## \x00\n- \xc3\n")                    # broken text
        got = self.status.panel_lists(self.cwd, view, {})
        self.assertEqual((got["backlog"]["has_doc"], got["backlog"]["total"]), (True, 0))
        with mock.patch.object(self.status, "read_backlog", side_effect=PermissionError("no")):      # whatever the read raises
            self.assertIsNone(self.status.panel_lists(self.cwd, view, {}))
        with mock.patch.object(self.status, "_root", lambda cwd, now: None):                              # no artifact root: no lists
            self.assertIsNone(self.status.panel_lists(self.cwd, view, {}))
        # A status page that is not the generated one has no items (the popup has no list screen for it either).
        hand = self.page("2026-11-03_hand", "# 손으로 쓴 글\n\n## 하는 중\n- 하나\n")
        self.assertEqual(self.status.panel_lists(self.cwd, hand, {})["status"]["items"], [])

    def test_a_change_of_the_windows_campaign_folder_reads_the_backlog_again_and_its_order_stays_the_dates(self):
        # (11-26, panel B: the order is the person's, the same for every folder; 12-03: the unranked one follows, and a document with no topic
        # shows its jobs through the host as well.)
        self.backlog(RANKED)
        mine, other = self.page("2026-11-02_some-campaign"), self.page("2026-10-01_other-campaign")
        first = self.status.panel_lists(self.cwd, mine, {}, now=time.time())
        have = {"status": first["status"]["sign"], "backlog": first["backlog"]["sign"]}
        self.assertEqual([i["text"] for i in first["backlog"]["items"]], ["일 둘", "일 하나", "다른 일", "정해지지 않은 일"])
        # The same backlog.md, the window in another campaign's folder: not "same" (the sign names the folder), and (11-26) the order is the person's.
        second = self.status.panel_lists(self.cwd, other, have, now=time.time())
        self.assertNotEqual(second["backlog"], {"same": True})
        self.assertEqual([i["text"] for i in second["backlog"]["items"]], ["일 둘", "일 하나", "다른 일", "정해지지 않은 일"])
        self.assertNotEqual(second["backlog"]["sign"], first["backlog"]["sign"])
        # (the sign is still one opaque text; the same folder again is "same")
        self.assertIsInstance(second["backlog"]["sign"], str)
        again = {"status": second["status"]["sign"], "backlog": second["backlog"]["sign"]}
        self.assertEqual(self.status.panel_lists(self.cwd, other, again, now=time.time())["backlog"], {"same": True})
        # The host holds what the backend answered: asked with the old signs after the window moved, it holds the new order.
        answers = [{"ok": True, "status": {"word": "STATUS", "has_doc": True, "path": v["path"], "title": "STATUS", "watch": []},
                    "lists": lists} for v, lists in ((mine, first), (other, second))]
        with tempfile.TemporaryDirectory(prefix="rlj") as folder:
            path = Path(folder) / "answers.json"
            path.write_text(json.dumps(answers, ensure_ascii=False), encoding="utf-8")
            result = subprocess.run([NODE, "-e", HOST + r"""
const answers=JSON.parse(fs.readFileSync(process.argv[2],'utf8')),asked=[];
const ctx={process,path,JSON,Set,Array,Number,String,Math,Promise,panelModel:{},table:null,selection:1,lastWatch:[],listed:k=>k==='STATUS'||k==='BACKLOG',
  readAction:(extra)=>{asked.push(JSON.parse(JSON.stringify(extra)));return Promise.resolve(answers.shift());},observeFiles:()=>false,queueProjection:()=>{},queueDisplay:()=>{},askTable:()=>{}};
vm.createContext(ctx);
vm.runInContext(cut('let statusValue=null,','// At a projection:')+'\nthis.api={askStatus,backlogDoc,ownFolder};',ctx);
const settle=()=>new Promise(r=>setTimeout(r,10)),texts=()=>ctx.api.backlogDoc().items.map(i=>i.text);
(async()=>{
  ctx.askStatus();await settle();
  same([ctx.api.ownFolder(),texts()],['2026-11-02_some-campaign',['일 둘','일 하나','다른 일','정해지지 않은 일']]);
  ctx.askStatus();await settle();
  assert(asked[1].have.backlog);
  same([ctx.api.ownFolder(),texts()],['2026-10-01_other-campaign',['일 둘','일 하나','다른 일','정해지지 않은 일']]);
})().catch(e=>{console.error(e);process.exit(1);});
""", str(SHELL), str(path)], capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_a_signed_document_is_read_again_where_it_was_made_again_in_a_tick_the_clock_cannot_tell_apart(self):
        path = self.backlog("## a\n- x\n")
        stat = os.stat(path)
        first = self.status._sign(str(path))
        # Same size, the same modification time put back: the inode (a rename over the file) and the change time still tell.
        other = Path(str(path) + ".new")
        other.write_text("## a\n- y\n", encoding="utf-8")
        os.utime(other, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        os.replace(other, path)
        self.assertEqual(os.stat(path).st_size, stat.st_size)
        self.assertEqual(os.stat(path).st_mtime_ns, stat.st_mtime_ns)
        self.assertNotEqual(self.status._sign(str(path)), first)
        # In place, size and modification time put back: the change time moves.
        signed = self.status._sign(str(path))
        path.write_text("## a\n- z\n", encoding="utf-8")
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        self.assertNotEqual(self.status._sign(str(path)), signed)
        self.assertIsNone(self.status._sign(str(self.root / "none.md")))

    def test_a_panel_item_of_a_folded_group_is_a_line_of_the_popup_once_its_group_is_open(self):
        sorted_backlog = RANKED.replace("- 다른 일\n", "- 다른 일\n  kind: fix\n")        # one FIX item: the board's first group (FIX) stands open, TBD is folded
        self.backlog(sorted_backlog)
        items, _total = self.status.panel_backlog_items(self.status.parse_backlog(sorted_backlog.splitlines()), "", first=2)       # (the panel's keys are of the document the popup reads)
        pressed = items[0]["key"]                    # the first the person ranked, a TBD item: a folded group of the board
        with tempfile.TemporaryDirectory(prefix="rlj") as folder:
            path = Path(folder) / "answer.json"
            path.write_text(json.dumps(self.popup("list"), ensure_ascii=False), encoding="utf-8")
            out = subprocess.run([NODE, "-e", r"""
const fs=require('node:fs'),path=require('node:path');
const list=require(path.join(process.argv[1],'status-list.cjs')),board=require(path.join(process.argv[1],'backlog-board.cjs'));
const b=board.fromAnswer(JSON.parse(fs.readFileSync(process.argv[2],'utf8'))),key=process.argv[3];
// (11-26) the board opened standing on the pressed item opens that item's group (`prepare`); without it the item is not on the screen
const bare={sel:key,fold:new Set(),items:new Set()},bs0=board.newState();
const closed=list.layout(board.entries(b,bs0),bare).fellBack;
const t={sel:key,fold:new Set(),items:new Set()},bs=board.newState();board.prepare(b,bs,t);
const v=list.layout(board.entries(b,bs),t);
console.log(JSON.stringify({closed,open:v.fellBack,stands:v.sel===key,folded:[...t.fold]}));
""", str(SHELL), str(path), pressed], capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(json.loads(out.stdout), {"closed": True, "open": False, "stands": True, "folded": ["kind:=tbd"]})

    def test_the_status_read_carries_the_lists_and_asks_the_signs_back(self):
        value = {"word": "STATUS", "has_doc": True, "path": self.page()["path"], "title": "STATUS x", "slot": "", "watch": []}
        self.backlog()
        with mock.patch.object(self.status, "read", lambda cwd, routes=(), now=None: value):
            first = self.shell._panel_status({}, {"cwd": self.cwd, "routes": []})
            self.assertEqual((first["ok"], first["status"]), (True, value))
            self.assertEqual(first["lists"]["backlog"]["total"], 4)
            have = {"status": first["lists"]["status"]["sign"], "backlog": first["lists"]["backlog"]["sign"], "junk": 5}
            second = self.shell._panel_status({}, {"cwd": self.cwd, "routes": [], "have": have})
            self.assertEqual(second["lists"], {"status": {"same": True}, "backlog": {"same": True}})
            # No artifact root: no value and no lists.
        with mock.patch.object(self.status, "read", lambda cwd, routes=(), now=None: None):
            self.assertEqual(self.shell._panel_status({}, {"cwd": self.cwd, "routes": []}), {"ok": True, "status": None, "lists": None})

    def popup(self, part, own="2026-11-02_some-campaign", width=80, kind="backlog", open="", indent=0):
        binding = {"harness": "claude", "sid": "00000000-0000-4000-8000-000000000001"}
        return self.shell._status_popup(binding, {"cwd": self.cwd, "routes": [], "status": {}, "part": part, "own": own, "open": open, "indent": indent},
                                        width, 256, False, kind)

    def test_the_backlog_popup_is_the_status_screens_own_parts_over_the_document(self):
        self.backlog()
        answer = self.popup("list")
        self.assertEqual((answer["ok"], answer["kind"], answer["part"], answer["rows"], answer["has_doc"]), (True, "backlog", "list", [], True))
        self.assertTrue(answer["title"].startswith("BACKLOG"))
        self.assertNotIn("list", answer)
        # (11-26, scheme A) the answer is the board: the head and one short row per item, newest first; a document with no `kind:` line is all TBD
        board = answer["board"]
        # (a date of another year carries its year)
        stamp = "11-21 11:02" if time.localtime().tm_year == 2026 else "2026-11-21 11:02"
        self.assertEqual((board["title"], board["updated"], board["total"], board["sent"], board["cut"]), ("시험용 백로그", "updated " + stamp, 4, 4, False))
        self.assertEqual(board["counts"], {"fix": 0, "task": 0, "note": 0, "tbd": 4, "discuss": 0, "ready": 0, "waiting": 0})
        self.assertEqual(board["campaigns"], ["2026-11-02_some-campaign", "2026-10-01_other-campaign", "Unassigned"])
        self.assertEqual([row[1:] for row in board["items"]], [["", "2026-11-20", "", "", "일 하나", 0], ["", "", "", "", "일 둘", 0],
                                                                ["", "", "", "", "다른 일", 1], ["", "", "", "", "정해지지 않은 일", 2]])
        self.assertTrue(all(row[0].startswith("i:") for row in board["items"]))
        self.assertEqual(sorted(board["styles"]), sorted(self.status.BOARD_STYLES))
        self.assertTrue(all(0 <= at < len(answer["styles"]) for at in board["styles"].values()))
        # The answer carries titles only: an item's lines are asked for when it is opened.
        self.assertNotIn("맥락 하나", json.dumps(answer, ensure_ascii=False))
        # The lines come with the item's own ask: its date, kind, area and state, its campaign, then its own lines (`indent` cells in).
        key = board["items"][0][0]
        got = self.popup("detail", open=key)
        self.assertEqual((got["ok"], got["part"], got["open"]), (True, "detail", key))
        self.assertEqual(["".join(run[0] for run in row) for row in got["rows"]],
                         ["2026-11-20 · TBD · No area · —", "campaign 2026-11-02_some-campaign", "source 어딘가", "note 맥락 하나"])
        last = board["items"][-1][0]
        self.assertEqual(["".join(run[0] for run in row) for row in self.popup("detail", open=last)["rows"]], ["— · TBD · No area · —", "campaign Unassigned"])
        for bad in ("", "g:abc", "i:nothere", "x" * 80):
            self.assertFalse(self.popup("detail", open=bad)["ok"], bad)
        self.assertEqual(self.popup("detail", open=key, kind="status", own=""), {"ok": False, "reason": "invalid-status"})
        # Whichever this window's campaign is: the same rows.
        self.assertEqual(self.popup("list", own="")["board"]["items"], board["items"])
        # The document read whole is the other answer; the Fleet part is not the backlog's.
        whole = self.popup("doc")
        self.assertNotIn("list", whole)
        self.assertTrue(any("2026-11-02_some-campaign" in "".join(run[0] for run in row) for row in whole["rows"]))
        self.assertEqual(self.popup("fleet"), {"ok": False, "reason": "invalid-status"})
        # An older document is said to be old.
        os.utime(self.root / "backlog.md", (time.time() - 5 * 86400,) * 2)
        self.assertIn("old document", self.popup("list")["board"]["updated"])
        self.assertTrue(self.popup("list")["board"]["old"])

    def test_the_backlog_popup_without_a_document_says_so_in_one_line(self):
        for part in ("list", "doc"):
            answer = self.popup(part)
            self.assertEqual((answer["ok"], answer["has_doc"], answer["title"]), (True, False, "BACKLOG"))
            self.assertNotIn("list", answer)
            self.assertEqual(["".join(run[0] for run in row) for row in answer["rows"]], ["No backlog document yet."])
        (self.root / "backlog.md").mkdir()
        self.assertEqual(self.popup("list")["has_doc"], False)

    def test_an_item_opens_to_its_indented_lines_in_the_status_lists_own_code_and_a_press_stands_on_it(self):
        self.backlog()
        answer = self.popup("list")
        detail = self.popup("detail", open=answer["board"]["items"][0][0], indent=4)
        with tempfile.TemporaryDirectory(prefix="rlj") as folder:
            path, more = Path(folder) / "answer.json", Path(folder) / "detail.json"
            path.write_text(json.dumps(answer, ensure_ascii=False), encoding="utf-8")
            more.write_text(json.dumps(detail, ensure_ascii=False), encoding="utf-8")
            out = subprocess.run([NODE, "-e", r"""
const fs=require('node:fs'),path=require('node:path');
const list=require(path.join(process.argv[1],'status-list.cjs')),board=require(path.join(process.argv[1],'backlog-board.cjs'));
const b=board.fromAnswer(JSON.parse(fs.readFileSync(process.argv[2],'utf8'))),text=r=>r.map(p=>p.text).join('');
const detail=list.rowsOf(JSON.parse(fs.readFileSync(process.argv[3],'utf8')));
const st={sel:'',fold:new Set(),items:new Set(),more:{}},bs=board.newState();board.prepare(b,bs,st);
const entries=board.entries(b,bs,{width:60});
const lines=()=>list.layout(entries,st,{width:60}).rows.map(text);
const first=lines(),item=list.layout(entries,st).marks.find(m=>m.key.startsWith('i:')&&m.text);
// (every item opens: its sort stands on its first line)
const out={item_can_open:!!item,item_lazy:item.lazy};
out.pressed=list.press(st,list.layout(entries,st),item.key);
// until the lines come one dim `⠏` stands under the row; then they do
out.waiting=lines().slice(lines().findIndex(l=>l.startsWith('▶ '))+1)[0];
st.more[item.key]=detail;
const opened=lines();out.more=opened.length-first.length;out.shown=opened.filter(l=>/TBD ·|campaign |source |note /.test(l));
const v=list.layout(entries,st,{width:60});out.tinted=v.rows.slice(v.at,v.at+v.span).every(r=>r.some(p=>p.tint));out.span=v.span;
out.hits=list.hits(v).filter(h=>h.action[1]===item.key).length;
out.press_again=list.press(st,list.layout(entries,st),item.key);out.closed=lines().length===first.length;
// A press from the panel stands on the item (the popup is opened with its key as the chosen line).
const sel={sel:item.key,fold:new Set(st.fold),items:new Set()};out.stands=list.layout(entries,sel).sel===item.key&&!list.layout(entries,sel).fellBack;
const gone={sel:'i:nothere',fold:new Set(),items:new Set()};out.fell=list.layout(entries,gone).fellBack;
console.log(JSON.stringify(out));
""", str(SHELL), str(path), str(more)], capture_output=True, text=True, timeout=120)
        self.assertEqual(out.returncode, 0, out.stderr)
        got = json.loads(out.stdout)
        self.assertEqual(got, {"item_can_open": True, "item_lazy": True, "pressed": "item", "waiting": "    ⠏", "more": 4,
                               "shown": ["    2026-11-20 · TBD · No area · —", "    campaign 2026-11-02_some-campaign", "    source 어딘가", "    note 맥락 하나"],
                               "tinted": True, "span": 5, "hits": 5,
                               "press_again": "item", "closed": True, "stands": True, "fell": True})

    # -- the entrance's counting rule, and a backlog far longer than the first one -------------------------------------------

    def test_a_task_is_counted_by_the_entrances_rule_and_the_updated_line_by_its_own(self):
        def items(body):
            return [(g["name"], [i["text"] for i in g["items"]]) for g in self.status.parse_backlog(body.splitlines())["groups"]]
        self.assertEqual(items("- 머리말 앞\n## A\n- 하나\n"), [("A", ["하나"])])                                     # a `- ` before the first `##` is none
        self.assertEqual(items("## A\n* 별\n+ 더하기\n1. 번호\n2) 번호\n- 하나\n  - 하위\n    - 더 하위\n"), [("A", ["하나"])])    # only `- `; no sub-bullet
        # A fence closes on the same character and the same or a longer length: a short one inside a longer one, and a wrong character, close nothing.
        self.assertEqual(items("## A\n````\n```\n- 안\n```\n- 아직 안\n````\n- 밖\n"), [("A", ["밖"])])
        self.assertEqual(items("## A\n~~~\n```\n- 안\n~~~~\n- 밖\n"), [("A", ["밖"])])
        self.assertEqual(items("## A\n- 앞\n```\n- 닫히지 않음\n## B\n- 끝까지\n"), [("A", ["앞"])])                 # never closed: to the end
        self.assertEqual(items("## A\n```python\n- 안\n```\n- 밖\n"), [("A", ["밖"])])
        self.assertEqual(items("```\n## 울타리 안 머리말\n```\n## A\n- 하나\n"), [("A", ["하나"])])
        self.assertEqual(items("## A\n- 하나\n# 다른 제목\n- 둘\n### 더 깊은\n- 셋\n"), [("A", ["하나", "둘", "셋"])])        # only `##` heads a group
        # The `갱신` line: before the first `##` only, and a real date and time only.
        def stamp(body):
            return self.status.parse_backlog(body.splitlines())["updated"]
        self.assertEqual(stamp("# T\n갱신 2026-11-21 11:02\n## A\n- 일\n"), (2026, 11, 21, 11, 2))
        self.assertIsNone(stamp("# T\n## A\n갱신 2026-11-21 11:02\n- 일\n"))                                            # after the first `##`
        self.assertIsNone(stamp("갱신 2026-13-45 99:99\n## A\n"))
        self.assertIsNone(stamp("갱신 2026-02-30 10:00\n## A\n"))
        self.assertIsNone(stamp("updated 2026-11-21 11:02\n## A\n"))                                                   # the status page's looser word is not this document's
        self.assertIsNone(stamp("```\n갱신 2026-11-21 11:02\n```\n## A\n"))
        self.assertEqual(stamp("갱신 2026-11-21 11:02\n갱신 2026-11-22 12:00\n## A\n"), (2026, 11, 21, 11, 2))          # the first one
        # The panel and the popup count the same.
        # (11-26, panel B: the panel's items are the ranked ones; a ranked line in a fence is no item.)
        body = "# T\n- 앞\n## A\n- 하나\n  priority: 2\n* 둘\n```\n- 셋\n  priority: 1\n```\n- 넷\n  priority: 1\n"
        self.backlog(body)
        got = self.status.panel_lists(self.cwd, self.page(), {})["backlog"]
        self.assertEqual((got["total"], [i["text"] for i in got["items"]]), (2, ["넷", "하나"]))
        board = self.popup("list", own="A")["board"]
        self.assertEqual((board["counts"]["tbd"], board["total"], [row[5] for row in board["items"]]), (2, 2, ["하나", "넷"]))

    # What the artifact entrance (`utilities/artifact_entrance.py` `_backlog`, `core/ARTIFACT_META.md`'s rule) counts and reads for the same
    # texts: (name, text, its count, its `갱신` as `YYYY-MM-DD HH:MM` or ''). The expectations are written out from running its function on these texts (and the
    # test below runs the entrance's own function on them too); the panel's reading (`parse_backlog`), the popup's list and the `갱신` boundary must give the same
    # count and the same date.
    ENTRANCE = [
        ('before_first_heading', '- 앞\n## A\n- 하나\n', 1, ''),
        ('no_heading_at_all', '# T\n- a\n- b\n', 0, ''),
        # (the entrance's rule since #1803: a heading is `##` after at most three spaces)
        ('indented_heading', '# T\n - x\n  ## A\n- 앞이라 세지 않는다\n## B\n- 하나\n', 2, ''),
        ('only_indented_heading', '  ## A\n- 앞\n', 1, ''),
        ('heading_three_spaces', '   ## A\n- 하나\n', 1, ''),
        ('heading_four_spaces_is_none', '    ## A\n- 앞\n## B\n- 하나\n', 1, ''),
        ('heading_tab_before_is_none', '\t## A\n- 앞\n## B\n- 하나\n', 1, ''),
        ('heading_indented_alone', '  ##\n- 하나\n', 1, ''),
        ('heading_indented_tab_after', ' ##\tA\n- 하나\n', 1, ''),
        ('heading_indented_three_hashes_is_none', '  ### A\n- 앞\n## B\n- 하나\n', 1, ''),
        ('heading_indented_without_space_is_none', ' ##A\n- 앞\n## B\n- 하나\n', 1, ''),
        ('updated_after_an_indented_heading', '# T\n  ## A\n갱신 2026-11-21 11:02\n- 일\n', 1, ''),
        ('updated_before_an_indented_heading', '갱신 2026-11-21 11:02\n  ## A\n- 일\n', 1, '2026-11-21 11:02'),
        ('indented_heading_in_fence', '```\n  ## 안\n```\n- 앞\n## A\n- 하나\n', 1, ''),
        ('heading_without_space', '##A\n- 하나\n## B\n- 둘\n', 1, ''),
        ('heading_alone', '##\n- 하나\n', 1, ''),
        ('heading_tab', '##\tA\n- 하나\n', 1, ''),
        ('deeper_headings_are_none', '### A\n- 앞\n## B\n- 하나\n### C\n- 둘\n#### D\n- 셋\n', 3, ''),
        ('star_plus_number_tab', '## A\n* 별\n+ 더하기\n1. 번호\n2) 번호\n-\t탭\n- 하나\n-하나\n', 1, ''),
        ('indented_and_sub_bullets', '## A\n- 하나\n  - 하위\n    - 더 하위\n  note: x\n\t- 탭 하위\n- 둘\n', 2, ''),
        ('short_fence_in_longer', '## A\n````\n```\n- 안\n```\n- 아직 안\n````\n- 밖\n', 1, ''),
        ('other_char_fence_in_fence', '## A\n~~~\n```\n- 안\n~~~~\n- 밖\n', 1, ''),
        ('unclosed_fence', '## A\n- 앞\n```\n- 안\n## B\n- 끝까지\n', 1, ''),
        ('fence_with_info', '## A\n```python\n- 안\n```\n- 밖\n', 1, ''),
        ('fence_with_backtick_in_info', '## A\n``` a`b\n- 안\n```\n- 밖\n', 1, ''),
        ('fence_closer_with_text', '## A\n```\n- 안\n``` text\n- 아직 안\n```\n- 밖\n', 1, ''),
        ('fence_closer_with_blanks', '## A\n```\n- 안\n```   \n- 밖\n', 1, ''),
        ('fence_indented_three_four', '## A\n   ```\n- 안\n   ```\n    ```\n- 밖\n', 1, ''),
        ('heading_in_fence', '```\n## 안\n```\n- 앞\n## A\n- 하나\n', 1, ''),
        ('rule_looking_line', '## A\n- - -\n- 하나\n', 2, ''),
        ('html_comment', '## A\n<!--\n- 주석 안\n- 또\n-->\n- 밖\n', 3, ''),
        ('empty_bullet', '## A\n- \n- 하나\n-\n', 2, ''),
        ('two_groups_same_heading', '## A\n- 1\n## A\n- 2\n- 3\n', 3, ''),
        ('updated_ok', '# T\n갱신 2026-11-21 11:02\n## A\n- 일\n', 1, '2026-11-21 11:02'),
        ('updated_wrong_date', '갱신 2026-13-45 99:99\n## A\n- 일\n', 1, ''),
        ('updated_feb30', '갱신 2026-02-30 10:00\n## A\n', 0, ''),
        ('updated_no_time', '갱신 2026-11-21\n## A\n- 일\n', 1, ''),
        ('updated_colon', '갱신: 2026-11-21 11:02\n## A\n', 0, ''),
        ('updated_fullwidth', '갱신 ２０２６-１１-２１ １１:０２\n## A\n', 0, ''),
        ('updated_surrounded', '   갱신 2026-11-21 23:10   \n## A\n- 일\n', 1, '2026-11-21 23:10'),
        ('updated_tab_inside', '갱신\t2026-11-21 11:02\n## A\n', 0, ''),
        ('updated_two_blanks', '갱신  2026-11-21 11:02\n## A\n', 0, ''),
        ('updated_with_T', '갱신 2026-11-21T11:02\n## A\n', 0, ''),
        ('updated_seconds', '갱신 2026-11-21 11:02:30\n## A\n', 0, ''),
        ('updated_after_heading', '## A\n갱신 2026-11-21 11:02\n- 일\n', 1, ''),
        ('updated_in_fence', '```\n갱신 2026-11-21 11:02\n```\n## A\n', 0, ''),
        ('updated_first_bad_second_good', '갱신 2026-13-45 99:99\n갱신 2026-11-22 12:00\n## A\n', 0, '2026-11-22 12:00'),
        ('updated_first_good_second_good', '갱신 2026-11-21 11:02\n갱신 2026-11-22 12:00\n## A\n', 0, '2026-11-21 11:02'),
        ('updated_in_title_block', '# 제목\n\n갱신 2026-11-21 11:02\n\n## A\n- 일\n', 1, '2026-11-21 11:02'),
        ('updated_english_word', 'updated 2026-11-21 11:02\n## A\n', 0, ''),
        ('updated_after_bad_prose', '설명 글\n갱신 2026-11-21 11:02\n## A\n', 0, '2026-11-21 11:02'),
        ('empty', '', 0, ''),
        ('crlf', '## A\r\n- 하나\r\n- 둘\r\n', 2, ''),
        ('no_final_newline', '## A\n- 하나', 1, ''),
        ('other_line_breaks', '## A\n- 하나\u2028- 둘\x0c- 셋\n', 3, ''),
    ]

    def test_the_count_and_the_date_are_the_entrances_on_the_same_texts(self):
        import artifact_entrance
        for name, text, count, updated in self.ENTRANCE:
            self.backlog(text)
            seen = artifact_entrance._backlog(self.root)                            # the entrance itself, on the same text
            self.assertEqual((seen["items"], seen["updated"]), (count, updated), name)
            parsed = self.status.parse_backlog(text.splitlines())
            when = "%04d-%02d-%02d %02d:%02d" % parsed["updated"] if parsed["updated"] else ""
            self.assertEqual((self.status.backlog_total(parsed), when), (count, updated), name)
            self.backlog(text)                                                       # the file read the way the panel reads it, and the list the popup draws
            got = self.status.panel_lists(self.cwd, self.page(), {})["backlog"]
            self.assertEqual(got["total"], count, name)
            if parsed["groups"]:
                self.assertEqual(len(self.popup("list", own="")["board"]["items"]), count, name)
        # Around 64 KiB (the real backlog's size): the panel reads to 1 MiB and says `+` past that, so both sizes count the same 8191.
        # The entrance reads to the same 1 MiB (its limit is tested with the sort rule, session_shell_backlog_kinds_1122.test.py).
        def sized(n):
            body, k = "## A\n", 0
            while len((body + "- %05d\n" % (k + 1)).encode()) <= n:
                k += 1
                body += "- %05d\n" % k
            return body + "x" * (n - len(body.encode()))
        for size in (65536, 65537):
            text = sized(size)
            self.assertEqual(len(text.encode()), size)
            self.backlog(text)
            got = self.status.panel_lists(self.cwd, self.page(), {})["backlog"]
            self.assertEqual((got["total"], got["more"]), (8191, False), size)

    def long_backlog(self, items, note=300, groups=1, title="시험용 나중 일"):
        out, per = ["# 시험용 백로그", "갱신 2026-11-21 11:02", ""], max(1, items // groups)
        n = 0
        for g in range(groups):
            out.append("## 2026-11-02_some-campaign" if g == 0 else "## 2026-10-%02d_other-%d" % (g % 28 + 1, g))
            for _ in range(per if g < groups - 1 else items - n):
                n += 1
                out += ["- %s %d — 제목이 한 줄로 이어지는 시험용 글입니다" % (title, n), "  date: 2026-11-%02d" % (n % 28 + 1), "  source: 시험용 출처 %d" % n,
                        *(["  priority: %d" % n] if n <= 5 else []),       # (11-26, panel B: the first five ranked; 12-02: the panel has all five)
                        "  note: " + ("시험용 맥락이 길게 이어집니다 " * 40)[:note]]
            out.append("")
        return "\n".join(out) + "\n"

    def test_a_long_backlog_stands_as_a_list_of_titles_with_its_whole_count(self):
        for count, size_at_least in ((110, 40_000), (500, 200_000)):
            body = self.long_backlog(count)
            self.assertGreater(len(body.encode()), size_at_least)
            self.backlog(body)
            got = self.status.panel_lists(self.cwd, self.page(), {})["backlog"]
            self.assertEqual((got["total"], len(got["items"]), got["more"]), (count, 5, False))
            answer = self.popup("list")
            self.assertIn("board", answer, count)                                         # the board stands: not the document read whole
            self.assertLessEqual(len(json.dumps({"id": 0, **answer}, ensure_ascii=False).encode()), self.shell.BACKLOG_ANSWER_BYTES)
            titles = answer["board"]["items"]
            self.assertEqual((len(titles), answer["board"]["sent"], answer["board"]["total"]), (count, count, count))     # every title; no note in the answer
            self.assertNotIn("시험용 맥락이 길게", json.dumps(answer, ensure_ascii=False))

    def test_a_backlog_of_thousands_is_read_as_far_as_it_goes_and_says_there_is_more(self):
        # Titles alone pass the answer's size: the most that fit stand, then one line says how many more, and `full document ›` is there.
        self.backlog(self.long_backlog(4000, note=20))
        got = self.status.panel_lists(self.cwd, self.page(), {})["backlog"]
        self.assertEqual((got["total"], got["more"]), (4000, False))
        answer = self.popup("list")
        self.assertIn("board", answer)
        # (11-26) the board holds the newest that fit and says how many the document has: the host draws `showing the newest N of 4,000 · M more in backlog.md`
        drawn = answer["board"]["sent"]
        self.assertEqual((len(answer["board"]["items"]), answer["board"]["total"], answer["board"]["cut"]), (drawn, 4000, False))
        self.assertTrue(0 < drawn < 4000)
        dates = [row[2] for row in answer["board"]["items"]]
        self.assertEqual(dates, sorted(dates, reverse=True))                                # the newest stand
        self.assertLessEqual(len(json.dumps({"id": 0, **answer}, ensure_ascii=False).encode()), self.shell.BACKLOG_ANSWER_BYTES)
        self.assertLess(len(json.dumps({"id": 0, **answer}, ensure_ascii=False).encode()), 256 * 1024)       # what the host reads of an answer
        # Past what is read at all (a file longer than the read limit): what was read is counted and the panel says there is more (`+`).
        with mock.patch.object(self.status, "BACKLOG_READ_LIMIT", 100_000):
            self.backlog(self.long_backlog(2000, note=60))
            got = self.status.panel_lists(self.cwd, self.page(), {})["backlog"]
            self.assertTrue(got["more"] and 0 < got["total"] < 2000, got)
            self.assertTrue(got["has_doc"] and len(got["items"]) == 5)
            answer = self.popup("list")
            self.assertIn("board", answer)
            self.assertTrue(answer["board"]["cut"])                                       # the host draws `read N · more in backlog.md`
            self.assertEqual(answer["board"]["total"], got["total"])
            self.assertEqual(self.popup("doc")["has_doc"], True)

    def test_the_status_read_of_a_long_backlog_is_bounded(self):
        # A file of several MiB is read to the limit and no further.
        with mock.patch.object(self.status, "BACKLOG_READ_LIMIT", 50_000):
            self.backlog(self.long_backlog(3000, note=100))
            self.assertGreater((self.root / "backlog.md").stat().st_size, 500_000)
            lines, cut = self.status.read_backlog(str(self.root))
            self.assertTrue(cut)
            self.assertLessEqual(sum(len(line.encode()) + 1 for line in lines), 50_000)
            self.assertFalse(lines[-1].startswith("- 시험용 나중 일 3000"))

    # -- the review of #1793, the three it left -------------------------------------------------------------------------

    def test_a_list_dropped_for_its_size_leaves_no_stale_style_index(self):
        # A generated page with no bullet at all and so much text that the list and the document both pass the answer's limit: the list is dropped, and
        # the closing `…` row points at a style the answer has (it did not, once the styles the list added were dropped but their names were kept).
        body = STATUS_PAGE.split("## 하는 중")[0] + "## 하는 중\n" + "".join("note line %04d " % n + "z" * 60 + "\n" for n in range(780))
        view = self.page("2026-11-04_big", body)
        view = {**view, "title": "STATUS fixture", "word": "STATUS", "slot": "", "watch": [], "age": "", "campaign": "fixture"}
        os.utime(view["path"], (1_800_000_000, 1_800_000_000))
        binding = {"harness": "claude", "sid": "00000000-0000-4000-8000-000000000001"}
        answers = {}
        for part in ("list", "doc"):
            with mock.patch.object(self.status, "held", return_value=view), mock.patch.object(self.shell, "_popup_view_model", side_effect=AssertionError("Fleet")):
                answers[part] = self.shell._status_popup(binding, {"cwd": self.cwd, "routes": [], "status": {}, "part": part}, 100, 256, False)
        first = answers["list"]
        self.assertNotIn("list", first)                                                       # the list passed the limit: the document's screen
        for answer in answers.values():
            used = {run[1] for row in answer["rows"] for run in row}
            self.assertTrue(used and max(used) < len(answer["styles"]), (used, len(answer["styles"])))
        self.assertEqual({k: v for k, v in first.items() if k != "part"}, {k: v for k, v in answers["doc"].items() if k != "part"})
        self.assertEqual(first["styles"][first["rows"][-1][0][1]].get("dim"), True)           # the closing `…` is dim

    def test_the_documents_rows_are_made_only_where_the_list_is_dropped(self):
        view = {**self.page(), "word": "STATUS", "title": "STATUS x", "slot": "", "watch": [], "age": "", "campaign": "x"}
        with mock.patch.object(self.status, "_doc_rows_of", side_effect=AssertionError("rows were made for a list that stands")):
            rows, listing = self.status.popup_doc(view, 80, time.time(), want_list=True)
            self.assertTrue(callable(rows) and listing)
        binding = {"harness": "claude", "sid": "00000000-0000-4000-8000-000000000001"}
        with mock.patch.object(self.status, "held", return_value=view), mock.patch.object(self.status, "_doc_rows_of", side_effect=AssertionError("made")):
            self.assertIn("list", self.shell._status_popup(binding, {"cwd": self.cwd, "routes": [], "status": {}, "part": "list"}, 80, 256, False))
        # The full document asks without a list and gets its rows as before; a dropped list makes them once.
        rows, listing = self.status.popup_doc(view, 80, time.time())
        self.assertEqual((type(rows), listing), (list, None))
        calls = []
        real = self.status._doc_rows_of
        with mock.patch.object(self.status, "_doc_rows_of", lambda *a: calls.append(1) or real(*a)), \
                mock.patch.object(self.shell, "POPUP_ANSWER_BYTES", 300), mock.patch.object(self.status, "held", return_value=view):
            answer = self.shell._status_popup(binding, {"cwd": self.cwd, "routes": [], "status": {}, "part": "list"}, 80, 256, False)
        self.assertEqual((len(calls), "list" in answer, bool(answer["rows"])), (1, False, True))


HOST = r"""
const fs=require('node:fs'),vm=require('node:vm'),path=require('node:path'),assert=require('node:assert/strict');
const root=process.argv[1];
const src=fs.readFileSync(path.join(root,'host.cjs'),'utf8');
const cut=(from,to)=>{const a=src.indexOf(from),b=src.indexOf(to,a);if(a<0||b<0)throw new Error('marker '+from);return src.slice(a,b);};
const statusList=require(path.join(root,'status-list.cjs'));
const same=(a,b)=>assert.equal(JSON.stringify(a),JSON.stringify(b));   // (objects made inside a vm context are not the main context's)
"""


@unittest.skipUnless(NODE, "needs node")
class HostTest(unittest.TestCase):
    def node(self, body):
        result = subprocess.run([NODE, "-e", HOST + body, str(SHELL)], capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def test_the_status_read_brings_the_two_lists_and_a_document_that_did_not_change_keeps_its_own(self):
        self.node(r"""(async()=>{
const asked=[];let answers=[];
const ctx={process,path,JSON,Set,Array,Number,String,Math,Promise,panelModel:{},table:null,selection:1,lastWatch:[],listed:k=>k==='STATUS'||k==='BACKLOG',
  readAction:(extra,op)=>{asked.push(JSON.parse(JSON.stringify(extra)));return Promise.resolve(answers.shift());},
  observeFiles:()=>false,queueProjection:()=>{},queueDisplay:()=>{},askTable:()=>{ctx.tableAsked=(ctx.tableAsked||0)+1;}};
vm.createContext(ctx);
vm.runInContext(cut('let statusValue=null,','// At a projection:')+'\nthis.api={askStatus,statusDoc,backlogDoc,ownFolder,get lists(){return panelLists;}};',ctx);
const api=ctx.api,settle=()=>new Promise(r=>setTimeout(r,10));
const item=(text,key,mark='')=>({text,key,mark});
const value={word:'STATUS',has_doc:true,path:'/x/2026-11-02_camp/campaign.md',title:'STATUS camp',watch:[]};
// No value yet: neither part.
assert.equal(api.statusDoc(),null);assert.equal(api.backlogDoc(),null);
answers=[{ok:true,status:value,lists:{status:{sign:'S1',items:[item('가','i:1','!'),item('나','i:2'),item('다','i:3'),item('라','i:4')],total:6},
  backlog:{sign:'B1',has_doc:true,items:[item('백','i:b')],total:9}}}];
ctx.askStatus();await settle();
same(asked[0].have,{});                                 // nothing held yet: nothing to send back
let s=api.statusDoc(),b=api.backlogDoc();
same([s.word,s.has_doc,s.items.length,s.total,s.items[0]],['STATUS',true,3,6,{mark:'!',text:'가',key:'i:1'}]);   // three at most
same([b.word,b.has_doc,b.items.length,b.total],['BACKLOG',true,1,9]);
assert.equal(api.ownFolder(),'2026-11-02_camp');
// The next read sends the signs back; "same" keeps what is held, a new sign replaces it.
answers=[{ok:true,status:value,lists:{status:{same:true},backlog:{same:true}}}];ctx.askStatus();await settle();
same(asked[1].have,{status:'S1',backlog:'B1'});
same([api.statusDoc().total,api.backlogDoc().total],[6,9]);
answers=[{ok:true,status:value,lists:{status:{same:true},backlog:{sign:'B2',has_doc:false,items:[],total:0}}}];ctx.askStatus();await settle();
same([api.statusDoc().total,api.backlogDoc().has_doc,api.backlogDoc().items.length],[6,false,0]);
// A read that failed keeps the lists; a value of no artifact root clears them.
answers=[{ok:false}];ctx.askStatus();await settle();assert.equal(api.statusDoc().total,6);
answers=[{ok:true,status:null,lists:null}];ctx.askStatus();await settle();
assert.equal(api.statusDoc(),null);assert.equal(api.backlogDoc(),null);
// A strange answer is cut to what the panel can use: not an array, a total smaller than the items, a total that is no number, items without text.
answers=[{ok:true,status:value,lists:{status:{sign:'S3',items:'x',total:'many'},backlog:{sign:'B3',has_doc:true,items:[item('a','k'),{text:5},null,item('b','k2')],total:1}}}];
ctx.askStatus();await settle();
same([api.statusDoc().items.length,api.statusDoc().total],[0,0]);
same([api.backlogDoc().items.map(i=>i.text),api.backlogDoc().total],[['a','b'],2]);
// The panel model got both values with the read (the drawing reads from it, nothing else).
assert(ctx.panelModel.status_doc&&ctx.panelModel.backlog_doc);
})().catch(e=>{console.error(e);process.exit(1);});
""")

    def test_an_item_with_lines_under_it_asks_for_them_once_when_it_is_opened(self):
        self.node(r"""(async()=>{
const asked=[];let answer={ok:true,part:'detail',open:'i:x',styles:[{}],rows:[[['    note',0,8]]]};
const ctx={Set,Array,Number,String,Math,Promise,statusList,selection:1,table:null,statusRoutes:()=>[],statusHeld:()=>({}),ownFolder:()=>'2026-11-02_camp',
  POPUP_KIND:{BACKLOG:'backlog'},process,queueDisplay:()=>{},tableParts:r=>statusList.rowsOf(r),
  panelView:{},readAction:(extra)=>{asked.push(JSON.parse(JSON.stringify(extra)));return Promise.resolve(answer);}};
vm.createContext(ctx);
vm.runInContext(cut('function askDetail(t,key){','// PgUp/PgDn on the list screen')+'\nthis.askDetail=askDetail;',ctx);
const entry=(key,lazy)=>({rows:[[{text:'  '},{text:key}]],key,...(lazy?{lazy:true}:{})});
const settle=()=>new Promise(r=>setTimeout(r,10));
const t={kind:'BACKLOG',width:100,listing:[entry('i:x',true),entry('i:y',false)],items:new Set(['i:x','i:y']),more:{},moreAsking:new Set()};
ctx.table=t;
ctx.askDetail(t,'i:y');ctx.askDetail(t,'i:nothere');assert.equal(asked.length,0);              // an item with no lines under it, or none at all: no ask
ctx.askDetail(t,'i:x');ctx.askDetail(t,'i:x');assert.equal(asked.length,1);                      // one ask at a time
await settle();
const a=asked[0];assert.deepEqual([a.kind,a.part,a.open,a.own,a.columns],['backlog','detail','i:x','2026-11-02_camp',96]);
assert.equal(t.more['i:x'].map(r=>r.map(p=>p.text).join('')).join('|'),'    note');
ctx.askDetail(t,'i:x');assert.equal(asked.length,1);                                              // kept: not asked again
// Closed: not asked. An answer that cannot be read leaves nothing under the item; an answer for a list that was read again is dropped.
const u={kind:'BACKLOG',width:100,listing:[entry('i:x',true)],items:new Set(),more:{},moreAsking:new Set()};ctx.table=u;
ctx.askDetail(u,'i:x');assert.equal(asked.length,1);
u.items.add('i:x');answer={ok:false};ctx.askDetail(u,'i:x');await settle();assert.equal(JSON.stringify(u.more['i:x']),'[]');
const w={kind:'BACKLOG',width:100,listing:[entry('i:x',true)],items:new Set(['i:x']),more:{},moreAsking:new Set()};ctx.table=w;
answer={ok:true,part:'detail',styles:[{}],rows:[[['late',0,4]]]};ctx.askDetail(w,'i:x');w.listing=[entry('i:x',true)];await settle();assert.equal(w.more['i:x'],undefined);
})().catch(e=>{console.error(e);process.exit(1);});
""")

    def test_page_keys_move_the_chosen_line_a_screen_on_and_stay_inside_the_list(self):
        self.node(r"""
const entries=[{rows:[[{text:'head'}]]},...Array.from({length:110},(_,i)=>({rows:[[{text:'  '},{text:'item '+i}]],key:'i:g:'+String(i).padStart(3,'0')})),{rows:[[{text:'  '},{text:'full'}]],key:'full'}];
const ctx={Set,Array,Number,String,Math,statusList,queueDisplay:()=>{}};vm.createContext(ctx);
vm.runInContext(cut('function moveLines(t,delta){','// The document read whole')+'\nthis.moveLines=moveLines;',ctx);
const t={listing:entries,sel:'',fold:new Set(),items:new Set(),reveal:false};
const at=()=>statusList.layout(entries,t).sel;
ctx.moveLines(t,20);assert.equal(at(),'i:g:020');assert.equal(t.reveal,true);                  // the first line stood on is item 0: a screen of 20 on
ctx.moveLines(t,20);assert.equal(at(),'i:g:040');
ctx.moveLines(t,-20);assert.equal(at(),'i:g:020');
for(let i=0;i<10;i++)ctx.moveLines(t,20);assert.equal(at(),'full');                          // the end stays
for(let i=0;i<10;i++)ctx.moveLines(t,-20);assert.equal(at(),'i:g:000');                       // and the top
// An opened item takes its rows: the screen is counted in rows, so the line lands where it should.
const more=[{rows:[[{text:'  '},{text:'a'}]],key:'i:a',more:[[{text:'x'}],[{text:'y'}]]},{rows:[[{text:'  '},{text:'b'}]],key:'i:b'},{rows:[[{text:'  '},{text:'c'}]],key:'i:c'}];
const u={listing:more,sel:'i:a',fold:new Set(),items:new Set(['i:a']),reveal:false};ctx.moveLines(u,4);assert.equal(statusList.layout(more,u).sel,'i:c');ctx.moveLines(u,-1);assert.equal(statusList.layout(more,u).sel,'i:b');
""")

    def test_a_press_on_an_item_opens_the_popup_standing_on_it_and_the_backlog_is_a_listed_kind(self):
        self.node(r"""
const calls=[];
const ctx={Set,Array,Number,String,Math,epoch:0,empty:false,actionLines:[],resetTableInput:()=>{},heldStop:()=>{},block:{focused:false,leave:()=>{},enter:()=>{}},
  table:null,statusPopup:null,statusGeneration:3,cols:100,expanded:false,routePopup:null,cellWidth:t=>[...t].length,panelModel:{},
  panelView:{popupWidth:()=>96},tableKind:()=>'table',queueDisplay:()=>calls.push('display'),askTable:()=>calls.push('askTable'),
  blockAction:()=>{},rankedRoutes:()=>[],routeFirst:()=>null,listed:k=>k==='STATUS'||k==='BACKLOG'};
vm.createContext(ctx);
vm.runInContext(cut('function openPopup(name,open','// What a routes popup shows before')+'\nthis.openPopup=openPopup;',ctx);
ctx.openPopup('STATUS','i:abc:def');
assert.equal(ctx.table.kind,'STATUS');assert.equal(ctx.table.sel,'i:abc:def');assert.equal(ctx.table.listing,null);assert(calls.includes('askTable'));
// (with no item pressed the popup stands on its first line, as before)
ctx.openPopup('STATUS','');assert.equal(ctx.table.sel,'');
calls.length=0;ctx.openPopup('BACKLOG','i:1:2');
assert.equal(ctx.table.kind,'BACKLOG');assert.equal(ctx.table.sel,'i:1:2');assert(ctx.table.fold instanceof Set&&ctx.table.items instanceof Set);assert(calls.includes('askTable'));
// (11-26) the board's state starts empty with each opening; the group of a pressed item opens when the board's answer comes (`backlogBoard.prepare`)
same([ctx.table.board,ctx.table.boardState,[...ctx.table.fold]],[null,null,[]]);
ctx.openPopup('STATUS','i:g1:abc');same([...ctx.table.fold],[]);assert(!('board' in ctx.table));
// What a panel press names parses to that: `popup:STATUS:i:a:b` is the section STATUS and the key `i:a:b`.
const [,name,...rest]='popup:BACKLOG:i:a:b'.split(':');same([name,rest.join(':')],['BACKLOG','i:a:b']);
// The sections the host walks, and the popup kind the backend is asked for.
const sections=src.match(/const SECTIONS=\[([^\]]*)\]/)[1],kinds=src.match(/const POPUP_KIND=\{([^}]*)\}/)[1];
assert.equal(sections,"'STATUS','BOARD','BACKLOG','NOW','SAID','QUESTIONS','ROUTE','SHELL','SCHEDULED','MESSAGES','MEM'");assert(kinds.includes("BACKLOG:'backlog'"));   // (12-08: BOARD after STATUS, SHELL after ROUTE; 12-14: SCHEDULED after SHELL)
""")


def text_of(row):
    return "".join(part for part, _key in row)


if __name__ == "__main__":
    unittest.main()
