"""11-30: the answer action stands on its wait's row; the hidden questions are counted on the box's border; many requests fold into `+N`.

The person (11-30, watching the panel): "그 답 대기에 답하기는 그냥 옆에 뜨게끔 하고 ctrl+J는 어차피 먹지도 않는구만.. vscode에 씹혀.. 그것도
두줄로 늘릴건 아닌것 같다. 그렇다고 바운더리에 걸치면 어떤 질문에 답하는건지 모르니까. 그냥 같은줄 우측에 짧게 붙여놔. 추가 질문 개수 표시는
바운더리에 하고. 그리고 request 기록이 지금 여기서만 봐도 과하게 늘어지고 있어. … 너무 많으면 +로 그냥 접던지.. 해야지."

* the first shown wait answered here ends in `↵ 답하기` and is the one `Ctrl+]` opens; short of cells the question's words are cut
  with `…` and the action shortens to `↵` while some question text can still stand next to `◑ 답 대기`;
* the hidden waits are counted on the question box's lower border in the route box's form (`↓ 2 more`, `↓2` where that does not fit), and a
  press on it opens the question popup;
* the route box's `request` zone shows three requests at most: the ones this session has to answer first, then the ones that just brought
  news, then the rest; the others are `+N` on the zone's rule, a press on it opens MESSAGES (where all of them read whole);
  (12-02, the work tab's boxes: beside the native area the work tab shows no request at all, they are the requests tab's `N REQUESTS` box; the bottom layout keeps
  the zone's three and its `+N`;)
* the backend marks a sent request that has just brought an answer, a refusal or a withdrawal (`news`).
"""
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

ROOT = Path(__file__).resolve().parents[1]
RENDERER = ROOT / "utilities/session-shell/panel-view.cjs"

HEAD = r"""
const assert=require('node:assert/strict');
const view=require(process.argv[1]);
const cells=s=>[...s].reduce((n,c)=>n+(/[ᄀ-ᅟ⺀-꓏가-힣豈-﫿︰-﹏＀-｠￠-￦\u{1f300}-\u{1faff}]/u.test(c)?2:1),0);
const str=r=>r.map(x=>x.text).join('');
const styles={dim:{dim:true},loc_repo:{foreground:253},lvl_g:{foreground:150},lvl_r:{foreground:217,bold:true},zone_request:{foreground:43},
  g_blocked:{foreground:174},g_spin:{foreground:230}};
const t=(text,key='dim')=>({text,...(styles[key]||{})});
const TITLES=['로그를 어느 쪽에 남길까요? 지금 둘 중 하나를 골라 주세요','색인을 가나다 순으로 둘까요?','표지 그림을 어느 계절로 그릴까요?','판권 면의 한 줄은?','범례를 모을까요?'];
const waits=(n,here=true)=>TITLES.slice(0,n).map((x,i)=>({word:here?'답 대기':'다른 창에서 답',answerable:here,open:'S4:w'+i+'@r',line:[t(x,'loc_repo')]}));
const brief=(n,here=true)=>()=>({count:n,label:'QUESTIONS',answerable:here,waits:waits(n,here)});
const base={styles,colors:256,tag:'[e9]',repo_side:[t('hearting','loc_repo')],selected:[t('Opus 5.5','loc_repo')],session_title:'panel',now:'x',
  labels:{answer_action:'↵ 답하기 · Ctrl+]'},route_count:0,route_total:0,routes:[],requests:[],messages:[],wait:'◑답 대기 3'};
const draw=(o={})=>view.render({width:o.width||50,height:o.height||60,side:o.side!==false,tab:o.tab,model:{...base,...(o.brief?{wait:'◑답 대기 '+o.brief().count}:{}),...(o.model||{})},state:'idle',sid:'s',harness:'claude',frame:0,
  brief:o.brief||(()=>null),sent:()=>[],cellWidth:cells,configuration:{side_width:o.width||50},background:'',fill:true});
const lines=v=>v.rows.map(str);
const act=(v,i)=>v.hits.filter(h=>h.row===i).map(h=>h.action);
"""


class AnswerInlineTest(unittest.TestCase):
    def node(self, body):
        result = subprocess.run(["node", "-e", HEAD + body, str(RENDERER)], capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_the_action_ends_the_wait_row_and_has_no_row_of_its_own(self):
        self.node(r"""
for(const width of [50,36]){
 const v=draw({width,brief:brief(3)}),rows=lines(v),top=rows.findIndex(r=>/╭─ 3 QUESTIONS/.test(r)),end=rows.findIndex((r,i)=>i>top&&/^│ ╰/.test(r)),label=width+'\n'+rows.join('\n');
 // The box is its top, the three waits and its bottom: no fourth row for the action.
 assert(top>0&&end===top+4,label);
 const first=rows[top+1];
 assert(/^│ │ ◑ 답 대기 · \S.*… +↵ 답하기 │ │$/.test(first)||/^│ │ ◑ 답 대기 · \S.*↵ 답하기 │ │$/.test(first),label);
 // Short, and the first word alone: the keys are the popup's.
 assert(!rows.some(r=>r.includes('Ctrl+]')),label);
 // Not repeated on the other waits; none above the border.
 assert.equal(rows.filter(r=>r.includes('↵')).length,1,label);
 for(const k of [2,3])assert(!rows[top+k].includes('↵')&&/◑ 답 대기 · \S/.test(rows[top+k]),label);
 assert(!rows[top].includes('↵')&&!rows[end].includes('↵'),label);
 for(const r of rows)assert.equal(cells(r),width,label);
 // The word stays whole on every wait row.
 for(const k of [1,2,3])assert(rows[top+k].includes('◑ 답 대기'),label);
 // Same color rule as the old action row: the accent rose (no blink inside the box: the box blinks), the words in the body color.
 const part=v.rows[top+1].find(p=>p.text==='↵ 답하기');
 assert(part&&part.role==='accent'&&part.foreground===174&&part.blink!==true,JSON.stringify(v.rows[top+1]));
 const words=v.rows[top+1].filter(p=>/로그/.test(p.text));
 assert(words.length&&words.every(p=>p.foreground===253&&p.role!=='accent'),JSON.stringify(words));
 // Pressing the row (action included) opens that wait.
 assert.deepEqual(act(v,top+1),['question:S4:w0@r']);
}
""")

    def test_the_action_stands_on_the_row_enter_answers(self):
        # The first shown wait that is answered here; a wait answered elsewhere above it does not carry it.
        self.node(r"""
const mixed=()=>({count:3,label:'QUESTIONS',answerable:true,waits:[{...waits(1,false)[0],open:'S4:e@r'},...waits(3).slice(1)]});
const v=draw({brief:mixed,width:50}),rows=lines(v),top=rows.findIndex(r=>/╭─ 3 QUESTIONS/.test(r));
assert(!rows[top+1].includes('↵')&&rows[top+2].includes('↵ 답하기')&&!rows[top+3].includes('↵'),rows.join('\n'));
// Nothing to answer here: no action anywhere.
const there=draw({brief:brief(2,false),width:50}),r2=lines(there);
assert(!r2.some(r=>r.includes('↵')),r2.join('\n'));
""")

    def test_short_of_cells_the_action_has_full_short_and_no_room_forms(self):
        self.node(r"""
// 36 cells: the question's words are cut with `…` and the action stays where six cells stand for them beside it.
let seen=new Set();
for(let width=20;width<=60;width++){
 const v=draw({width,brief:brief(1)}),rows=lines(v),top=rows.findIndex(r=>/^│ ╭─ 1\b/.test(r)),label=width+'\n'+rows.join('\n');
 assert(top>0,label);
 const r=rows[top+1];
 assert(r.includes('◑ 답 대기'),label);
 const withAction=r.includes('↵ 답하기');
 if(withAction){
  // The words are cut first (they are the long ones); the words keep five cells at least (six, the `…` included).
  const words=r.slice(r.indexOf(' · ')+3,r.indexOf('↵ 답하기')).trim();
  assert(cells(words)>=5,label);
  assert(width<44||words.endsWith('…')||TITLES[0].startsWith(words),label);
 }
 seen.add(withAction?'full':r.includes('↵')?'short':'none');
 if(width>=36)assert(withAction,label);
 if(width>=36&&width<60)assert(/…/.test(r),label);
 if(!withAction&&r.includes('↵'))assert(/· \S.*↵ │ │$/.test(r),label);
}
assert.deepEqual([...seen].sort(),['full','none','short']);
// 36 cells, the picture the person looks at: words cut, action kept, word whole.
{const rows=lines(draw({width:36,brief:brief(1)})),r=rows.find(x=>x.includes('◑ 답 대기'));
 assert(/^│ │ ◑ 답 대기 · 로그를… +↵ 답하기 │ │$/.test(r),r);}
""")

    def test_the_hidden_waits_are_counted_on_the_lower_border(self):
        self.node(r"""
for(const width of [50,36]){
 const v=draw({width,brief:brief(5)}),rows=lines(v),top=rows.findIndex(r=>/╭─ 5 QUESTIONS/.test(r)),end=rows.findIndex((r,i)=>i>top&&/^│ ╰/.test(r)),label=width+'\n'+rows.join('\n');
 // Three rows, the count on the lower border, not on a row (the third wait's row ends with its words alone).
 assert(top>0&&end===top+4,label);
 assert(/^│ ╰─+ ↓ 2 more ─╯ │$/.test(rows[end]),label);
 assert(!rows.some(r=>/ \+2\b/.test(r)),label);
 const note=v.rows[end].find(p=>p.text==='↓ 2 more');assert(note&&note.foreground===253,JSON.stringify(v.rows[end]));
 // A press on the border opens the question popup, as the rest of the box's rows do.
 assert.deepEqual(act(v,end),['question'],label);
 assert.deepEqual(act(v,top),['question'],label);
 for(const r of rows)assert.equal(cells(r),width,label);
}
// Two hidden at 12 cells: the short form `↓2`, never nothing where the long one does not fit.
{const forms=new Set();
 for(let width=16;width<=40;width++){const rows=lines(draw({width,brief:brief(5)})),end=rows.findIndex(r=>/^│ ╰/.test(r));
  assert(/↓ 2 more|↓2/.test(rows[end]),width+'\n'+rows.join('\n'));forms.add(/↓ 2 more/.test(rows[end])?'long':'short');}
 assert.deepEqual([...forms].sort(),['long','short']);}
// Nothing hidden, no count.
{const rows=lines(draw({width:50,brief:brief(3)}));assert(!rows.some(r=>/↓/.test(r)));}
// Short of rows the box's borders go and the count follows the name (`+2`, dim), as MESSAGES' does.
{let plain=0;
 for(let h=6;h<=24;h++){const rows=lines(draw({width:50,height:h,brief:brief(5)})),head=rows.find(r=>/^│ \d QUESTIONS/.test(r));
  if(!head)continue;
  const waitRows=rows.filter(r=>/◑ 답 대기/.test(r)).length;
  // (the head names the waits it leaves out)
  assert(/^│ 5 QUESTIONS \+\d +│$/.test(head)&&Number(/\+(\d)/.exec(head)[1])===5-waitRows&&!rows.some(r=>/╭─ 5 QUESTIONS/.test(r)),h+'\n'+rows.join('\n'));plain++;}
 assert(plain>0);}
""")

    def test_every_height_keeps_one_action_and_every_row_its_width(self):
        self.node(r"""
for(const width of [50,36])for(let h=8;h<=60;h++){
 const v=draw({width,height:h,brief:brief(5)}),rows=lines(v),label=width+'x'+h+'\n'+rows.join('\n');
 assert(rows.length<=h&&rows.every(r=>cells(r)===width),label);
 assert(rows.filter(r=>r.includes('↵')).length<=1&&!rows.some(r=>r.includes('Ctrl+]')),label);
 assert(rows.some(r=>/◑ 답 대기/.test(r)),label);
}
""")


REQUESTS = r"""
const q=(id,glyph,who,title,status,kind,age,extra={})=>({id,way:glyph==='←'?'←':'→',glyph,who,title,status,age:age??'3m',kind,
  side:glyph==='←'?'in':'out',state:status==='partial answer'?'partial':status,
  paint:{harness:t('claude'),model_text:t('Opus 5.5'),effort:t('xhigh')},details:[['','e9 → e7 · '+id,'dim']],body:['BODY'],...extra});
// Twelve open requests, a long title among them: three to answer (received, still open), one that just brought news, the rest sent and waiting.
const twelve=[
  q('rq-01','→','[a1]','Sent and waiting number one with a rather long title that goes on','open','request-out','40m'),
  q('rq-02','→','[a2]','Sent and waiting number two','open','request-out','35m'),
  q('rq-03','←','[b1]','Please answer: which of the two layouts','open','request-in','8m'),
  q('rq-04','→','[a3]','Sent and waiting number three','open','request-out','31m'),
  q('rq-05','→','[a4]','Review came back with a partial answer','partial answer','request-out','1m',{news:true}),
  q('rq-06','→','[a5]','Sent and waiting number five','open','request-out','27m'),
  q('rq-07','←','[b2]','Please answer: the second one, a second ask','partial answer','request-in','6m'),
  q('rq-08','→','[a6]','Sent and waiting number six','open','request-out','22m'),
  q('rq-09','→','[a7]','Sent and waiting number seven','open','request-out','19m'),
  q('rq-10','→','[a8]','Sent and waiting number eight','open','request-out','15m'),
  q('rq-11','→','[a9]','Sent and waiting number nine','open','request-out','11m'),
  q('rq-12','→','[aa]','Sent and waiting number ten','open','request-out','9m'),
];
// `rule` is the request zone's rule, or (the requests tab, which has none) the top line of its `N REQUESTS` box. (12-02: the work tab has neither, `rule` is -1 there.)
const rowsOf=(v)=>{const rows=lines(v),rule=rows.findIndex(s=>/^│ (│ ─ request ─|╭─ \d+ REQUESTS)/.test(s)),end=rows.findIndex((s,i)=>i>rule&&/^│ ╰/.test(s));return {rows,rule,end,body:rule<0?[]:rows.slice(rule+1,end)};};
"""


class RequestFoldTest(unittest.TestCase):
    def node(self, body):
        result = subprocess.run(["node", "-e", HEAD + REQUESTS + body, str(RENDERER)], capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

    def test_twelve_requests_leave_three_and_a_count(self):
        self.node(r"""
for(const width of [50,36]){
 // 12-01: beside the native area the work tab's request zone keeps ONE request (two rows); the other eleven are `+11` on the zone's rule,
 // and a press on the count shows the requests tab.
 // 12-02 (the work tab's boxes): the work tab shows no request at all: no zone rule, no request row, no `+11`, no press on the middle that shows the requests; the tab
 // row stands, and its `소통` still shows the requests tab.
 const v=draw({width,model:{requests:twelve}}),{rows,rule,end,body}=rowsOf(v),label=width+'\n'+rows.join('\n');
 assert(rule<0&&body.length===0,label);
 assert(!rows.some(r=>/^│ │ [→←✓✕] |─ request ─|\+\d|REQUESTS|╭─/.test(r)),label);
 const tabRow=rows.findIndex(r=>/(작업|Work).*(소통|Talk).*(기록|Records)/.test(r));assert(tabRow>0,label);
 // (12-02: the rule under the tab row presses as the tab row does)
 assert.deepEqual(v.hits.filter(h=>/^(?:tab:requests$|popup:MESSAGES)/.test(h.action)&&h.row!==tabRow&&h.row!==tabRow+1),[],label);
 for(const r of rows)assert.equal(cells(r),width,label);
 // The requests tab holds all twelve in a box of its own, no zone rule, `12 REQUESTS` for its title.
 const all=rowsOf(draw({width,tab:'requests',model:{requests:twelve}}));
 assert(all.rule>0&&all.body.length===24&&!all.rows.some(r=>/─ request ─|\+\d/.test(r)),all.rows.join('\n'));
 assert(/^│ ╭─ 12 REQUESTS ─+╮ │$/.test(all.rows[all.rule]),all.rows.join('\n'));
 // The bottom layout has no tabs: three requests, the other nine `+9`, a press opens MESSAGES.
 const bv=draw({width,side:false,model:{requests:twelve}}),bo=rowsOf(bv),bl=width+' bottom\n'+bo.rows.join('\n');
 assert(bo.rule>0&&bo.body.length===3,bl);
 assert(/^│ │ ─ request ─+ \+9 ─ │ │$/.test(bo.rows[bo.rule]),bl);
 assert.deepEqual(act(bv,bo.rule),['popup:MESSAGES'],bl);
 for(const r of bo.rows)assert.equal(cells(r),width,bl);
}
""")

    def test_what_this_session_must_answer_stands_first_then_the_news(self):
        self.node(r"""
const heads=o=>{const {body}=rowsOf(draw(o));return body.filter((_,i)=>i%2===0);};
for(const width of [50,36]){
 const {rows,body}=rowsOf(draw({width,tab:'requests',model:{requests:twelve}})),label=width+'\n'+rows.join('\n');
 const hs=body.filter((_,i)=>i%2===0);
 // The two received requests first (in the backend's order), then the one that just brought news, then the sent ones as they come.
 assert(hs[0].includes('← [b1]')&&hs[1].includes('← [b2]')&&hs[2].includes('→ [a4]')&&hs[3].includes('→ [a1]'),label);
 assert.equal(hs.length,12,label);
 // The news's own words stay.
 assert(body[5].includes('partial answer')||body[5].includes('Review came'),label);
 // The work tab keeps the first of them alone.
 // 12-02 (the work tab's boxes): the work tab shows none of them.
 const work=rowsOf(draw({width,model:{requests:twelve}}));
 assert(work.rule<0&&work.body.length===0&&!work.rows.some(r=>/\[b1\]/.test(r)),label);
 // The bottom layout keeps the first three.
 const bottom=rowsOf(draw({width,side:false,model:{requests:twelve}})).body;
 assert(bottom[0].includes('← [b1]')&&bottom[1].includes('← [b2]')&&bottom[2].includes('→ [a4]'),label);
}
// No news and one to answer: that one, then the rest in the backend's order.
{const none=twelve.map(({news,...r})=>r),hs=heads({tab:'requests',model:{requests:none}});
 assert(hs[0].includes('← [b1]')&&hs[1].includes('← [b2]')&&hs[2].includes('→ [a1]'),hs.join('\n'));}
// Nothing to answer, news on the last: it comes up to the top.
{const out=twelve.filter(r=>r.kind!=='request-in'),hs=heads({tab:'requests',model:{requests:out}}),one=heads({model:{requests:out}});
 assert(hs[0].includes('→ [a4]')&&hs[1].includes('→ [a1]')&&hs[2].includes('→ [a2]'),hs.join('\n'));
 assert(one.length===0,one.join('\n'));}   // (12-02: the work tab's one request is gone with its zone: it shows none)
""")

    def test_few_requests_stand_whole_and_without_a_count(self):
        self.node(r"""
// The requests tab and the bottom layout: up to their keep (all; three) the requests stand whole and without a count.
for(const n of [1,2,3]){
 const v=draw({tab:'requests',model:{requests:twelve.slice(0,n)}}),{rows,rule,body}=rowsOf(v);
 assert.equal(body.length,2*n,rows.join('\n'));
 assert(!rows.some(r=>/\+\d/.test(r)),rows.join('\n'));
 const b=rowsOf(draw({side:false,model:{requests:twelve.slice(0,n)}}));
 assert.equal(b.body.length,n,b.rows.join('\n'));
 assert(/^│ │ ─ request ─+ │ │$/.test(b.rows[b.rule])&&!/\+\d/.test(b.rows[b.rule]),b.rows.join('\n'));
}
// The work tab keeps one: a single request stands whole and without a count, two or three leave `+1`, `+2` that press to the requests tab.
// 12-02 (the work tab's boxes): the work tab shows none, whatever their number: no zone rule, no row, no count, no press that shows the requests but the tab row's.
for(const n of [1,2,3]){const v=draw({model:{requests:twelve.slice(0,n)}}),{rows,rule,body}=rowsOf(v),tabRow=rows.findIndex(r=>/(작업|Work).*(소통|Talk).*(기록|Records)/.test(r));
 assert(rule<0&&body.length===0&&tabRow>0,rows.join('\n'));
 assert(!rows.some(r=>/^│ │ [→←✓✕] |─ request ─|\+\d/.test(r)),rows.join('\n'));
 assert.deepEqual(v.hits.filter(h=>/^(?:tab:requests$|popup:MESSAGES)/.test(h.action)&&h.row!==tabRow&&h.row!==tabRow+1),[],rows.join('\n'));}
// Bottom, four: three and `+1`.
{const v=draw({side:false,model:{requests:twelve.slice(0,4)}}),{rows,rule,body}=rowsOf(v);assert.equal(body.length,3,rows.join('\n'));assert(/ \+1 ─ │ │$/.test(rows[rule]),rows.join('\n'));}
""")

    def test_the_fold_holds_at_every_height_and_the_popups_keep_all(self):
        self.node(r"""
for(const width of [50,36])for(let h=14;h<=70;h++){
 const v=draw({width,height:h,model:{requests:twelve}}),rows=lines(v),label=width+'x'+h+'\n'+rows.join('\n');
 assert(rows.length<=h&&rows.every(r=>cells(r)===width),label);
 // 12-02 (the work tab's boxes): the work tab shows no request at any height, so no zone rule and no count of the eleven.
 const shown=rows.filter(r=>/^│ │ [→←✓✕] /.test(r)).length;
 assert(shown===0&&!rows.some(r=>/^│ │ ─ request ─|\+11/.test(r)),label);
 // The bottom layout keeps three and nine.
 const b=lines(draw({width,height:h,side:false,model:{requests:twelve}})),bshown=b.filter(r=>/^│ │ [→←✓✕] /.test(r)).length,brule=b.find(r=>/^│ │ ─ request ─/.test(r));
 assert(b.length<=h&&b.every(r=>cells(r)===width)&&bshown<=3,width+'x'+h+' bottom\n'+b.join('\n'));
 if(brule)assert(/\+9 ─ │ │$/.test(brule),width+'x'+h+' bottom\n'+b.join('\n'));
}
// The MESSAGES popup reads every one of them whole, as before.
const opened=o=>view.messagesEntries({...o,open:{has:()=>true}}).flatMap(e=>[...e.rows,...(e.more||[])]);   // (12-22: the popup is a list; every one is opened here, its rows read one after another)
const popup=opened({model:{...base,requests:twelve},columns:72,cellWidth:cells}).map(str).join('\n');
for(const id of ['[a1]','[b1]','[a4]','[aa]'])assert(popup.includes(id),id+'\n'+popup);
""")


class RequestNewsTest(unittest.TestCase):
    """The backend marks a sent request that has just brought an answer, a refusal or a withdrawal."""

    NOW = 1_000_000.0

    def rows(self, specs):
        views = []
        for name, side, state, ago in specs:
            record = {"id": name, "state": state, "title": name, "updated": self.NOW - ago,
                      "requester": {"harness": "claude", "session_id": "me", "name": "me"},
                      "recipient": {"harness": "codex", "session_id": "you", "name": "you"},
                      "revisions": [{"n": 1, "state": "current", "label": "", "transfer_ref": "t1"}],
                      "reports": []}
            if state == "cancelled":
                record["cancel"] = {"at": self.NOW - ago, "notice_ref": "t2"}
            elif state != "open":
                record["reports"] = [{"n": 1, "kind": "reject" if state == "rejected" else state,
                                      "at": self.NOW - ago, "transfer_ref": "t2"}]
            views.append({"record": record, "side": side, "rows": {"t2": {"state": "received"}}, "gone": False})
        return {r["id"]: r for r in session_panel.request_rows(views, self.NOW, lambda *_: "[ab]")}

    def test_news_is_a_sent_request_answered_in_the_last_fifteen_minutes(self):
        rows = self.rows([("sent-open", "out", "open", 60), ("sent-partial", "out", "partial", 60), ("sent-final", "out", "final", 120),
                          ("sent-rejected", "out", "rejected", 300), ("sent-cancelled", "out", "cancelled", 300),
                          ("sent-old-partial", "out", "partial", 3600), ("got-open", "in", "open", 60), ("got-partial", "in", "partial", 60),
                          ("got-final", "in", "final", 60)])
        news = sorted(name for name, row in rows.items() if row.get("news"))
        self.assertEqual(news, ["sent-cancelled", "sent-final", "sent-partial", "sent-rejected"])
        for name in ("sent-open", "sent-old-partial", "got-open", "got-partial", "got-final"):
            self.assertNotIn("news", rows[name], name)


if __name__ == "__main__":
    unittest.main()
