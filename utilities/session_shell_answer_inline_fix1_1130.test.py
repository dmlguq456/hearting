"""PR #2044 review inputs for keyboard focus, request news and compact layout."""
import os
import sys

if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [
        sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"),
        "--direct-run", sys.executable, *sys.orig_argv[1:],
    ])

import subprocess
import unittest
from pathlib import Path

from tools.fleet import session_panel

SHELL = Path(__file__).resolve().parent / "session-shell"

COMMON = r"""
const assert=require('node:assert/strict'),dir=process.argv[1],view=require(dir+'/panel-view.cjs');
const cells=s=>[...s].reduce((n,c)=>n+(/[가-힣]/u.test(c)?2:1),0);
const plain=parts=>parts.map(p=>p.text).join('');
const lines=v=>v.rows.map(plain);
const dump=v=>lines(v).join('\n');
const span=text=>({text});
const base={tag:'[e9]',repo_side:[span('hearting')],repo:[span('hearting')],
  selected:[span('Opus 5.5')],session_title:'Panel fixture',now:'Drawing',colors:256};
"""

EDITOR = r"""
const fs=require('node:fs'),vm=require('node:vm'),create=require(dir+'/block-input.cjs');
const src=fs.readFileSync(dir+'/host.cjs','utf8');
function section(start,end){
  const a=src.indexOf(start),b=src.indexOf(end,a+start.length);
  assert(a>=0&&b>a,start);
  return src.slice(a,b);
}
const host=section('function panelViewNow(){','// One beat')+
  section('function openPopup(','// What a routes popup')+
  section('function panelAction(','// Scroll the route box')+
  section('function inputBytes(','// The table popups');
const korean='로그를 어느 쪽에 남길까요? 지금 둘 중 하나를 골라 주세요';
const english='Which folder should hold the temporary logs for the next run?';
const wait=(id,question,extra={})=>({id,revision:'r1',answerable:true,request_state:'open',
  questions:[{id:'field',question,choices:id==='D'?[]:['keep']}],...extra});
function fixture({width=44,height=50,side=true,lang='en',extra=false}={}){
  const labels=lang==='ko'?{waiting:'◑ 답 대기',answer_action:'↵ 답하기 · Ctrl+]'}:{};
  const answers=[],native=[];
  const block=create({changed(){},answer:async value=>{answers.push(value);return {state:'submitted'};},
    action(){},cellWidth:cells});
  const items=[wait('A',lang==='ko'?korean:english),wait('B','Beta question'),
    wait('C','Charlie question'),wait('D','Delta question')];
  if(extra)items.push(wait('receipt','Receipt question',{answerable:false,request_state:'submitted',sent:['already sent']}));
  block.update(items,'',{labels});
  const panelModel={...base,labels,wait:'◑ waiting 4',...(extra?{wait_guide:'1 wait in another window'}:{})};
  const ctx={Buffer,block,panelModel,panelView:view,cellWidth:cells,SECTIONS:['QUESTIONS'],panelSections:null,
    settings:undefined,table:null,epoch:0,empty:false,actionLines:[],currentDelivery:null,expanded:true,relay:false,
    fleetView:null,paste:false,keyTail:'',stale:null,displayValues:{},sid:'s',harness:'claude',routeScroll:0,panelTab:'work',
    displayConfiguration:{rule_motion:'off'},terminalBackground:'',panelBackground:()=>'',panelGroundColor:()=>'',resourcesOpen:false,
    shownState:()=>'idle',motionSince:()=>0,spinFrame:()=>0,geometry:()=>({side}),
    panelColumns:()=>width,maxHeight:()=>height,process:{cwd:()=>dir},
    resetTableInput(){},heldStop(){},queueDisplay(){},popupShown:()=>block.focused,sections:()=>['QUESTIONS'],
    observeInput(){},latencyWrite(){},child:{write:buffer=>native.push(buffer.toString())}};
  vm.createContext(ctx);
  vm.runInContext(host,ctx);
  return {block,answers,native,paint:()=>ctx.panelViewNow(),key:keys=>ctx.inputBytes(Buffer.from(keys)),
    press:action=>ctx.panelAction(action),detail:()=>block.detail({budget:20,columns:72}).map(plain).join('\n')};
}
const focus=f=>f.key('\x1d');
const row=v=>v.rows.findIndex(parts=>plain(parts).includes('↵'));
const hit=(v,i)=>v.hits.find(h=>h.row===i)?.action;
"""

ROUTES = r"""
const paint={harness:span('claude'),model_text:span('Opus 5.5'),effort:span('xhigh')};
const request=(n,side,state,news=false)=>({id:'rq-'+n,side,state,news,who:'[k'+n+']',
  glyph:state==='final'?'✓':side==='in'?'←':'→',way:side==='in'?'←':'→',
  title:'Request '+n+' synthetic title',status:state,age:'1m',paint,body:['Request '+n+' body'],
  kind:state==='final'?'request-done':'request-'+side});
const route=(id,zone='dispatch',kind='working')=>({id,zone,kind,state:kind,title:'Route '+id,shape:'one-shot-owner',
  kind_word:'code',elapsed:'15m',paint});
const routes=[route('alpha'),route('beta'),route('gamma')];
const usage=[{harness:'claude',parts:[span('5h '),span('20%')]},
  {harness:'codex',parts:[span('5h '),span('70%')]}];
const lower={wait:'◑ to answer 1',wait_guide:'1 wait in another window',
  messages:[{way:'←',who:'[d2]',body:'A fixture message'}],
  memory_items:[{tier:'durable',kind:'decision',age:'2m',text:'A fixture note'}],usage};
const draw=({height=50,width=36,scroll=0,rs=routes,requests,extra={},tab})=>view.render({width,height,side:true,tab,
  model:{...base,routes:rs,route_count:rs.length,route_total:rs.length,requests,...extra},
  routeScroll:scroll,state:'idle',harness:'claude',configuration:{rule_motion:'off'},cellWidth:cells});
const keys=v=>lines(v).flatMap(line=>line.match(/\[k\d+\]/g)||[]);
"""


class PanelFixTest(unittest.TestCase):
    def node(self, script):
        result = subprocess.run(["node", "-e", COMMON + script, str(SHELL)],
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_keyboard_reopens_the_indicated_wait_after_tab_and_preserves_draft(self):
        self.node(EDITOR + r"""
const f=fixture({extra:true}),v=f.paint();
assert.equal(hit(v,row(v)),'question:A@r1',dump(v));
assert(v.hits.some(h=>h.action==='question:receipt@r1')&&dump(v).includes('1 wait in another window'),dump(v));
assert(!v.hits.some(h=>h.action==='question:D@r1'),'D must be outside the three rows');
f.key('\r');
assert.deepEqual(f.native,['\r']);
assert.deepEqual(f.answers,[]);
focus(f);
assert.match(f.detail(),/Which folder/);
f.key('\t\t\t');
assert.match(f.detail(),/Delta question/);
f.key('retained draft');
focus(f);
assert.equal(f.block.focused,false);
focus(f);
assert.match(f.detail(),/Which folder/,'Ctrl+] after D: '+f.detail());
f.key('\t\t\t');
assert.match(f.detail(),/retained draft/);
focus(f);
focus(f);
f.key('1\r');
assert.deepEqual(f.answers.map(({via,...sent})=>[sent,via.opened,via.picked]),
  [[{question_id:'A',revision:'r1',answers:{field:['keep']}},'key',true]]);
assert.deepEqual(f.native,['\r']);
""")

    def test_click_opens_its_row_but_keyboard_uses_the_action_row(self):
        self.node(EDITOR + r"""
const f=fixture({extra:true}),v=f.paint();
for(const [id,title] of [['receipt',/Receipt question/],['B',/Beta question/]]){
  const click=v.hits.find(h=>h.action==='question:'+id+'@r1');
  assert(click,dump(v));
  f.press(click.action);
  assert.match(f.detail(),title);
  if(id==='receipt'){
    assert.match(f.detail(),/already sent/);
    f.key('\r');
    assert.deepEqual(f.answers,[]);
  }
  focus(f);
  assert.equal(f.block.focused,false);
  focus(f);
  assert.match(f.detail(),/Which folder/,'Ctrl+] after '+id+': '+f.detail());
  focus(f);
}
""")

    def test_narrow_action_and_target_in_both_layouts_and_box_forms(self):
        self.node(EDITOR + r"""
const failures=[];
for(const [width,lang,word,prefix] of [[36,'en','to answer','Which'],[32,'ko','답 대기','로그']])
for(const side of [true,false])for(const [height,boxed] of [[50,true],[side?9:8,false]]){
  const f=fixture({width,lang,side,height,extra:true}),v=f.paint(),rows=lines(v);
  const where=`${lang} ${width}x${height} ${side?'side':'bottom'}\n${rows.filter(l=>l.slice(2,-2).trim()).join('\n')}`;
  try{
    assert.equal(rows.some(l=>l.includes('╭─ 4 QUESTIONS')),boxed,where);
    const a=rows.findIndex(l=>l.includes(prefix));
    assert(a>=0&&rows[a].includes('◑ '+word),where);
    assert.match(rows[a],/↵(?: answer| 답하기)? (?:│ )?│$/,where);
    assert.equal(rows.filter(l=>l.includes('↵')).length,1,where);
    assert(rows.every(l=>cells(l)===width),where);
    assert.equal(hit(v,a),'question:A@r1',where);
    focus(f);f.key('\t');focus(f);focus(f);
    assert.match(f.detail(),new RegExp(prefix),where+'\n'+f.detail());
    f.key('1\r');
    assert.equal(f.answers[0]?.question_id,'A',where);
  }catch(error){failures.push(error.message);}
}
assert.deepEqual(failures,[]);
""")

    def test_preparing_inbound_gives_its_slot_to_answerable_requests(self):
        self.node(ROUTES + r"""
for(const state of ['open','partial']){
  const requests=[request(0,'in','preparing'),request(1,'in','open'),request(2,'in',state),request(3,'in','open')];
  const v=draw({requests,rs:[]});
  // 12-01: the work tab's request zone keeps one request; the preparing one gives its slot to the first answerable.
  // 12-02 (the work tab's boxes): the work tab shows no request (no zone, no `+3`); the requests tab gives the preparing one's slot to the answerable ones.
  assert.deepEqual(keys(v),[],dump(v));
  assert.doesNotMatch(dump(v),/─ request ─|\+3|REQUESTS/);
  const all=draw({requests,rs:[],tab:'requests'});
  assert.deepEqual(keys(all),['[k1]','[k2]','[k3]','[k0]'],dump(all));
}
""")

    def test_news_stays_first_in_the_scrolling_request_window(self):
        self.node(ROUTES + r"""
const requests=[1,2,3,4,5,6].map(n=>request(n,'out','open')).concat(request(7,'out','final',true));
const extra={...lower,git_side:[span('main'),span(' ✓')],context_side:[span('━━━━──── 41%')],
  peers:{groups:[{steward:{tag:'e9',key:'hb_claude',me:true},members:[{tag:'d4',key:'hb_codex'}]}]},
  usage:[...usage,{harness:'opencode',parts:[span('5h '),span('30%')]}]};
const failures=[];
// 12-01: the work tab's one kept request is the news; the requests tab scrolls them all in place, the news first.
// 12-02 (the work tab's boxes): the work tab shows no request, the news included.
assert.deepEqual(keys(draw({height:28,requests,extra})),[]);
// (12-02, the work tab's boxes: the requests tab's middle stands larger where the frame's three rows without a word give way, so 28 rows no longer scroll the
// seven requests, nor does 24 (it shows all seven); the heights that scroll are 25 (six shown) and 22 (five shown): 28 → 25, 25 → 22.)
for(const height of [25,22]){
  const start=draw({height,requests,extra,tab:'requests',rs:[]});
  try{
    assert.equal(start.routeArea.max>0,true,dump(start));
    const encountered=new Set(),tail=[];
    for(let scroll=0;scroll<=start.routeArea.max;scroll++){
      const v=draw({height,requests,scroll,extra,tab:'requests',rs:[]});
      assert.deepEqual([v.routeArea.top,v.routeArea.step],[start.routeArea.top,start.routeArea.step],dump(v));
      assert(lines(v).length===height&&lines(v).every(l=>cells(l)===36),dump(v));
      keys(v).forEach(k=>encountered.add(k));
      if(scroll===start.routeArea.max)tail.push(...keys(v));
    }
    const order=['[k7]','[k1]','[k2]','[k3]','[k4]','[k5]','[k6]'];
    assert.deepEqual([...encountered],order,`height ${height}\n${dump(start)}`);
    assert.deepEqual(keys(start)[0],'[k7]',`height ${height}`);
    assert.deepEqual(tail,order.slice(-tail.length),`height ${height}`);
  }catch(error){failures.push(error.message);}
}
const rs=[route('dispatch-idle','dispatch','idle'),route('direct-working','direct'),route('dispatch-working')];
// (12-02: from 21 rows the frame's three rows without a word give way to the box and the three routes stand whole; 20 rows still scroll.)
// (12-02, the work tab's boxes: the work tab shows no request, so the zones' boxes stand whole down to 16 rows and 15 rows still scroll: 20 → 15.)
const start=draw({height:15,requests,rs,extra}),seen=new Set();
assert(start.routeArea.max>0,dump(start));
for(let scroll=0;scroll<=start.routeArea.max;scroll++){
  for(const h of draw({height:15,requests,rs,scroll,extra}).hits){
    if(h.action.startsWith('popup:ROUTE:'))seen.add(h.action.slice(12));
  }
}
assert.deepEqual([...seen],['direct-working','dispatch-working','dispatch-idle']);
assert.deepEqual(failures,[]);
""")

    def test_folded_request_count_still_opens_messages_at_height_fourteen(self):
        self.node(ROUTES + r"""
const requests=Array.from({length:12},(_,i)=>request(i+1,'out','open'));
for(const rs of [routes,[]]){
  // 12-01: the work tab keeps one request; the count `+11` stays on the zone rule (or the lower border) and presses to the requests tab.
  // 12-02 (the work tab's boxes): the work tab shows no request, so no count of folded ones either: at height 14 its routes stand whole in their zone's box (the
  // box takes the rows the request zone took: `max` 2 → 0), a press on the box's top line opens the ROUTE popup, and nothing in the middle shows the requests or MESSAGES.
  const start=draw({height:14,requests,extra:lower,rs}),rows=lines(start),tabRow=rows.findIndex(l=>/작업.*소통.*기록/.test(l));
  assert(!rows.some(l=>/\+11|MESSAGES|MEM |REQUESTS|\[k\d+\]/.test(l)),dump(start));
  assert.deepEqual(start.hits.filter(h=>/^(?:tab:requests$|popup:MESSAGES)/.test(h.action)&&h.row!==tabRow),[],dump(start));
  assert.equal(keys(start).length,0,dump(start));
  if(rs.length){
    assert(start.routeArea&&start.routeArea.max===0,dump(start));
    const top=start.routeArea.top;
    const clicks=(y,x)=>start.hits.filter(h=>h.row===y&&h.left<=x&&h.right>=x).map(h=>h.action);
    assert.deepEqual(clicks(top,rows[top].indexOf('DISPATCH')),['popup:ROUTE'],dump(start));
    assert.equal(rows.filter(l=>/Route (alpha|beta|gamma)/.test(l)).length,3,dump(start));
  }else assert(!start.routeArea&&!rows.some(l=>/^│ ╭─/.test(l)),dump(start));
  // The requests tab holds them all, scrolling in place at the same height; the count is `↓ 11 more` on its lower border, the request's row presses MESSAGES on that request (12-22).
  const all=draw({height:14,requests,extra:lower,rs,tab:'requests'});
  assert(all.routeArea&&all.routeArea.max>0&&lines(all).some(l=>l.includes('12 REQUESTS')),dump(all));
  assert.match(lines(all)[all.routeArea.bottom],/↓\s*11 more/,dump(all));
  assert.deepEqual(all.hits.filter(h=>h.row===all.routeArea.top+1).map(h=>h.action),['popup:MESSAGES:request:'+requests[0].id],dump(all));
  assert.deepEqual(keys(all),['[k1]'],dump(all));
  const end=draw({height:14,requests,extra:lower,rs,tab:'requests',scroll:all.routeArea.max});
  assert.deepEqual(keys(end),['[k12]'],dump(end));
}
const opened=o=>view.messagesEntries({...o,open:{has:()=>true}}).flatMap(e=>[...e.rows,...(e.more||[])]);   // (12-22: the popup is a list; every one is opened here, its rows read one after another)
const popup=opened({model:{...base,requests},columns:72,cellWidth:cells}).map(plain).join('\n');
for(const q of requests)assert(popup.includes(q.who),q.id+'\n'+popup);
""")


class RequestEventTest(unittest.TestCase):
    NOW = 1_000_000.0

    def report(self, age, *, kind="partial", late=False, revision=2, n=1):
        return {"n": n, "kind": kind, "revision": revision, "late": late,
                "at": None if age is None else self.NOW - age, "transfer_ref": "report-" + str(n)}

    def request(self, name, state, *, updated=0, reports=(), side="out", cancel=None, unseen=False, sending=()):
        record = {"id": name, "title": name, "state": state,
                  "requester": {"harness": "claude", "session_id": "me"},
                  "recipient": {"harness": "codex", "session_id": "you"},
                  "revisions": [{"n": 1, "state": "superseded"}, {"n": 2, "state": "current"}],
                  "reports": list(reports), "sending": list(sending), "cancel": cancel}
        if updated is not None:
            record["updated"] = self.NOW - updated
        refs = [r["transfer_ref"] for r in reports] + ([cancel["notice_ref"]] if cancel else [])
        return {"record": record, "side": side, "rows": {ref: {"state": "queued" if unseen else "received"} for ref in refs}}

    def rows(self, *views):
        return {r["id"]: r for r in session_panel.request_rows(views, self.NOW, lambda *_: "[ab]")}

    def test_partial_news_uses_the_answer_time_with_a_half_open_fifteen_minute_window(self):
        cases = [(0, True), (899.9, True), (900, False), (901, False), (-1, False), (None, False)]
        for age, expected in cases:
            with self.subTest(age=age):
                rows = self.rows(self.request("partial", "partial", reports=[self.report(age)]))
                self.assertIs("news" in rows["partial"], expected)
        rows = self.rows(
            self.request("followup", "partial", reports=[self.report(3600)],
                         sending=[{"what": "followup", "revision": 2, "at": self.NOW}]),
            self.request("late", "partial", reports=[self.report(3600), self.report(20, late=True, revision=1, n=2)]),
            self.request("preparing", "preparing"),
            self.request("received", "partial", side="in", reports=[self.report(60)]),
        )
        self.assertEqual([name for name, row in rows.items() if row.get("news")], [])

    def test_terminal_events_share_the_closure_time_and_keep_old_receipt_rules(self):
        cancel = lambda age: {"at": None if age is None else self.NOW - age, "notice_ref": "withdrawal"}
        rows = self.rows(
            self.request("old-seen", "final", reports=[self.report(900, kind="final"), self.report(10, late=True, revision=1, n=2)]),
            self.request("old-unseen", "final", reports=[self.report(3600, kind="final")], unseen=True),
            self.request("fresh-final", "final", updated=None, reports=[self.report(899.9, kind="final")]),
            self.request("fresh-rejected", "rejected", updated=120, reports=[self.report(120, kind="reject")]),
            self.request("fresh-cancel", "cancelled", updated=None, cancel=cancel(60)),
            self.request("old-cancel-unseen", "cancelled", cancel=cancel(3600), unseen=True),
            self.request("legacy-final", "final", reports=[self.report(None, kind="final")]),
            self.request("legacy-cancel", "cancelled", cancel=cancel(None)),
            self.request("future-final", "final", reports=[self.report(-1, kind="final")]),
            self.request("open", "open"),
            self.request("inbound", "open", side="in"),
        )
        self.assertEqual(list(rows), ["inbound", "fresh-rejected", "fresh-cancel", "old-cancel-unseen", "legacy-cancel",
                                      "open", "old-unseen", "fresh-final", "legacy-final", "future-final"])
        self.assertEqual([name for name, row in rows.items() if row.get("news")],
                         ["fresh-rejected", "fresh-cancel", "fresh-final"])


if __name__ == "__main__":
    unittest.main()
