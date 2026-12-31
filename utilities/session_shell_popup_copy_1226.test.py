"""12-26: dragging over a popup's words copies them, and two presses copy the link under them whole.

The person: "팝업에서는 드래그 및 복사가 안되서 불편하네. 질문에 링크를 복사하고 싶어쓴ㄴ데". The shell reads the mouse while its panel
stands, so the outer terminal selects nothing in a popup; the native area got its own selection on 11-20 and a popup had none.

* a drag over a popup's words selects them without its frame, and the release writes them to the outer terminal's clipboard (OSC 52);
* a line the popup folded is one line again: a link cut at the edge whole, words folded at a space with that space, choices too;
* two presses take the link or path under them whole (without the sentence's marks or a Korean particle after it), else the word; three the line;
* a press on the popup's words acts when it is let go: a drag that starts on a choice or a route's row picks or opens nothing;
* `복사함` stands beside the `✕` a moment; the next input takes the selected cells back; the wheel, `✕`, a section's name and a press outside are as before.

Three layers: the text rules over rows the real backend folded; the host's own functions (cut from `host.cjs`) with the real question
editor and popup; the real host in a private PTY, whose outer terminal records OSC 52. `--frames` prints what the PTY run read.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
import importlib.util
import json
import subprocess
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SHELL = ROOT / "utilities/session-shell"
sys.path[:0] = [str(ROOT / "tools"), str(ROOT / "utilities")]
SHOW_FRAMES = False

LINK = "file:///Users/fixture/agent_delivery/goal-headers-real-1224/index.html?from=question&view=panel-54x52"
FIRST = "패널 「작업」 탭의 GOAL 머리글이 지어졌습니다. 설치하기 전에 실제 자료로 그린 화면을 봐 주세요."
QUESTION = FIRST + "\n\n맥북에서 보기: " + LINK + "\n\n이대로 낼까요?"
CHOICES = ["이대로 내기", "고칠 곳이 있음"]
DESCRIPTIONS = ["검토와 출판으로 넘깁니다. 넘긴 뒤에도 화면은 언제든 다시 고칠 수 있고 기록은 그대로 남으니 편하게 고르셔도 됩니다",
                "말씀해 주시면 고쳐 다시 보여 드립니다"]


def presented(columns):
    """One question as the projection sends it: its words folded by the real backend at the popup's width."""
    from fleet.session_block import question_presentations
    items = [{"id": "q1", "revision": "a" * 64, "answerable": True, "questions": [
        {"id": "ship", "question": QUESTION, "choices": CHOICES, "descriptions": DESCRIPTIONS, "recommended": 0, "free_text": True}]}]
    with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": "ko"}):
        question_presentations(items, columns)
    runs = lambda line: [{"text": text, "key": key, **({"role": rest[0]} if rest and isinstance(rest[0], str) else {})} for text, key, *rest in line]  # noqa: E731
    for question in items[0]["questions"]:
        question["display"] = {key: runs(value) if key in ("head", "brief_line") else [runs(line) for line in value]
                               for key, value in question["display"].items()}
    return items


HOST = r"""
const fs=require('node:fs'),vm=require('node:vm'),path=require('node:path'),assert=require('node:assert/strict');
const dir=process.argv.at(-1),items=JSON.parse(fs.readFileSync(0,'utf8')),src=fs.readFileSync(path.join(dir,'host.cjs'),'utf8');
const cut=(from,to)=>{const a=src.indexOf(from),b=src.indexOf(to,a+1);assert(a>=0&&b>a,from);return src.slice(a,b);};
const code=[cut('function popupNow(){',"// The table's rows as painted parts"),cut('let popupPressed=false;','// 11-20: a native that does not read the mouse')].join('\n');
const view=require(path.join(dir,'panel-view.cjs')),picking=require(path.join(dir,'selection.cjs')),create=require(path.join(dir,'block-input.cjs'));
const cellWidth=s=>[...String(s)].reduce((n,c)=>n+(c.codePointAt(0)>0x2e7f?2:1),0),text=row=>row.map(p=>String(p.text)).join('');
const cells=s=>{const out=[];for(const ch of s){out.push(ch);for(let i=1;i<cellWidth(ch);i++)out.push('');}return out;};
// The host's popup over the real question editor, or over a table of the given rows.
function host({cols=86,rows=30,table=null,colors=256}={}){
  const calls={emitted:[],opened:[],closed:0,routes:[],timers:[]};
  const block=create({changed(){},answer:async()=>({state:'submitted'}),action(){},cellWidth});
  block.update(items,'',{labels:{},styles:{}});if(!table){block.enter();block.choose(0);}
  const c={panelView:view,picking,cellWidth,cellAttr:p=>JSON.stringify([p.foreground,p.background,!!p.reverse]),Buffer,Date,setTimeout:(f,ms)=>(calls.timers.push([f,ms]),{unref(){}}),clearTimeout(){},
    cols,rows,expanded:true,height:()=>0,table,settings:null,block,actionLines:[],panelModel:{colors,styles:{lvl_g:{foreground:150}}},displayConfiguration:{},panelBackground:()=>'dark',panelGroundColor:()=>'',
    sections:()=>['QUESTIONS','ROUTE'],popupShown:()=>!!c.table||block.focused,label:(n,f)=>n==='popup_copied'?'복사함':f,boardOn:()=>false,boardNote:'',backlogBoard:{},statusListing:()=>false,basisHit:()=>[],
    tableKind:()=>'table',tableTitle:()=>[{text:'2 ROUTE'}],tableGuide:()=>['Esc 닫기'],tableRows:()=>c.table.rows,wrapGuide:list=>[list.join(' · ')],
    emit:s=>calls.emitted.push(s),queueDisplay(){},closePopup(){calls.closed++;c.table=null;if(block.focused)block.leave();},openPopup:n=>calls.opened.push(n),askTable(){},enterRow(){calls.routes.push('page');},
    popupLayer:null,relay:false,fleetView:null,epoch:0};
  vm.createContext(c);
  vm.runInContext(code+';this.api={popupNow,popupMouse,get pick(){return popPick;},input(){if(popPick&&!popPick.live)popPick=null;},set copied(v){copiedUntil=v;}};',c);
  const draw=()=>c.popupLayer=c.api.popupNow();
  const lines=()=>{const v=draw();return v.rows.map(text);};
  // Where a text stands on the screen (its first cell), on its nth row.
  const at=(needle,nth=0)=>{const v=draw();for(let y=0;y<v.rows.length;y++){const row=cells(text(v.rows[y])),joined=row.join(''),i=joined.indexOf(needle);
    if(i<0||nth-->0)continue;let x=0,n=0;while(n<i){n+=row[x].length;x++;}while(row[x]==='')x++;return {x:v.left+x,y:v.top+y};}throw Error('no '+needle+'\n'+v.rows.map(text).join('\n'));};
  const say=(code,p,release=false)=>{c.api.popupMouse(code,p.x+1,p.y+1,release);draw();};
  const down=p=>say(0,p),move=p=>say(32,p),up=p=>say(0,p,true),press=p=>{down(p);up(p);},drag=(a,b)=>{down(a);move(b);up(b);};
  const later=()=>{c.Date={now:()=>Date.now()+10000};};
  // The cells drawn in the selection's own look, by row.
  const lit=()=>draw().rows.map(row=>row.filter(p=>colors===256?p.background===253:p.reverse).map(p=>p.text).join('')).filter(Boolean);
  const copied=()=>calls.emitted.map(s=>Buffer.from(/^\x1b\]52;c;([A-Za-z0-9+/=]*)\x07$/.exec(s)[1],'base64').toString('utf8'));
  const chosen=()=>block.detail({budget:24,columns:82}).filter(r=>r.some(p=>p.role==='choice-mark')).map(r=>r.map(p=>p.text).join('').trim());
  return {c,api:c.api,calls,block,draw,lines,at,say,down,move,up,press,drag,later,lit,copied,chosen};
}
const plus=(p,x,y=0)=>({x:p.x+x,y:p.y+y});
"""


class PopupCopyTest(unittest.TestCase):
    maxDiff = None

    def node(self, script, items=None, prelude=HOST):
        result = subprocess.run(["node", "-e", prelude + "(async()=>{" + script + "})().catch(e=>{console.error(e);process.exit(1);});", str(SHELL)],
                                input=json.dumps(items or presented(78), ensure_ascii=False), capture_output=True, text=True, timeout=30)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        return result.stdout

    def test_a_link_is_taken_whole_without_what_the_sentence_put_after_it(self):
        self.node(r"""
const under=(line,word,cols=80)=>{const g=picking.grid([line],cols,cellWidth),x=cells(line).findIndex((_,i)=>cells(line).slice(i).join('').startsWith(word)),s=picking.linkAt(g,x,0);return s&&picking.joinedText(g,s);};
for(const [line,word,want] of [
  ['보기: https://example.invalid/a?b=c&d=e#f 입니다','example','https://example.invalid/a?b=c&d=e#f'],
  ['(https://example.invalid/a_(b)).','example','https://example.invalid/a_(b)'],
  ['파일은 /home/user/보고서_v2.html을 보세요','보고서','/home/user/보고서_v2.html'],
  ['~/agent_delivery/회의/LG전자_발표_v1.pptx 에 있고','LG','~/agent_delivery/회의/LG전자_발표_v1.pptx'],
  ['「utilities/session-shell/host.cjs:12」','host','utilities/session-shell/host.cjs:12'],
  ['https://example.invalid/abc에서','abc','https://example.invalid/abc'],
  ['route 1/2 이고 HEAD/main','2',null],['그냥 낱말','낱말',null],['a / b','/',null],
])assert.equal(under(line,word),want,line);
""")

    def test_a_line_the_popup_folded_is_one_line_again(self):
        # The rows as the real backend folds them, at every width the popup takes: the question's words read as they were asked.
        for columns in (36, 44, 52, 60, 78, 104, 128):
            items = presented(columns)
            display = items[0]["questions"][0]["display"]
            rows = ["".join(part["text"] for part in line) for line in display["body"]]
            out = self.node(r"""
const [rows,cols,source]=items.fold,g=picking.grid(rows,cols,cellWidth,[source]);
const all=picking.joinedText(g,{a:{x:0,y:0},b:{x:cols-1,y:rows.length-1}});assert.equal(all.trimEnd(),source);
// The link from its first cell, and from the last cell of its last row.
const first=rows.findIndex(r=>r.includes('file:')),x=cells(rows[first]).findIndex((_,i)=>cells(rows[first]).slice(i).join('').startsWith('file:'));
const last=rows.findIndex((r,y)=>y>=first&&!r.trim())-1;
for(const [at,y] of [[x,first],[cells(rows[last]).length-1,last]])assert.equal(picking.joinedText(g,picking.linkAt(g,at,y)),items.link);
""", {"fold": [rows, columns, QUESTION], "link": LINK})
            self.assertEqual(out, "")

    def test_rows_that_only_stand_under_each_other_stay_apart(self):
        self.node(r"""
const text=(rows,cols)=>{const g=picking.grid(rows,cols,cellWidth);return picking.joinedText(g,{a:{x:0,y:0},b:{x:cols-1,y:rows.length-1}});};
// A table's columns that end at the edge, and an address that ends before it.
assert.equal(text(['← [d2] ready 09:01','→ [a1] sent  09:02'],18),'← [d2] ready 09:01\n→ [a1] sent  09:02');
assert.equal(text(['https://e.invalid','next line'],20),'https://e.invalid\nnext line');
// An address cut at the edge, its next row set in under it.
assert.equal(text(['  https://e.invalid/','  a/b.html 끝'],20),'  https://e.invalid/a/b.html 끝');
""")

    def test_a_drag_copies_the_words_without_the_frame_and_the_release_says_so(self):
        self.node(r"""
const h=host();
const a=h.at('패널 「'),b=h.at('주세요.');h.down(a);h.move(plus(b,5));
assert.deepEqual(h.copied(),[],'nothing before the release');assert(h.lit().join('').includes('GOAL 머리글이'));assert(!h.lit().join('').includes('│'),'the frame is left out');
assert(!h.lines().join('\n').includes('복사함'));
h.up(plus(b,5));assert.equal(h.copied()[0],items[0].questions[0].question.split('\n')[0].slice(0,-1));
const top=h.lines().find(l=>l.includes('╭'));assert(/─ 복사함  ✕ ─╮/.test(top),top);
// Every row keeps its width, and the word goes away a moment later by itself.
const v=h.draw();assert(v.rows.every(r=>cellWidth(text(r))===v.width),v.rows.map(text).join('\n'));
assert.equal(h.calls.timers.length,1);h.later();assert(!h.lines().join('\n').includes('복사함'));
// The selected cells stay until the next input.
assert(h.lit().length>0);h.api.input();assert.deepEqual(h.lit(),[]);
// From the second cell of a wide character: it is taken whole. Out past the frame: the drag ends at the popup's words.
h.drag(plus(h.at('이대로 낼'),1),{x:0,y:0});assert(h.copied().at(-1).endsWith('\n이'),JSON.stringify(h.copied().at(-1)));assert.equal(h.calls.closed,0);
""")

    def test_two_presses_take_the_whole_link_and_three_the_line(self):
        self.node(r"""
const link=/file:\S+/.exec(items[0].questions[0].question)[0];
for(const word of ['agent_delivery','54x52']){
  const h=host(),p=h.at(word);h.press(p);assert.deepEqual(h.copied(),[],'one press copies nothing');h.press(p);
  assert.deepEqual(h.copied(),[link],word);assert(h.lit().length>=2,'both rows of it are lit');
}
{ const h=host(),p=h.at('이대로 낼까요');h.press(p);h.press(p);assert.deepEqual(h.copied(),['이대로']);h.press(p);assert.deepEqual(h.copied(),['이대로','이대로 낼까요?']); }
// Two presses far apart in time are two presses.
{ const h=host(),p=h.at('agent_delivery');h.press(p);h.later();h.press(p);assert.deepEqual(h.copied(),[]); }
""")

    def test_a_press_on_a_choice_acts_when_let_go_and_a_drag_from_it_picks_nothing(self):
        self.node(r"""
const h=host(),second=h.at('고칠 곳이');assert(h.chosen()[0].includes('이대로 내기'),h.chosen()[0]);
h.down(second);assert(h.chosen()[0].includes('이대로 내기'),'not on the press');h.up(second);assert(h.chosen()[0].includes('고칠 곳이'),h.chosen()[0]);
// A drag that starts on the other choice copies its words; the choice stays where it was.
const first=h.at('이대로 내기');h.drag(first,plus(first,10));assert.deepEqual(h.copied(),['이대로 내기']);assert(h.chosen()[0].includes('고칠 곳이'));
// A hand that slips one cell still presses, and copies nothing.
h.api.input();h.later();h.drag(first,plus(first,1));assert(h.chosen()[0].includes('이대로 내기'));assert.equal(h.copied().length,1);
// The words under a choice, folded with the number's cells before them, are one line again.
const from=h.at('검토와 출판'),to=h.at('됩니다');h.drag(from,plus(to,5));
assert.equal(h.copied().at(-1),items[0].questions[0].descriptions[0]);
// From the question's words over the thin line to a choice: the line is not among the words.
h.api.input();h.later();h.drag(h.at('이대로 낼'),plus(h.at('이대로 내기'),10));assert.equal(h.copied().at(-1).replace(/\n+/g,'\n'),'이대로 낼까요?\n▶ 1  이대로 내기');
// Two presses on a choice's words are two presses, not a copy.
h.api.input();const n=h.copied().length;h.press(second);h.press(second);assert.equal(h.copied().length,n);assert(h.chosen()[0].includes('고칠 곳이'));
""")

    def test_a_tables_row_opens_on_the_release_and_its_path_copies(self):
        self.node(r"""
const inner=view.popupWidth(86,'table')-4,row=t=>[{text:t}],long='/home/user/projects/fixture/.agent_reports/campaigns/2026-11-02_v4-open/units/unit/report.md';
const make=()=>host({table:{kind:'ROUTE',scroll:0,open:'',rows:[row('▶ 첫 route'),row('  '+long.slice(0,inner-2)),row('  '+long.slice(inner-2)+' 에 있음')],hits:[{row:0,left:0,right:inner-1,action:['route','rt-1']}]}});
{ const h=make(),p=h.at('첫 route');h.down(p);assert.equal(h.c.table.open,'');h.up(p);assert.equal(h.c.table.open,'rt-1'); }
{ const h=make(),p=h.at('첫 route');h.drag(p,plus(p,7));assert.equal(h.c.table.open,'');assert.deepEqual(h.copied(),['첫 route']); }
{ const h=make(),p=h.at('report.md');h.press(p);h.press(p);assert.deepEqual(h.copied(),[long]); }
// The row was let go after the popup went to something else: nothing opens, and the native hears nothing of it.
{ const h=make(),p=h.at('첫 route');h.down(p);h.c.table={kind:'ROUTE',scroll:0,open:'',rows:[row('▶ 다른 route')],hits:[]};h.draw();assert.equal(h.c.api.popupMouse(0,p.x+1,p.y+1,true),true);assert.equal(h.c.table.open,''); }
// The popup grew and moved while the row was held still: it is still a press, of that row, and nothing is copied. A drag then goes on.
for(const n of [1,2,5]){ const h=make(),p=h.at('첫 route'),top=h.c.popupLayer.frame.top;h.down(p);for(let i=0;i<n*2;i++)h.c.table.rows.push(row('더'));h.draw();assert(h.c.popupLayer.frame.top<top);
  h.up(p);assert.equal(h.c.table.open,'rt-1');assert.deepEqual(h.copied(),[]); }
// A row known by its number alone (the steward's list): let go where another row has come there, nothing is pressed.
for(const [add,want] of [[false,['steward',1]],[true,undefined]]){
  const h=host({table:{kind:'STEWARD',rows:[row('[ ] 하나'),row('[ ] 둘'),row('[ ] 셋')],scroll:0,hits:[0,1,2].map(i=>({row:i,left:0,right:20,action:['steward',i]}))}});
  h.c.stewardPress=(_t,at)=>h.calls.routes.push(['steward',at]);const p=h.at('둘');h.down(p);if(add)h.c.table.rows.unshift(row('[ ] 새'));h.draw();h.up(p);assert.deepEqual(h.calls.routes[0],want); }
// The release never came and the popup is gone: the next press is its own.
{ const h=make(),p=h.at('첫 route');h.down(p);h.c.table=null;h.c.popupLayer=null;assert.equal(h.c.api.popupMouse(0,p.x+1,p.y+1,false),false); }
{ const h=make(),p=h.at('첫 route');h.down(p);h.c.table=null;h.c.popupLayer=null;assert.equal(h.c.api.popupMouse(32,p.x+3,p.y+1,false),true);assert.equal(h.c.api.popupMouse(0,p.x+3,p.y+1,true),true);assert.deepEqual(h.copied(),[]); }
""")

    def test_the_wheel_the_close_mark_a_section_and_a_press_outside_are_as_before(self):
        self.node(r"""
{ const h=host();h.press(h.at('✕'));assert.equal(h.calls.closed,1); }
{ const h=host();h.down(h.at('✕'));assert.equal(h.calls.closed,1,'on the press'); }
{ const h=host();h.press(h.at('ROUTE'));assert.deepEqual(h.calls.opened,['ROUTE']); }
{ const h=host();h.draw();h.down({x:0,y:0});assert.equal(h.calls.closed,1);assert.equal(h.api.popupMouse(32,20,10,false),true);assert.equal(h.api.popupMouse(0,20,10,true),true); }
// The wheel under a drag lets the selection go and reads on; the release is nobody's.
{ const h=host(),p=h.at('패널 「');h.down(p);h.move(plus(p,8));h.say(65,p);assert.equal(h.api.pick,null);h.up(plus(p,8));assert.deepEqual(h.copied(),[]); }
// Where no hue is shown the selected cells are reversed.
{ const h=host({colors:0}),p=h.at('패널 「');h.drag(p,plus(p,3));assert.equal(h.lit()[0],'패널'); }
// (the chosen choice's row is reversed there already: its selected cells read plain)
{ const h=host({colors:0}),p=h.at('이대로 내기');h.drag(p,plus(p,5));assert(!h.lit().join('').includes('이대로 내기'));assert(h.lit().join('').includes(' 내기')); }
""")


PTY = r"""
// The real host: the question the person would have, one drag and the double presses over it, then a choice pressed.
fs.writeFileSync(require('node:path').join(require('node:path').dirname(process.env.LOOP_CONFIG),'questions.json'),JSON.stringify({[cfg.sid]:QUESTIONS}));
const osc=[];term.parser.registerOscHandler(52,d=>{osc.push(Buffer.from(d.slice(2),'base64').toString('utf8'));return true;});
const say=(code,p,end='M')=>child.write(`\x1b[<${code};${p.x+1};${p.y+1}${end}`);
const paint=async()=>{await flush();return Array.from({length:rows},(_,y)=>{const line=term.buffer.active.getLine(y);return Array.from({length:cols},(_,x)=>{const c=line.getCell(x);
  return [c.getChars(),c.getWidth(),c.isFgDefault()?-1:c.getFgColor(),c.isBgDefault()?-1:c.getBgColor(),c.isFgRGB()?1:0,c.isBgRGB()?1:0,c.isBold()?1:0,c.isDim()?1:0,c.isInverse()?1:0];});});};
const colors={};
const resize=async(c,r)=>{cols=c;rows=r;term.resize(c,r);child.resize(c,r);await sleep(600);};
(async()=>{try{
  await until(s=>has('READY_'+cfg.harness)(s)&&has('QUESTIONS')(s),'the panel with its question');
  await key('draft9',300);await key('\x1d',400);
  let s=await until(s=>!!box(s)&&popupHas('agent_delivery')(s),'the question popup');
  await key('1',300);      // (12-31: nothing is chosen as it opens)
  // A window the link does not fit in on one row: two presses on its second row.
  await resize(100,34);s=await until(s=>!!box(s)&&popupHas('54x52')(s)&&!s.some(l=>l.includes('file:')&&l.includes('54x52')),'the link on two rows');
  await sleep(400);frames.open=await screen();colors.open=await paint();
  let p=await at('54x52');say(0,p);say(0,p,'m');say(0,p);await sleep(150);frames.link=await screen();checks.before=osc.slice();say(0,p,'m');
  s=await until(popupHas('복사함'),'the word that it was copied');frames.copied=s;colors.copied=await paint();checks.link=osc.slice();
  await until(s=>!popupHas('복사함')(s),'that word gone by itself');
  await sleep(300);p=await at('GOAL');const q=await at('화면을');osc.length=0;say(0,p);await sleep(80);say(32,{x:p.x+6,y:p.y});await sleep(80);say(32,{x:q.x+5,y:q.y});await sleep(150);
  frames.drag=await screen();colors.drag=await paint();say(0,{x:q.x+5,y:q.y},'m');await sleep(200);checks.drag=osc.slice();
  await resize(160,40);await until(s=>s.some(l=>l.includes('file:')&&l.includes('54x52')),'the link on one row');await sleep(400);
  // A drag that begins on the second choice: copied, not chosen; then a press there chooses it.
  const marked=s=>box(s).rows.filter(l=>l.includes('▶')&&/[12] /.test(l)).at(-1)||'';
  p=await at('고칠 곳이');osc.length=0;checks.mark0=marked(await screen());say(0,p);await sleep(60);say(32,{x:p.x+13,y:p.y});await sleep(60);say(0,{x:p.x+13,y:p.y},'m');await sleep(250);
  checks.choice=osc.slice();checks.mark1=marked(await screen());
  await press(p.x,p.y,300);checks.mark2=marked(await screen());frames.chosen=await screen();
  await key('\x1b',300);await until(s=>!box(s),'closed');s=await screen();
  checks.draft=s.some(l=>l.includes('❯ draft9'));checks.native_mouse=raw.includes('NATIVE_ESC_');
  fs.writeFileSync(cfg.result,JSON.stringify({frames,checks,colors}));
}catch(error){console.error(error.stack);process.exitCode=1;}
finally{try{child.kill();}catch{}}
})();
"""


class PopupCopyPtyTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location("popup_copy_table_base", ROOT / "utilities/session_shell_table_popup_pty.test.py")
        base = importlib.util.module_from_spec(spec); sys.modules[spec.name] = base; spec.loader.exec_module(base)
        cls.run_shell = base.SessionShellTablePopupTest.run_shell
        base.SessionShellTablePopupTest.setUpClass.__func__(cls)
        question = [{"id": "S4:own", "revision": "a" * 64, "answerable": True, "questions": [
            {"id": "ship", "question": QUESTION, "choices": CHOICES, "descriptions": DESCRIPTIONS, "recommended": 0, "free_text": True}]}]
        cls.driver.write_text(base.DRIVER[:base.DRIVER.index("(async()=>{try{")].replace("const child=pty.spawn(", PTY[:PTY.index("const osc=")].replace(
            "QUESTIONS", json.dumps(question, ensure_ascii=False)) + "const child=pty.spawn(") + PTY[PTY.index("const osc="):])

    def check(self, harness):
        result = self.run_shell(harness); checks = result["checks"]
        if SHOW_FRAMES:
            print("FRAMES " + harness + " " + json.dumps(result, ensure_ascii=False), flush=True)
        self.assertEqual(checks["before"], [], "nothing is copied before the release")
        self.assertEqual(checks["link"], [LINK])
        self.assertEqual(checks["drag"], [FIRST[FIRST.index("GOAL"):FIRST.index("화면을") + 3]])
        self.assertEqual(checks["choice"], ["고칠 곳이 있음"])
        self.assertIn("이대로 내기", checks["mark0"]); self.assertIn("이대로 내기", checks["mark1"])
        self.assertIn("고칠 곳이", checks["mark2"])
        self.assertTrue(checks["draft"]); self.assertFalse(checks["native_mouse"])
        self.assertEqual(result["answers"], [])

    def test_claude(self):
        self.check("claude")

    def test_a_native_that_reads_the_mouse(self):
        self.check("codex")


if __name__ == "__main__":
    if "--frames" in sys.argv:
        sys.argv.remove("--frames"); SHOW_FRAMES = True
    unittest.main()
