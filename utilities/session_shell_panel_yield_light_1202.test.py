"""12-02 (the yield made light; the review of the work tab's boxes, its first follow-up): beside the native area the frame's three rows
without a word give way where any tab's middle stands larger with them, and to know it every draw drew the other two tabs, a blink's too.

1. the screen stands as before, byte for byte: with six sets of data (the review's four among them), widths 32 to 90, heights 14 to 60 and
   the three tabs, the whole view (the texts, the color parts, the presses) is the one the renderer before (this branch's base) draws, a first
   draw and the same screen drawn again on another beat alike; the forms without tabs too;
2. the same screen drawn again with only the beat changed asks no other tab: one draw (before: the first draw's three);
3. a change of anything that sets the rows asks again and stands as a first draw of it: a request more, a record going from one row to two,
   a row lower, another tab, a question coming; at sizes where the other tabs' answer flips with the change;
4. (12-23) one draw counts the rows of each state once: it had laid every section out again at each step that asked, 5 to 14 ms a draw.
"""
import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [
        sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"),
        "--direct-run", sys.executable, *sys.orig_argv[1:],
    ])

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RENDERER = ROOT / "utilities/session-shell/panel-view.cjs"
# The renderer right before the yield was made light: main with the work tab's boxes (#2170), every tab asking the other two at every draw.
BEFORE = "eecdab4db"
TABS = ("work", "requests", "records")

# The review's data builder (synthetic): routes in both zones, requests, messages, STATUS, BACKLOG, MEM, questions, RESOURCES.
SCRIPT = r"""
const fs=require('fs'),path=require('path'),Module=require('module'),crypto=require('crypto');
const given=JSON.parse(fs.readFileSync(process.argv[1],'utf8'));
// The renderer, every render() call (a tab asking another included) counted: the seam is the source's own signature.
globalThis.__calls=0;
function load(file){const src=fs.readFileSync(file,'utf8'),code=src.replace('},fromTab=false){','},fromTab=false){globalThis.__calls++;');
  if(code===src)throw new Error('no counting seam: the signature of render() changed');
  const m=new Module(file);m.filename=file;m.paths=Module._nodeModulePaths(path.dirname(file));m._compile(code,file);return m.exports;}
const pv=load(given.renderer);
const P=text=>({text});
const styles={dim:{dim:true},plain:{},loc_repo:{foreground:253},lvl_g:{foreground:150},lvl_y:{foreground:186},lvl_r:{foreground:217,bold:true},g_blocked:{foreground:217},g_idle:{foreground:250},g_work:{foreground:150},g_work_off:{foreground:108},zone_request:{foreground:80},zone_dispatch:{foreground:141}};
const paint=(h,m)=>({glyph:P('●'),harness:P(h),model_text:P(m),effort:P('high'),ctx:P('52%'),now:'comparing'});
const worker=(h,m)=>({kind:'working',role:'worker',stage:'execute',elapsed:'5m',paint:paint(h,m)});
const route=(i,c)=>({id:'rt-'+i,action:'popup:ROUTE:rt-'+i,title:'Route '+i+' title'+(c.longTitles?' that is long enough to wrap onto a second row in a narrow panel':''),
  shape:i%2?'one-shot-owner':'staged',kind:'working',state:'working',kind_word:'code',role:'owner',elapsed:'12m',intensity:'quick',paint:paint('claude','Opus'),
  workers_live:Array.from({length:(c.workers??0)&&i<2?c.workers:0},(_,k)=>worker(k%2?'codex':'claude',k%2?'GPT':'Sonnet')),
  stages:i%2?[{name:'execute',mark:'●',current:true}]:[{name:'plan',mark:'✓'},{name:'execute',mark:'●',current:true},{name:'test',mark:''}],
  ...(i<(c.direct??0)?{zone:'direct'}:{})});
const reqs=(nin,nout)=>[...Array.from({length:nin},(_,i)=>({id:'rq-i'+String(i).padStart(5,'0'),side:'in',state:'open',who:'[b2]',title:'ansI'+(i+1)+' please look at the merged tree',status:'open',age:'2m',kind:'request-in',paint:paint('codex','GPT')})),
  ...Array.from({length:nout},(_,i)=>({id:'rq-o'+String(i).padStart(5,'0'),side:'out',state:'open',who:'[c3]',title:'askO'+(i+1)+' compare the frames',status:'open',age:'5m',kind:'request-out',paint:paint('claude','Opus')}))];
const LONGM=['MsgA Review is ready: the records tab keeps its frame and the second rows fold first','MsgB Please check the tab row count and the press areas before the merge','MsgC Short of rows the second rows of the oldest messages give way first','MsgD The requests tab shows up to five messages and a long one on two rows','MsgE ok','MsgF short','MsgG 한글 메시지도 두 줄까지 보이는지 확인합니다 길게 길게 길게 쓴 문장','MsgH last one is long enough to need a second row in a narrow panel'];
const ALLLONGM=['MsgA Review is ready: the records tab keeps its frame and the second rows fold first','MsgB Please check the tab row count and the press areas before the merge','MsgC Short of rows the second rows of the oldest messages give way first','MsgD The requests tab shows up to five messages and a long one on two rows','MsgE every message here is long enough to take a second row in the panel','MsgF the sixth message is also long so that it needs two rows to read','MsgG 한글 메시지도 두 줄까지 보이는지 확인합니다 길게 길게 길게 쓴 문장','MsgH last one is long enough to need a second row in a narrow panel'];
const msgs=(n,kind)=>(kind==='alllong'?ALLLONGM:LONGM).slice(0,n).map((text,i)=>({way:i%2?'→':'←',who:'[b'+i+']',harness:'codex',when:'09:0'+i,kind:'notice',text,body:text,delivery:i%2?['delivered','dim']:null}));
const LONG=['MemA The panel tabs are work, requests and records, and switching them never moves the frame rows',
  'MemC In the records tab MEM and BACKLOG show five each and a long memory takes two rows to be read',
  'MemE Short of rows the second rows fold first, then the counts, and nothing shown before shows less'];
const TWO='MemB Every memory here is long so that it takes a second row in the records tab';
const ALLLONG=['MemA The panel tabs are work, requests and records, and switching them never moves the frame rows',TWO,'MemC In the records tab MEM and BACKLOG show five each and a long memory takes two rows to be read','MemD Mail and messengers are read only and nothing is ever sent from the panel','MemE Short of rows the second rows fold first, then the counts, and nothing shown before shows less','MemF PRs are written in English and end with the attribution line given'];
const memOf=(n,kind)=>{
  const base=kind==='alllong'?ALLLONG.map((t,i)=>[t,['decision','preference','correction'][i%3],(i+1)+'h'])
   :[[LONG[0],'decision','10m'],['MemB Short one','preference','1h'],[LONG[1],'decision','3h'],['MemD Mail is read only','correction','5h'],[LONG[2],'decision','1d'],['MemF PRs in English','preference','2d']];
  return base.slice(0,n).map(([text,kind,age],i)=>({text,kind,age,scope:i%2?'global':'project',tier:i===3?'working':'durable',group:i%2?'work':'guide'}));};
const ITEMS=['ItA Fit long titles','ItB Fold the strip','ItC Count the jobs','ItD Keep the frame','ItE Name the tabs','ItF Sixth item','ItG Seventh item','ItH Eighth item']
  .map((text,i)=>({key:'i:'+i,mark:'',text,kind:['fix','task','note','task'][i%4],state:['discuss','ready','waiting',''][i%4],date:'2026-11-'+String(20+i)}));
const STI=['StA Review the tabs','StB Merge the boxes','StC Measure the draws','StD Fold the strip','StE Fifth status'].map((text,i)=>({key:'s:'+i,mark:'',text,kind:'task',state:'ready',date:'2026-12-0'+(i+1)}));
const RES=[{host:[P('atlas')],brief:[[P('CPU 34%')],[P('MEM 61%')]]}];
function model(c){
  const nr=c.routes??4;
  return {styles,colors:256,tag:'[e9]',repo_side:[P('hearting')],repo:[P('hearting')],selected:[P('Opus high')],context_side:[P('52%')],
  session_title:'Records room',now:'Comparing the records tab',route_count:nr,route_total:nr,routes:Array.from({length:nr},(_,i)=>route(i,c)),
  ...(c.warn?{warning:'FAILED · check the review'}:{}),
  requests:reqs(c.rin??2,c.rout??0),messages:msgs(c.msgs??0,c.mkind),
  status_doc:{word:'STATUS',has_doc:true,total:5,items:STI.slice(0,c.stItems??0)},
  ...(c.en?{labels:{tab_work:'Work',tab_requests:'Talk',tab_records:'Records'}}:{}),
  backlog_doc:{word:'BACKLOG',has_doc:true,total:128,more:false,counts:{fix:20,task:90,note:10,tbd:8,topics:39,items:128},items:ITEMS.slice(0,c.items??8)},
  memory_items:memOf(c.mem??6,c.memkind),...(c.resources?{resources:RES}:{}),
  usage:['claude','codex','opencode'].map(harness=>({harness,parts:[P('7d 52%')]}))};}
const brief=n=>()=>n?{count:n,answerable:true,label:'QUESTIONS',waits:Array.from({length:n},(_,i)=>({word:'answer wait',answerable:true,open:'S4:'+i,line:[P('Which order '+i+'?')]}))}:null;
function args(c){
  const a={width:c.width,height:c.height,side:c.side??true,fill:true,harness:'claude',model:model(c),state:'working',frame:2,brief:brief(c.questions??0),
    background:'dark',configuration:{theme:'terminal',rule_motion:'off'},folded:c.folded??false};
  if(c.tab!==undefined)a.tab=c.tab;
  if(c.settings!==undefined)a.settings={index:c.settings,value:{...pv.defaults}};
  return a;}
// A change of what sets the rows: a request more, a record from one row to two, a row lower, the next tab, a question more.
const NEXT={work:'requests',requests:'records',records:'work'};
function changed(c,kind){
  if(kind==='request')return args({...c,rin:(c.rin??2)+1});
  if(kind==='lower')return args({...c,height:c.height-1});
  if(kind==='tab')return args({...c,tab:NEXT[c.tab]});
  if(kind==='question')return args({...c,questions:(c.questions??0)+1});
  const a=args(c);a.model.memory_items.find(m=>m.text.length<40).text=TWO;return a;}
// (12-07, panel supervision piece D) The head as it stood before the steward button: its `⚐` (no fixture here is a steward), the
// two cells after it and its press out, the line as long again; the glyph, number and harness are compared as before.
const unflag=r=>{const at=r.findIndex(p=>p.text==='⚐');if(at<0||r[at+1]?.text!==' '||r[at+2]?.text!==' ')return r;
  const out=[...r.slice(0,at),...r.slice(at+3)],line=out.findIndex(p=>/^─+$/.test(p.text));if(line>=0)out[line]={...out[line],text:out[line].text+'───'};return out;};
// 12-01 (the person: "request 형식에 모델명은 제외하게끔 하자. 모델은 바뀔수가 있으니까. 하네스까지만 쓰면 될것 같네.."): a request's
// own row (the mark first) is the one intended difference from the before renderer; the digest compares everything else.
const REQUEST_ROW=r=>/^│ │ [→←✓✕] /.test(r.map(p=>p.text).join(''));
// (12-30, the person: owner, worker and frame name their harness alike: so are a doer's own rows, by their role's column and when the gauge goes.)
const DOER_ROW=r=>/^│ │ +(?:│ +)?(?:↳ )?\S (?:owner|worker) /.test(r.map(p=>p.text).join(''));
// (12-16: the second tab's new name, `소통` for `요청`, is an intended difference too: it is read as the old name.)
const renamed=r=>r.map(p=>/^소통( |$)/.test(p.text)?{...p,text:p.text.replace(/^소통/,'요청')}:p);
const undress=r=>{const out=[];for(let i=0;i<r.length;i++){const p=r[i];
  if(String(p.text).trim()==='›'){if(String(r[i+1]?.text||'').startsWith('─')){if(out.at(-1)?.text===' ')out[out.length-1]={...out.at(-1),text:'─'};out.push({...p,text:'─'});}else if(out.at(-1)?.text===' ')out.pop();continue;}
  out.push(p.role==='button'?{...p,text:String(p.text).trim()}:p);}return out;};
const maskText=s=>{let r=s.replace(/›/g,'─');
  const seg=r.split('│');
  if(seg.length>2&&seg[1].trim()&&!seg[1].includes('╭')&&!r.includes('NOW')&&(seg[1].includes('hearting')||/STATUS|BACKLOG|─\s+─|…/.test(seg.slice(2).join('│')))){const mid=seg[1].split(/\s+(?:STATUS|BACKLOG)\b/)[0].replace(/…\s*$/,'').trimEnd();r='│'+mid+' │';}
  if(/^│ {9}/.test(r))r=r.replace(/^(│ {9}\S+)[\s\S]*│$/,'$1 … │');
  r=r.replace(/\s*(STATUS|BACKLOG)(?:\s+\+?\d+(?:\s*·\s*\+?\d+\+?)?)?[^│]*/g,' $1').replace(/ ─(?= *│$)/,'').replace(/\s*─+(?= *│$)/,' ').replace(/\s+\S+(?: \S+)* ?…(?= *│$)/,' …').replace(/[↑↓] ?\d+( more)?/g,'↑more');
  return r.replace(/ +(?=│$)/,' ').replace(/─ ─+(?=[╮╯])/g,m=>m.replace(' ','─'));};
// (12-26: `picked`, the look of the cells the mouse selected, is no cell of the screen: it is set aside.)
// (12-22: a request row's press names its request, `popup:MESSAGES:request:<id>`, an intended difference too: it is read as the old press, its place as it is.)
const normHit=h=>['popup:STATUS','popup:BACKLOG'].includes(h.action)?{...h,left:0,right:0}:h.action?.startsWith('popup:MESSAGES:request:')?{...h,action:'popup:MESSAGES'}:h;
const digest=(v,settings)=>crypto.createHash('sha256').update(JSON.stringify(settings?{...v,picked:undefined,rows:v.rows.map((r,i)=>i?renamed(r):unflag(r)).filter(r=>!REQUEST_ROW(r)),hits:v.hits.filter(h=>h.action!=='steward')}:{rows:v.rows.map((r,i)=>i?renamed(undress(r)):unflag(r)).filter(r=>!REQUEST_ROW(r)&&!DOER_ROW(r)).map(r=>maskText(r.map(p=>p.text).join(''))),
  hits:v.hits.filter(h=>h.action!=='steward').map(normHit),routeArea:v.routeArea||null})).digest('hex');
// (12-22: the empty row over the tab row, `session_shell_panel_tab_gap_1222`, is set aside here: with it the panel is the one a row lower without it.)
const draw=a=>{globalThis.__calls=0;const v=pv.render({...a,tabGap:false});return {digest:digest(v,a.settings!==undefined),calls:globalThis.__calls};};
// The other tabs' answer, as the tab drawn asks it.
const others=a=>TABS.some(t=>t!==a.tab&&pv.render({...a,tab:t},true));const TABS=['work','requests','records'];
const out=given.cases.map(c=>{
  if(given.mode==='widths'){let asked=0;const cellWidth=s=>{asked++;return [...s].reduce((n,ch)=>n+(ch.codePointAt(0)>0x2e7f?2:1),0);};
    pv.render({...args(c),cellWidth});return asked;}
  if(given.mode==='draw')return given.frames.map(frame=>draw({...args(c),frame}));
  const a=args(c),b=changed(c,c.kind);
  if(c.probe)return {flips:others(a)!==others(b)};
  pv.render({...a,tabGap:false});const again=draw({...b,frame:13});
  pv.render({...b,width:b.width+1,tabGap:false});const first=draw({...b,frame:13});
  return {again,first};
});
process.stdout.write(JSON.stringify(out));
"""


def run(mode, cases, renderer=RENDERER, frames=(2,)):
    """A node run over ``cases``: ``draw`` draws each case at each of ``frames`` in turn and gives each draw's digest and its render()
    calls; ``change`` draws a case, then its change (``kind``), then something else and the change again (a first draw of it)."""
    return {"renderer": str(renderer), "mode": mode, "frames": list(frames), "cases": cases}


def widths_asked(cases):
    """How many times the first draw of each case asks a text's width: what a draw costs, on any machine (each case a screen of its own)."""
    return answers(run("widths", cases))[0]


def answers(*runs):
    """Each run's answer, the runs going on together."""
    with tempfile.TemporaryDirectory() as scratch:
        started = []
        for i, given in enumerate(runs):
            path = Path(scratch) / ("given-%d.json" % i)
            path.write_text(json.dumps(given), encoding="utf-8")
            started.append(subprocess.Popen(["node", "-e", SCRIPT, str(path)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True))
        out = []
        try:
            for process in started:
                stdout, stderr = process.communicate(timeout=900)
                if process.returncode:
                    raise AssertionError(stderr)
                out.append(json.loads(stdout))
        finally:
            for process in started:
                if process.poll() is None:
                    process.kill()
                    process.wait()
    return out


def before_renderer(directory):
    path = Path(directory) / "panel-view-before.cjs"
    path.write_text(subprocess.check_output(["git", "show", BEFORE + ":utilities/session-shell/panel-view.cjs"], cwd=ROOT, text=True, timeout=10),
                    encoding="utf-8")
    return path


# The review's four (보통; 기억 많음: one received request beside long records and no question; 14 routes; 60 routes), then every message and
# record long (on a Korean screen), and RESOURCES with the failure row; the others on an English screen.
DATA = {"req7Q1": {"routes": 4, "direct": 1, "rin": 3, "rout": 4, "msgs": 6, "mem": 4, "items": 5, "questions": 1, "en": True},
        "memLongQ0req1": {"routes": 2, "rin": 1, "rout": 0, "msgs": 2, "mem": 6, "memkind": "alllong", "items": 8, "questions": 0, "en": True},
        "manyRoutes": {"routes": 14, "direct": 3, "workers": 2, "rin": 2, "rout": 1, "msgs": 4, "mem": 4, "items": 4, "questions": 1, "resources": True,
                       "en": True},
        "routes60": {"routes": 60, "direct": 15, "workers": 3, "rin": 4, "rout": 2, "msgs": 8, "mkind": "alllong", "mem": 6, "memkind": "alllong",
                     "items": 8, "stItems": 3, "questions": 2, "resources": True, "en": True},
        "allTwoRow": {"routes": 3, "direct": 1, "rin": 2, "rout": 1, "msgs": 8, "mkind": "alllong", "mem": 6, "memkind": "alllong", "items": 8,
                      "questions": 1},
        "resFail": {"routes": 4, "direct": 2, "rin": 2, "rout": 2, "msgs": 8, "mem": 6, "items": 8, "questions": 1, "resources": True, "warn": True,
                    "en": True}}
WIDTHS = {**{d: (32, 36, 60, 90) for d in DATA}, "routes60": (36, 60)}
HEIGHTS = range(14, 61)
# The forms without tabs: the bottom layout, the folded strip, the settings screen.
FORMS = [{"side": False, "height": h} for h in (6, 8, 12, 20)] + [{"folded": True, "height": 40}, {"side": False, "folded": True, "height": 10},
                                                                  {"height": 30, "settings": 2}]
# Pin the centered settings popup separately from the old in-panel editor (12-16: its new popup colors; with the colors left
# out these screens are the ones before).
PINNED_SETTINGS_DIGESTS = {36: "29a70512a3a798b49bda9a4743a76daea6b1c824e4544c206b7c52ff2905171b",
                           90: "b612945bd495d24f7bab14110a629cf80f44a57284a912ad681a87b9d5da5378"}
_DRAWS = {}


def draws():
    """``(cases, before, after)``: the before renderer's draws at frames 2 and 13, and this one's first draw (frame 2) and the same screen
    drawn again (frame 13), each case after another."""
    if not _DRAWS:
        cases = [{**DATA[d], "width": w, "height": h, "tab": t} for d in DATA for w in WIDTHS[d] for h in HEIGHTS for t in TABS]
        cases += [{**DATA[d], "width": w, **form, **({"tab": t} if t else {})} for d in ("req7Q1", "allTwoRow") for w in (36, 90) for form in FORMS
                  for t in (None, *TABS)]
        with tempfile.TemporaryDirectory() as scratch:
            old = before_renderer(scratch)
            half = len(cases) // 2
            at2, at13, first, last = answers(run("draw", cases, old, (2,)), run("draw", cases, old, (13,)), run("draw", cases[:half], frames=(2, 13)),
                                             run("draw", cases[half:], frames=(2, 13)))
        _DRAWS["all"] = (cases, [a + b for a, b in zip(at2, at13)], first + last)
    return _DRAWS["all"]


class YieldMadeLight(unittest.TestCase):
    def test_1_the_screen_stands_as_before_byte_for_byte(self):
        cases, before, after = draws()
        self.assertEqual(len(cases), sum(map(len, WIDTHS.values())) * len(HEIGHTS) * len(TABS) + 2 * 2 * len(FORMS) * 4)
        for case, was, now in zip(cases, before, after):
            where = {k: case[k] for k in ("width", "height", "tab", "side", "folded", "settings") if k in case}
            if "settings" in case:
                for draw in now:
                    self.assertEqual(draw["digest"], PINNED_SETTINGS_DIGESTS[case["width"]], ("settings pinned", where))
                continue
            self.assertEqual(now[0]["digest"], was[0]["digest"], ("first draw", where))
            self.assertEqual(now[1]["digest"], was[1]["digest"], ("the same screen again on another beat", where))

    def test_2_the_same_screen_again_asks_no_other_tab(self):
        cases, before, after = draws()
        asked = 0
        for case, was, now in zip(cases, before, after):
            where = {k: case[k] for k in ("width", "height", "tab", "side", "folded", "settings") if k in case}
            # a first draw: itself, and the other tabs where the frame has its three rows, till one gives (before: a row or two higher too);
            # drawn again on another beat, itself alone (before: all of it again)
            self.assertIn(now[0]["calls"], (1, 2, 3), where)
            self.assertLessEqual(now[0]["calls"], was[0]["calls"], where)
            self.assertEqual(was[1]["calls"], was[0]["calls"], where)
            self.assertEqual(now[1]["calls"], 1, where)
            asked += now[0]["calls"] > 1
        self.assertGreater(asked, len(cases) // 2)

    def test_3_a_change_of_what_sets_the_rows_asks_again_as_a_first_draw(self):
        kinds = ("request", "memory", "lower", "tab", "question")
        # (the sizes where the other tabs' answer flips with the change: there an answer kept would be the wrong one)
        flips = {"request": ("req7Q1", 36, 42, "work"), "memory": ("resFail", 44, 35, "requests"), "lower": ("req7Q1", 36, 37, "requests"),
                 "tab": ("req7Q1", 36, 35, "work"), "question": ("req7Q1", 36, 37, "requests")}
        probes = [{**DATA[d], "width": w, "height": h, "tab": t, "kind": kind, "probe": True} for kind, (d, w, h, t) in flips.items()]
        cases = [[{**DATA[d], "width": w, "height": h, "tab": t, "kind": kind} for kind in kinds for h in range(18, 46) for t in TABS]
                 for d, w in (("req7Q1", 36), ("resFail", 44))]
        cases[1] += [{key: value for key, value in probe.items() if key != "probe"} for probe in probes]
        flipped, *drawn = answers(run("change", probes), *(run("change", part) for part in cases))
        cases, drawn = cases[0] + cases[1], drawn[0] + drawn[1]
        self.assertEqual([kind for kind, answer in zip(flips, flipped) if not answer["flips"]], [])
        for case, answer in zip(cases, drawn):
            where = (case["kind"], case["width"], case["height"], case["tab"])
            self.assertEqual(answer["again"], answer["first"], where)
        # (and there the change asked the other tabs again)
        self.assertTrue(all(answer["again"]["calls"] > 1 for answer in drawn[-len(probes):]))

    def test_4_a_draw_counts_each_state_once(self):
        cases = [{**DATA[d], "width": 36, "height": h, "tab": t} for d in ("req7Q1", "allTwoRow") for h in (24, 30, 40, 60) for t in TABS]
        # (before: 77,000 to 225,000 a draw, short of rows or not; now 3,000 to 19,000)
        for case, asked in zip(cases, widths_asked(cases)):
            self.assertLess(asked, 40000, {k: case[k] for k in ("height", "tab", "msgs")})


if __name__ == "__main__":
    unittest.main()
