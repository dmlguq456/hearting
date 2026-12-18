"""11-20 (REPO and SESSION groups, the MEM popup): the panel shows no box and no list of the status document itself; its two groups; MESSAGES and MEM go down first.
(11-26 panel B: the REPO group is one row, the SESSION head a plain rule, a message one row; the assertions below follow that.)
(11-21: the REPO group ends in a STATUS part and a BACKLOG part, each a head and its first three items: `session_shell_repo_lists_1121.test.py`; the `STATUS ›` button
on the REPO row is gone, the bottom layout's first row ends in the two buttons.)

The person (11-20, on the installed box): "현황은 미리보기 없이 버튼만 만들자.. 팝업으로 띄워서 사용자가 직관적으로 목록을 볼 수 있게 하는 UI 작업에 집중해". Earlier the same
night: "REPO에 엮어서 구분을 하나 더 두는게 맞을듯" (`REPO ────` / `SESSION ────`) and "MESSAGE, MEM은 좀 더 세로길이 따라서 과감하게 표시 줄을 줄여버려 1~2줄 수준으로".

1. The panel draws no box and no preview of the status document: a value that carries the old lists (`groups`) draws none of them. With a document or without one the
   drawing is the same, letter for letter, and only the head word's brightness differs (dim without a document).
2. Beside the native area the panel has two groups. REPO: its row (the group's head, `REPO hearting · wt 12 ────`, no button; 11-22: GIT, PEERS, STATUS, BACKLOG and MODEL, CTX, TITLE, NOW stand one cell in), GIT, PEERS, then the STATUS and BACKLOG heads. SESSION: its head
   `SESSION ────` stands where the empty row between the two groups' metadata stood (it goes with that row), then MODEL, CTX, TITLE, NOW, QUESTIONS, the route box, MESSAGES, MEM.
3. Short of rows MESSAGES (three at most) and MEM (one row a record) are the first to go down, before the route box or the question give a row. The MEM popup
   (`memoryBody`) reads each record whole in the MESSAGES popup's own frame.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SHELL = ROOT / "utilities/session-shell"
NODE = shutil.which("node")

HEAD = r"""
const assert=require('node:assert/strict'),path=require('node:path');
const view=require(path.join(process.argv[1],'panel-view.cjs'));
const cells=s=>[...s].reduce((n,c)=>n+(/[ᄀ-ᅟ⺀-꓏가-힣豈-﫿︰-﹏＀-｠￠-￦\u{1f300}-\u{1faff}]/u.test(c)?2:1),0);
const str=r=>r.map(x=>x.text).join('');
const styles={dim:{dim:true},loc_repo:{foreground:253},lvl_g:{foreground:150},lvl_y:{foreground:186},lvl_r:{foreground:217,bold:true},
  g_blocked:{foreground:217},g_spin:{foreground:230},hb_claude:{foreground:116}};
const t=(text,key='dim')=>({text,...(styles[key]||{dim:key==='dim'})});
const MSGS=[1,2,3,4,5].map(n=>({way:n%2?'←':'→',who:'[7'+n+']',harness:'claude',when:'09:0'+n,kind:'report',text:'시험용 메시지 '+n,body:'시험용 메시지 '+n,delivery:null}));
const MEMS=[1,2,3].map(n=>({kind:'decision',age:n+'m',text:'시험용 기억 '+n,tier:'durable',scope:'project',body:n===1?'시험용 본문 하나가 한 줄을 넘어 이어지는 긴 글이어서 팝업에서만 끝까지 읽힌다 BODY_END':''}));
const route=i=>({id:'rt-'+i,title:'시험용 작업 '+i,kind:'working',state:'working',shape:'one-shot-owner',kind_word:'code',elapsed:(10+i)+'m',tool:'Edit',role:'owner',
  paint:{glyph:t('⠏','g_spin'),harness:t('claude','hb_claude'),model_text:t('Opus 5.5','hb_claude'),effort:t('xhigh','dim'),ctx:t('52%','lvl_g'),gauge5:[t('━━━','lvl_g'),t('──'),t(' '),t('52%','lvl_g')]}});
const G=(kind,name,short,items,count)=>({kind,name,short,items,count:count??items.length});
const GROUPS=[G('running','하는 중','하는 중',['시험용 작업 가','시험용 작업 나','시험용 작업 다']),G('waiting','기다리는 것','기다림',['시험용 질문 둘','시험용 정하기']),
  G('done','최근에 끝난 것','끝난 일',['시험용 끝남 하나','시험용 끝남 둘','시험용 끝남 셋','시험용 끝남 넷']),G('next','나중에 할 것','예정',['시험용 예정 하나','시험용 예정 둘','시험용 예정 셋'])];
const doc=groups=>({word:'STATUS',has_doc:true,...(groups?{groups}:{})});
function model(o={}){
  return {styles,colors:256,tag:'[e9]',repo_side:[t('hearting','loc_repo')],worktrees:[t('wt 12')],repo:[t('hearting','loc_repo')],git_side:[t('branch'),t(' ✓','lvl_g')],git:[t('branch')],
    selected:[t('Opus 5.5','hb_claude'),t(' xhigh')],context_side:[t('━━━━','lvl_g'),t('────'),t(' 41%')],context:[t('ctx 41%','lvl_g')],quota:[t('5h ','dim'),t('23%','lvl_g')],
    session_title:'시험용 세션',now:'시험용 NOW',route_label:o.routes?'route '+o.routes:'route 2 ⠏2',route_count:o.routes??2,route_total:o.routes??2,routes:[1,2,3].slice(0,o.routes??2).map(route),
    messages:MSGS.slice(-(o.messages??5)),memory_items:MEMS.slice(0,o.mem??3),status_doc:o.status,
    ...(o.peers?{peers:{groups:[{steward:{tag:'e9',key:'hb_claude',me:true},members:[{tag:'d4',key:'hb_codex'}]}]}}:{})};
}
// (11-28: each waiting question one row, `◑ 답 대기 · <its first line>`; no choices row.)
const brief=()=>({count:1,answerable:true,label:'QUESTIONS',waits:[{word:'답 대기',answerable:true,open:'S4:t@r',line:[t('시험용 질문?','loc_repo')]}]});
const draw=(o={})=>view.render({width:o.width??44,height:o.height??60,side:o.side??true,tab:o.tab,model:model(o),state:'working',harness:'claude',frame:1000,since:990,
  brief:o.question?brief:undefined,sent:()=>[],cellWidth:cells,configuration:{side_width:o.width??44,rule_motion:'off',theme:'terminal',position:'right'}});
const lines=v=>v.rows.map(str);
const inside=v=>lines(v).map(l=>l.slice(2,-2));
const headAt=(rows,re)=>rows.findIndex(l=>re.test(l));
const count=(v,re)=>inside(v).filter(l=>re.test(l)).length;
"""


@unittest.skipUnless(NODE, "needs node")
class PanelGroupsTest(unittest.TestCase):
    def node(self, body):
        result = subprocess.run([NODE, "-e", HEAD + body, str(SHELL)], capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def test_the_panel_draws_no_box_and_no_preview_of_the_status_with_a_document_or_without_one(self):
        self.node(r"""
const both=(status,backlog)=>({status,backlog});
// 12-01 (the tabs): the STATUS head is the records tab's. No box, no old list, whatever the backend's value carries: a value with lists (`groups`, an older or a newer backend), a document with none, no document, no value at all.
for(const status of [undefined,doc(),doc(GROUPS),doc([]),{word:'STATUS',has_doc:false},{word:'STATUS',has_doc:false,groups:GROUPS}]){
  for(const side of [true,false]){
    const v=draw({status,side,width:side?44:100,height:side?60:14,peers:true,tab:'records'}),ls=lines(v);
    assert(!ls.some(l=>/╭─ STATUS|하는 중|기다리는 것|⠋ 시험용 작업 가/.test(l)),JSON.stringify(status)+'\n'+ls.join('\n'));
    const presses=v.hits.filter(h=>h.action==='popup:STATUS');
    if(status&&status.word){assert.equal(presses.length,1,JSON.stringify(status));assert(side?/^\s*STATUS(?: \+\d+)? *$/.test(inside(v)[presses[0].row]):/STATUS(?: \+\d+)? +│$/.test(ls[1]),ls.join('\n'));}
    else assert.equal(presses.length,0,JSON.stringify(status));
  }
}
// 11-26 (panel B): the REPO row is one row, `REPO   hearting (branch ✓)  wt 12`, with no button.
{const ls=lines(draw({status:doc(GROUPS),height:60,tab:'records'}));assert(/^│  REPO   hearting \(branch ✓\)  wt 12 +│$/.test(ls[1]),ls[1]);assert(!draw({status:doc(GROUPS),height:60,tab:'records'}).hits.some(h=>h.row===1));}
// The head's word: the section head's title role with a document, plain dim without one; `›` dim in both.
{const row=v=>{const at=inside(v).findIndex(l=>/^\s*STATUS/.test(l));return v.rows[at];};
 const a=draw({status:doc(GROUPS),height:60,tab:'records'}),b=draw({status:{word:'STATUS',has_doc:false},height:60,tab:'records'});
 const wa=row(a).find(p=>p.role==='button'),wb=row(b).find(p=>p.role==='button');
 assert(wa&&wa.text.includes('STATUS')&&wa.dim!==true);assert(wb&&wb.dim===true&&wb.background!==undefined);assert(!row(a).some(p=>p.text==='›')&&!row(b).some(p=>p.text==='›'));}
// With a document and without one the drawing is the same letter for letter, rows and presses, and the cells differ in the head word's look only (side and bottom panels).
const strip=v=>JSON.stringify(v.rows.map(r=>r.map(p=>p.role==='button'?{text:String(p.text).trim()}:p.text==='STATUS'?{text:p.text}:p)));
let n=0;
for(const [side,widths,heights] of [[true,[59,44,36,32],[60,34,24,16]],[false,[100,80,60],[14,8,6]]])
  for(const width of widths)for(const height of heights)for(const question of [false,true])for(const routes of [0,2])for(const peers of [false,true]){
    const o={side,width,height,question,routes,peers,messages:5,tab:'records'},a=draw({...o,status:doc(GROUPS)}),b=draw({...o,status:{word:'STATUS',has_doc:false}});
    assert.equal(lines(a).join('\n'),lines(b).join('\n'),JSON.stringify(o));assert.deepEqual(a.hits,b.hits,JSON.stringify(o)+' presses');
    assert.equal(strip(a),strip(b),JSON.stringify(o)+' cells');n++;}
assert(n>=200,String(n));
// The old lists the value carries change nothing at all: the drawing is the one of the value without them.
for(const side of [true,false]){const o={side,width:side?44:100,height:side?40:14,peers:true,tab:'records'},a=draw({...o,status:doc(GROUPS)}),b=draw({...o,status:doc()});
  assert.equal(JSON.stringify(a.rows),JSON.stringify(b.rows));assert.deepEqual(a.hits,b.hits);}
""")

    def test_the_repo_group_and_the_session_group_stand_in_their_order(self):
        self.node(r"""
const v=draw({status:doc(),question:true,peers:true,height:70,tab:'records'}),ls=inside(v),all=lines(v);
// 12-01 (the tabs): the STATUS head is the records tab's (no longer under REPO). 11-26 (panel B): the REPO group: its one row (repo, git words in parentheses, wt), no GIT row, then PEERS, then the SESSION rule (no word).
const g=headAt(ls,/^ GIT /),pe=headAt(ls,/^ PEERS /),st=headAt(ls,/^\s*STATUS(?: \d+)? *$/),se=headAt(ls,/^─+$/),mo=headAt(ls,/^ MODEL /);
assert(/^│  REPO   hearting \(branch ✓\)  wt 12 +│$/.test(all[1]),all[1]);
assert(g<0&&!ls.some(l=>/SESSION/.test(l)),ls.join('\n'));
assert(pe===2&&se===3&&mo===se+1,ls.join('\n'));   // (index 0 is the frame's top line, 1 the REPO row)
// The SESSION group: MODEL (11-27: the context reading at its right end, no CTX row), TITLE, NOW, the tab row, QUESTIONS, then the tab's own: the route box (work), MESSAGES (requests), STATUS and MEM (records).
const head=[/^ MODEL .* 41%$/,/^ TITLE /,/^ NOW /,/^ 작업( \d+)? │ 소통 │ 기록/,/^╭─ 1 QUESTIONS/];   // (12-02: `작업 2`, its routes)
const ordered=(x,tail)=>{const o=[...head,...tail].map(re=>headAt(x,re));return o.every((y,k)=>y>se&&(!k||y>o[k-1]))?'':o+'\n'+x.join('\n');};
assert.equal(ordered(ls,[/^\s*STATUS(?: \d+)? *$/,/^MEM\b/]),'');
assert.equal(ordered(inside(draw({status:doc(),question:true,peers:true,height:70,tab:'work'})),[/^╭─ 2 DISPATCH/]),'');   // (12-02, the work tab's boxes: the routes stand in a box per zone; the model gives no zone, so `dispatch`)
assert.equal(ordered(inside(draw({status:doc(),question:true,peers:true,height:70,tab:'requests'})),[/^MESSAGES/]),'');
assert(headAt(ls,/^ CTX /)<0&&headAt(ls,/^ TITLE /)===mo+1);
// Only the STATUS head opens the status popup; GIT, PEERS and the SESSION head open nothing.
assert.deepEqual(v.hits.filter(h=>h.action==='popup:STATUS').map(h=>h.row),[st]);
assert(!v.hits.some(h=>[1,pe,se].includes(h.row)&&h.action!=='fold'),JSON.stringify(v.hits));
// 11-26 (panel B): the SESSION head is a plain rule in the messages role (no word); the REPO row has no rule and its label is dim, not the title role.
const seRow=v.rows[se];assert(seRow.some(p=>/^─+$/.test(p.text)&&p.role==='messages')&&!seRow.some(p=>p.text==='SESSION'),JSON.stringify(seRow));
const repoLabel=v.rows[1].find(p=>p.text.trim()==='REPO');assert(repoLabel&&repoLabel.dim===true&&repoLabel.role!=='title'&&!repoLabel.bold,JSON.stringify(v.rows[1]));
// The bottom layout has no group heads (its first row carries the repository and the session together): first row with the buttons, GIT, PEERS, the title and NOW row, the route box.
{const w=draw({status:doc(GROUPS),side:false,width:100,height:20,peers:true}),ws=lines(w);
 const at=re=>ws.findIndex(l=>re.test(l));
 const [r0,gi,pe2,ti,ro]=[/^│ hearting .*STATUS(?: \+\d+)? +│$/,/^│ branch /,/^│ PEERS /,/^│ 시험용 세션 │ NOW/,/^│ ╭─ route /].map(at);
 assert(r0===1&&gi===2&&pe2===3&&ti===4&&ro===5,ws.join('\n'));
 assert(!ws.some(l=>/^│ (REPO|SESSION)/.test(l)),ws.join('\n'));
 assert.deepEqual(w.hits.filter(h=>h.action==='popup:STATUS').map(h=>h.row),[1]);}
// 12-01 (the tabs): REPO (one row), PEERS, the SESSION rule, then MODEL; the STATUS head (no document: dim) is the records tab's, under QUESTIONS.
{const ls=lines(draw({status:{word:'STATUS',has_doc:false},height:40,peers:true,tab:'records'}));
 assert(/^│  REPO /.test(ls[1])&&/^│  PEERS /.test(ls[2])&&/^│ ─+ │$/.test(ls[3])&&/^│  MODEL /.test(ls[4])&&ls.some(l=>/^│ +STATUS(?: \d+)? +│$/.test(l))&&!ls.some(l=>/ GIT /.test(l)),ls.join('\n'));}
""")

    def test_a_narrow_panel_and_the_session_head_that_folds(self):
        self.node(r"""
// 11-26 (panel B): narrower, the REPO row keeps its label first (`REPO` and one space, then the name).
for(const width of [32,28,20]){const v=draw({status:doc(),width,height:70}),ls=lines(v);
  // (fixes 1 and 2 of #1863: narrower the longer of the name and the branch is cut first, each down to one letter, the status whole: `REPO he… (b… ✓)`)
  assert((/^│  REPO +hearting/.test(ls[1])||width<=28&&/^│  REPO \S+… \((branch|\S+…) ✓\) │$/.test(ls[1]))&&ls.every(l=>cells(l)===width),width+'\n'+ls.join('\n'));}
// 11-26 (panel B): the SESSION head is a plain rule that costs no row of the old plan; short of rows it stands over MODEL's own row and goes once no spare row is left; the REPO row never goes.
const seen=[];
for(let h=70;h>=12;h--){const ls=lines(draw({status:doc(),height:h,peers:true}));
  seen.push([h,ls.some((l,k)=>/^│ ─+ │$/.test(l)&&/MODEL|Opus/.test(ls[k+1]||'')),/^│  REPO /.test(ls[1])]);}
assert(seen.every(r=>r[2]),JSON.stringify(seen));
assert(seen[0][1]===true&&seen.some(r=>r[1]===false),JSON.stringify(seen));
// The SESSION head is gone for every height shorter than the first one that lacks it, within the give-back rule (a height may take it back).
const firstGone=seen.find(r=>!r[1])[0];assert(firstGone>=14&&firstGone<=20,String(firstGone));
""")

    def test_messages_and_mem_go_down_first_before_the_route_box_or_the_question_give_a_row(self):
        self.node(r"""
// 12-01 (the tabs): MESSAGES (the requests tab) and MEM (the records tab) no longer share the rows under the route box (the work tab): they keep their rows to the
// shortest windows, the route box is the first to fold (the frame gives way as though the middle took 8 rows), and the question box never loses a row to them.
// 12-02 (the work tab's boxes): the routes stand in a box per zone (`N DIRECT`, `N DISPATCH`; one `N ROUTE` box at the tightest step): the rows from the first box's top to the last box's bottom line (that one not counted, as before).
const routeBox=v=>{const ls=inside(v),a=headAt(ls,/^╭─ \d+ (ROUTE|DIRECT|DISPATCH)/);if(a<0)return 0;
  let end=ls.findIndex((l,i)=>i>a&&/^╰/.test(l));while(/^╭─ \d+ (DIRECT|DISPATCH)/.test(ls[end+1]||''))end=ls.findIndex((l,i)=>i>end+1&&/^╰/.test(l));return end-a;};
const msgRows=v=>count(v,/^ [←→] /),memRows=v=>count(v,/^ [◆◇·] /);
const wk=h=>draw({status:doc(),height:h,question:true,tab:'work'}),rq=h=>draw({status:doc(),height:h,question:true,tab:'requests'}),rc=h=>draw({status:doc(),height:h,question:true,tab:'records'});
const full=[draw({status:doc(),height:120,tab:'work'}),draw({status:doc(),height:120,tab:'requests'}),draw({status:doc(),height:120,tab:'records'})];
const routeFull=routeBox(full[0]);
assert.deepEqual([routeFull,msgRows(full[1]),memRows(full[2])],[7,5,3]);   // the whole route box (12-02, the work tab's boxes: 8 → 7, the zone rule row is the box's own top line now), every message (five at most since 12-02), three records (one row each)
assert([msgRows(full[0]),memRows(full[0]),msgRows(full[2]),memRows(full[1]),routeBox(full[1]),routeBox(full[2])].every(n=>n===0),'each tab holds its own parts only');
const table=[];
for(let h=60;h>=12;h--){const w=wk(h),q=rq(h),r=rc(h);
  const row={h,route:routeBox(w),msg:msgRows(q),mem:memRows(r),q:Math.min(count(w,/QUESTIONS|시험용 질문\?/),count(q,/QUESTIONS|시험용 질문\?/),count(r,/QUESTIONS|시험용 질문\?/))};table.push(row);
  // The REPO row carries no press in any tab (the STATUS and BACKLOG buttons are gone).
  assert(![w,q,r].some(v=>v.hits.some(hit=>hit.row===1)),JSON.stringify(row));
  assert(row.q>=2,JSON.stringify(row));
}
// The route box is the first to fold (to its compact form at 18 rows; 12-02: the frame's three rows without a word give way to it first, so it stands
// whole down to 19, where it folded at 22 before; 12-02, the work tab's boxes: the box has no zone rule row, so it stands whole down to 18); MESSAGES and MEM hold their rows (five messages since 12-02, three records) well below that and
// give up rows only in the shortest windows.
const folded=table.findIndex(r=>r.route<routeFull);
assert(folded>0,JSON.stringify(table));
assert(table[folded-1].msg===5&&table[folded-1].mem===3,JSON.stringify(table));
// (12-02, the work tab's boxes: the compact form is at 17 rows, was 18, and its box is 3 rows, was 4: the rule row is gone)
const compact=table.find(r=>r.h===17);
assert.deepEqual([compact.route,compact.msg,compact.mem],[3,5,3],JSON.stringify(compact));
// MESSAGES and MEM stand at three rows, then two, then one in the shortest windows.
assert(table.some(r=>r.msg===2)&&table.some(r=>r.mem===2)&&table.some(r=>r.msg===1)&&table.some(r=>r.mem===1),JSON.stringify(table));
assert(table.every((r,i)=>!i||(r.msg<=table[i-1].msg&&r.mem<=table[i-1].mem)),'a shorter window never gives a section more rows');
// Their one-row forms: a message is its arrow, number and text; a record its mark, age, kind and headline (`…` where it goes on); `+N` counts the rest.
const sm=inside(draw({status:doc(),height:26,width:40,tab:'requests'})),sr=inside(draw({status:doc(),height:26,width:40,tab:'records'}));
assert(sm.some(l=>/^ [←→] \[7\d\] 시험용 메시지/.test(l))&&sr.some(l=>/^ ◆ \dm (decision )?시험용 기억/.test(l)),sm.join('\n')+'\n'+sr.join('\n'));
const few=inside(draw({status:doc(),height:13,width:40,question:true,tab:'requests'}));
assert(sm.some(l=>/^MESSAGES *$/.test(l))&&few.some(l=>/^MESSAGES \+\d+ *$/.test(l)),sm.join('\n')+'\n'+few.join('\n'));
""")

    def test_the_mem_popup_reads_each_record_whole_from_what_the_panel_holds(self):
        self.node(r"""
const items=[{kind:'decision',age:'10m',text:'제목 하나 '.repeat(8).trim(),tier:'durable',scope:'project',body:'본문 '.repeat(30).trim()},
 {kind:'lesson',age:'2h',text:'둘',tier:'working',scope:'global'},{kind:'fact',age:'1d',text:'머리글만으로 시작하는 기록이며 본문이 이어진다',tier:'',scope:'',body:'머리글만으로 시작하는 기록이며 본문이 이어진다 그리고 여기까지 읽힌다'},{text:'  '}];
const rows=view.memoryBody({model:{styles,memory_items:items},columns:40,cellWidth:cells}),ls=rows.map(str);
// Each record: its head (`◆ project · decision · 10m`: mark, scope, kind, age, dim), its headline whole, its body whole, a blank row between; no row wider than the popup.
assert.equal(ls[0],'◆ project · decision · 10m');assert(ls.slice(1,4).join(' ').replace(/\s+/g,' ').includes('제목 하나 제목 하나 제목 하나 제목 하나 제목 하나 제목 하나 제목 하나 제목 하나'),ls.join('\n'));
assert(ls.filter(l=>l.includes('본문')).length>=4&&ls.every(l=>cells(l)<=40),ls.join('\n'));
assert.deepEqual(rows.starts.length,3);assert.equal(ls[rows.starts[1]],'◇ global · lesson · 2h');assert.equal(ls[rows.starts[1]-1],'');
assert.equal(ls[rows.starts[2]],'· fact · 1d');
// A body that goes on from the headline is read once, whole (no headline row over it); the head is dim, the headline in the body color, the body dim.
assert.equal(ls.filter(l=>l.includes('머리글만으로')).length,1,ls.join('\n'));
assert(rows[0].every(p=>p.dim===true)&&rows[1].every(p=>p.dim!==true||!p.text.trim())&&rows[rows.starts[1]-1].length===0);
// Nothing the panel does not hold: a record with no text is none; no records, one dim dot; control characters become spaces.
assert.deepEqual(view.memoryBody({model:{styles,memory_items:[]},columns:40,cellWidth:cells}).map(str),['·']);
assert(!view.memoryBody({model:{styles,memory_items:[{text:'a\u001b[31mb',body:'c\u0007d',tier:'durable'}]},columns:40,cellWidth:cells}).map(str).join('').match(/[\u0000-\u001f]/));
""")

    def test_a_bottom_panel_keeps_its_order_with_a_document_or_without_one(self):
        self.node(r"""
// 100 x 12, three routes, five messages: the `messages` head and one message, the route box with its rows hidden counted, whatever the status value is.
for(const status of [undefined,{word:'STATUS',has_doc:false},doc([]),doc(GROUPS)]){
  const ws=lines(draw({status,side:false,width:100,height:12,routes:3,messages:5}));
  assert(ws.some(l=>/^│ messages \+4 ─+ +│$/.test(l))&&ws.some(l=>/^│ ← \[75\] /.test(l)),JSON.stringify(status)+'\n'+ws.join('\n'));
  assert(ws.some(l=>/^│ ╭─ route 3 /.test(l))&&ws.some(l=>/↓ 2 more ─╯ │$/.test(l)),ws.join('\n'));}
// Short of rows the route box (the job that runs now) stays and the button stays on the first row: 100 x 8..14, one route.
for(let h=8;h<=14;h++){
  const v=draw({status:doc(GROUPS),side:false,width:100,height:h,routes:1}),ws=lines(v);
  assert(ws.length===h&&ws.every(l=>cells(l)===100),h+'\n'+ws.join('\n'));
  assert(ws.some(l=>/^│ ╭─ route /.test(l))&&/STATUS(?: \+\d+)? +│$/.test(ws[1])&&v.hits.some(x=>x.row===1&&x.action==='popup:STATUS'),h+'\n'+ws.join('\n'));}
""")


if __name__ == "__main__":
    unittest.main()
