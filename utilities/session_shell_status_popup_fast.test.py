"""11-16 (the status popup opened empty: its read took 10 s): the popup comes up at once and is never left empty.

The popup used to read the button's value again (a scan of every campaign folder) and then Fleet's whole
collection before it drew one row; the host cut such a read at 12 s. Now:

1. The document's rows come first, from the value the button already read (`session_status.held`, a path only
   when it names a status document inside the folder's own artifact root), with no wait on Fleet. Fleet's
   lines come after and stand above them; what the person was reading keeps its place. Fleet's part holds no
   place of the table's: a popup opened again (or moved away and back) while it is out stands at once, and
   its rows fill the popup standing when they arrive, at the width and generation they were asked for; rows
   of another width are not kept as this one's.
2. A read that is late shows the reading mark; one that failed or ran out its time shows Fleet's own word
   (`fleet.output.unreadable`), dim; the next opening reads again. A document that cannot be read answers
   that failure (not a `?` taken for a document) and keeps nothing. A Fleet part that fails leaves the document.
3. The button's first read failing is asked again at the next projection event, one worker at a time.
4. A hundred paints read nothing.

Part A runs the backend on a synthetic artifact root of 400 campaign folders; part B runs the real host in a
private PTY on the same kind of root (the button's read and Fleet's collection are given a synthetic delay, as
a slow disk and a long collection are). Nothing here reaches a real account, session, artifact root or terminal.
"""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
from pathlib import Path
import fcntl
import importlib.util
import json
import random
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import time
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
CAMPAIGNS = 400
SID = '00000000-0000-4000-8000-0000000000e1'


def make_root(base, campaigns=CAMPAIGNS):
    """A synthetic artifact root: ``campaigns`` folders (every other one with a status document, one of them
    newest and carrying ``NEWEST_DOC_LINE``), a project folder in it, and the marker that makes the root the
    project's. Returns ``(project folder, the newest document)``."""
    base = Path(base)
    reports = base / '.agent_reports'
    (reports / 'campaigns').mkdir(parents=True)
    (base / 'proj').mkdir()
    (base / '.agent-workspace').write_text('')
    rng, now, newest = random.Random(7), time.time(), None
    for index in range(campaigns):
        folder = reports / 'campaigns' / f'2026-0{1 + index % 9}-{10 + index % 18}_camp-{index:03d}'
        (folder / '2026-01-01_cycle' / 'artifacts').mkdir(parents=True)
        if index % 2:
            continue
        doc = folder / '현황.md'
        doc.write_text(f'# 현황\n\n**한 줄**: 캠페인 {index}\n\n## 다음\n- 일 {index}\n' + '본문 줄\n' * 40)
        stamp = now - rng.randint(3600, 40 * 86400)
        os.utime(doc, (stamp, stamp))
    newest = reports / 'campaigns' / '2026-01-10_camp-000' / '현황.md'
    newest.write_text('# 현황\n\n**한 줄**: NEWEST_DOC_LINE\n\n## 다음\n- 다음 일\n\n' + ''.join(f'- 기록 줄 {n:02d}\n' for n in range(1, 61)))
    return base / 'proj', newest


class BackendTest(unittest.TestCase):
    """Part A: the popup's backend read on a root of 400 campaign folders."""

    @classmethod
    def setUpClass(cls):
        cls.temporary = tempfile.TemporaryDirectory(prefix='hsf-', dir='/tmp')
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.project, cls.document = make_root(cls.temporary.name)
        sys.path[:0] = [str(ROOT / 'utilities'), str(ROOT / 'tools')]
        import session_shell
        from fleet import session_status
        cls.m, cls.status = session_shell, session_status

    def setUp(self):
        self.status.clear_cache()
        from fleet.collectors import project_status
        project_status.clear_cache()
        self.reads, self.vms, self.vm_delay, self.vm_fail = 0, 0, 0.0, False
        real = self.status.read

        def read(*args, **kwargs):
            self.reads += 1
            return real(*args, **kwargs)

        def vm(harness, sid, kind):
            self.vms += 1
            time.sleep(self.vm_delay)
            if self.vm_fail:
                raise RuntimeError('fleet collection failed')
            from fleet.explorer.view_model import ExplorerViewModel
            return ExplorerViewModel.from_mapping({
                'repos': [{'id': 'proj', 'name': 'proj', 'status': {'routes': 0, 'questions': 0, 'campaigns': [
                    {'campaign': 'camp-000', 'line': 'FLEET_STATUS_LINE'}]}}],
                'system': {}, 'routes': [], 'sessions': [{'tag': 'e1', 'repo_id': 'proj', 'harness': 'claude', 'state': 'idle'}]})
        for target, value in ((self.status, ('read', read)), (self.m, ('_popup_view_model', vm))):
            patch = mock.patch.object(target, value[0], value[1])
            patch.start(); self.addCleanup(patch.stop)
        from fleet import session_tags
        patch = mock.patch.object(session_tags, 'assigned_tag', lambda harness, sid: 'e1')
        patch.start(); self.addCleanup(patch.stop)
        self.binding = {'harness': 'claude', 'sid': SID}

    def popup(self, **extra):
        request = {'cwd': str(self.project), 'routes': [], **extra}
        began = time.monotonic()
        result = self.m._status_popup(self.binding, request, 100, 256, True)
        return result, time.monotonic() - began

    @staticmethod
    def text(result):
        return '\n'.join(''.join(run[0] for run in row) for row in result.get('rows', []))

    def button(self):
        value = self.status.read(str(self.project), [])
        self.reads = 0
        return value

    def test_the_value_is_the_newest_document_of_the_root(self):
        value = self.button()
        self.assertTrue(value['has_doc'], value)
        self.assertEqual(value['path'], str(self.document.resolve()))

    def test_document_rows_come_at_once_and_wait_on_nothing(self):
        """The popup's document part: under a second, with no collection and no second read of the root."""
        value = self.button()
        self.vm_delay = 1.5           # Fleet's collection is slow
        result, seconds = self.popup(status=value, part='doc')
        print(json.dumps({'event': 'status-popup-fast', 'case': 'doc-part', 'campaigns': CAMPAIGNS,
                          'seconds': round(seconds, 3), 'reads': self.reads, 'collections': self.vms}), flush=True)
        self.assertTrue(result['ok'], result)
        self.assertIn('NEWEST_DOC_LINE', self.text(result))
        self.assertLess(seconds, 1.0)
        self.assertEqual(self.vms, 0)
        self.assertEqual(self.reads, 0)

    def test_the_popup_without_a_held_value_reads_once(self):
        result, _seconds = self.popup(part='doc')
        self.assertTrue(result['ok'])
        self.assertEqual(self.reads, 1)
        self.assertIn('NEWEST_DOC_LINE', self.text(result))

    def test_fleet_part_is_apart_and_its_failure_leaves_the_document(self):
        value = self.button()
        fleet, _ = self.popup(status=value, part='fleet')
        self.assertTrue(fleet['ok'])
        self.assertIn('FLEET_STATUS_LINE', self.text(fleet))
        self.assertNotIn('title', fleet)
        self.assertEqual(self.reads, 0)           # Fleet's part has no use for the document's value
        self.vm_fail = True
        failed, _ = self.popup(status=value, part='fleet')
        self.assertFalse(failed['ok'])
        doc, _ = self.popup(status=value, part='doc')
        self.assertTrue(doc['ok'])
        self.assertIn('NEWEST_DOC_LINE', self.text(doc))

    def test_a_document_that_cannot_be_read_answers_failure(self):
        """``read_text`` giving nothing (an I/O error, a changed document): the doc part says so; no `?` row."""
        value = self.button()
        with mock.patch.object(self.status, 'read_text', return_value=(None, False)):
            result, _ = self.popup(status=value, part='doc')
        self.assertEqual(result, {'ok': False, 'reason': 'doc-unreadable'})
        again, _ = self.popup(status=value, part='doc')       # not kept: the next opening reads it
        self.assertTrue(again['ok'])
        self.assertIn('NEWEST_DOC_LINE', self.text(again))

    def test_the_parts_make_the_whole(self):
        value = self.button()
        whole, _ = self.popup(status=value)
        head, _ = self.popup(status=value, part='fleet')
        doc, _ = self.popup(status=value, part='doc')
        self.assertEqual(self.text(whole), self.text(head) + ('\n' if self.text(head) else '') + self.text(doc))
        self.assertEqual(doc['title'], whole['title'])

    def test_a_claim_names_no_place_outside_the_root(self):
        value = self.button()
        outside = Path(self.temporary.name) / 'outside'
        outside.mkdir(exist_ok=True)
        (outside / '현황.md').write_text('# OUTSIDE_SECRET\n')
        (self.project / 'notes.txt').write_text('NOT_A_STATUS_DOCUMENT')
        for path in (str(outside / '현황.md'), str(self.project / 'notes.txt'), '현황.md', value['path'] + '\0'):
            self.assertIsNone(self.status.held(str(self.project), dict(value, path=path)), path)
        self.assertIsNotNone(self.status.held(str(self.project), value))
        result, _ = self.popup(status=dict(value, path=str(outside / '현황.md')), part='doc')
        self.assertNotIn('OUTSIDE_SECRET', self.text(result))
        self.assertEqual(self.reads, 1)           # it read the root's own value instead

    def test_a_claim_on_a_campaign_page_is_held_like_the_older_names(self):
        """The button's value naming a campaign's ``campaign.md`` is taken as it is (the popup reads no more)."""
        value = self.button()
        claim = dict(value, path=str(Path(value['path']).parent / 'campaign.md'))
        held = self.status.held(str(self.project), claim)
        self.assertIsNotNone(held)
        self.assertEqual(held['path'], claim['path'])

    def test_a_request_that_names_no_part_is_refused(self):
        result, _ = self.popup(part='everything')
        self.assertEqual(result, {'ok': False, 'reason': 'invalid-status'})


# -- Part B: the real host, a private PTY -------------------------------------------------------------

FAKE_NATIVE = r"""
import json,os,socket,sys,time,tty
harness,sid=sys.argv[1],sys.argv[2]
raw=open('/proc/self/stat').read();start=raw.rsplit(') ',1)[1].split()[19]
req={'op':'event','event':'start','harness':harness,'sid':sid,'pid':os.getpid(),'start':start,
     'token':os.environ['HEARTING_SHELL_TOKEN'],'seq':time.monotonic_ns()//1000}
with socket.socket(socket.AF_UNIX) as c:
    c.settimeout(5);c.connect(os.environ['HEARTING_SHELL_SOCKET']);c.sendall((json.dumps(req)+'\n').encode());c.recv(8192)
tty.setraw(0)
print('\x1b[2J\x1b[HREADY_'+harness+'\r\n❯ \r\n',end='',flush=True)
while True:
    data=os.read(0,65536)
    if not data:break
    print('\x1b[2J\x1b[HREADY_'+harness+'\r\n❯ '+data.decode(errors='replace')[-40:]+'\r\n',end='',flush=True)
"""

LAUNCHER = r"""
const fs=require('node:fs');
const cfg=JSON.parse(fs.readFileSync(process.env.LOOP_CONFIG,'utf8'));
if(process.argv.some(arg=>arg.endsWith('/session-shell/host.cjs'))){
 process.env.HEARTING_SHELL_PYTHON=cfg.backend;
 process.on('uncaughtException',error=>fs.appendFileSync(cfg.diagnostic,String(error?.stack||error)+'\n'));
}
"""

# The backend as installed. What a real one would read from this machine is a fixture (Fleet's collection, the
# questions, the requests); the status value is the real one over the case's synthetic root. `control/` holds
# the case's switches (a file's presence, or its number), `log` what each read did and when.
BACKEND = r"""#!{python}
import json,os,sys,time
sys.path.insert(0,{utilities!r});sys.path.insert(0,{tools!r})
import session_shell as m
from fleet import session_tags, session_status
OWN={sid!r}
session_tags.assigned_tag=lambda harness,sid:'e1' if sid==OWN else None
C={control!r}
def flag(name):return os.path.exists(C+'/'+name)
def number(name):
    try:return float(open(C+'/'+name).read())
    except (OSError,ValueError):return 0.0
def note(kind):
    with open(C+'/log','a') as f:f.write(json.dumps([kind,os.getpid(),time.time()])+'\n')
def vm(harness,sid,kind):
    note('vm')
    time.sleep(number('vm-delay'))
    if flag('vm-fail'):raise RuntimeError('fleet collection failed')
    from fleet.explorer.view_model import ExplorerViewModel
    return ExplorerViewModel.from_mapping(json.load(open({vm!r})))
m._popup_view_model=vm
m.session_questions=lambda harness,sid,**_kw:[]
m._request_views=lambda harness,sid,now,errors=None,**_kw:([],[])
real_read=session_status.read
def read(cwd,routes=(),now=None):
    note('read-start')
    time.sleep(number('read-delay'))
    if flag('read-crash'):
        note('read-end');os._exit(3)
    try:return real_read(cwd,routes,now)
    finally:note('read-end')
session_status.read=read
real_text=session_status.read_text
def text(path):
    if flag('doc-fail'):return (None, False)
    return real_text(path)
session_status.read_text=text
# (11-26, panel B: with `messages` in the control folder this session has sent one message, so the panel's MESSAGES part stands)
real_sent=m._sent_peer_messages
def sent(sid):
    if flag('messages'):
        return ([{{'to':{{'harness':'codex','session_id':'peer-x','name':'peer'}},'kind':'report','summary':'BL_MSG_ONE 같이 볼 일',
                  'at':time.time()-60,'status':'received','message_id':'m-x'}}],[])
    return real_sent(sid)
m._sent_peer_messages=sent
raise SystemExit(m._backend())
"""

DRIVER = r"""
const fs=require('node:fs');
const pty=require('node-pty'),{Terminal}=require('@xterm/headless'),{Unicode11Addon}=require('@xterm/addon-unicode11');
const cfg=JSON.parse(fs.readFileSync(process.env.LOOP_CONFIG,'utf8'));
let cols=160,rows=40;
const term=new Terminal({cols,rows,allowProposedApi:true,scrollback:0});
term.loadAddon(new Unicode11Addon());term.unicode.activeVersion='11';
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
const child=pty.spawn(cfg.python,[cfg.entry,cfg.harness,cfg.python,cfg.fake,cfg.harness,cfg.sid],{cols,rows,cwd:cfg.project,
  env:{...process.env,TERM:'xterm-256color',NODE_OPTIONS:'--require '+cfg.launcher}});
// The host draws each panel or popup frame inside synchronized output (`ESC[?2026h` … `ESC[?2026l`, host.cjs), and a
// terminal shows such a frame only once it is whole; a read between two PTY reads of one frame saw half of it.
let framing=false,arrived=0,tail='';
const take=d=>{arrived++;term.write(d);const t=tail+d,open=t.lastIndexOf('\x1b[?2026h'),shut=t.lastIndexOf('\x1b[?2026l');
  if(open>=0||shut>=0)framing=open>shut;tail=t.slice(-7);};
child.onData(take);
const flush=()=>new Promise(r=>term.write('',r));
// Every byte that arrived is parsed and no frame is open (one that never closes is read as it stands after 2 s).
const whole=async()=>{for(let i=0;i<400;i++){const n=arrived;await flush();if(!framing&&n===arrived)return;await sleep(5);}};
const cellsOf=y=>{const line=term.buffer.active.getLine(y),out=[];for(let x=0;x<cols;x++){const c=line?.getCell(x);out.push(!c?' ':c.getWidth()===0?'':c.getChars()||' ');}return out;};
const screen=async()=>{await whole();return Array.from({length:rows},(_,y)=>cellsOf(y).join('').trimEnd());};
const at=async needle=>{await whole();for(let y=0;y<rows;y++){const c=cellsOf(y),where=[];let text='';
  c.forEach((ch,x)=>{for(const _ of ch)where.push(x);text+=ch;});const m=needle instanceof RegExp?needle.exec(text):null,i=needle instanceof RegExp?(m?m.index:-1):text.indexOf(needle);if(i>=0)return {x:where[i],y};}return null;};
// A press aims at the layout the host will hit-test when it reads the press, which may be one redraw
// past the screen scanned here (after a popup closes the panel settles a few rows lower within a
// frame or two): take the spot only once two scans a poll apart agree, never a transient row.
const stillAt=async needle=>{let spot=await at(needle);for(let i=0;i<400&&spot;i++){await sleep(50);const next=await at(needle);if(next&&next.x===spot.x&&next.y===spot.y)return spot;spot=next;}return spot;};
const until=async(test,what,ms=20000)=>{const began=Date.now();while(Date.now()-began<ms){const s=await screen();if(test(s))return {s,ms:Date.now()-began};await sleep(25);}
  throw Error('never '+what+'\n'+(await screen()).join('\n'));};
const has=word=>s=>s.some(line=>word instanceof RegExp?word.test(line):line.includes(word));
// 11-21: the STATUS head stands under the REPO group (` STATUS +N        ›`), the panel's only drawing of the status.
const hasButton=s=>s.some(line=>/STATUS(?: \+\d+)? +/.test(line));   // (11-26, panel B: beside the native area the head says the whole count, `STATUS 5 ›`)
const press=async(x,y,ms=100)=>{child.write(`\x1b[<0;${x+1};${y+1}M\x1b[<0;${x+1};${y+1}m`);await sleep(ms);};
const key=async(bytes,ms=250)=>{child.write(bytes);await sleep(ms);};
// A key, then the screen it leads to: the host redraws once it has read the key, so the wait ends the moment `test`
// holds, never after a fixed time (11-26/11-27 CI: 400 ms after Enter on a loaded runner, the detail was not drawn yet).
const step=async(bytes,test,what)=>{child.write(bytes);return (await until(test,what)).s;};
const box=s=>{const top=s.findIndex(l=>l.includes('╭─')&&l.includes('✕ ─╮'));if(top<0)return null;
  const left=[...s[top]].indexOf('╭'),bottom=s.findIndex((l,i)=>i>top&&[...l][left]==='╰'&&l.includes('╯'));
  if(bottom<0)return null;   // (a popup whose bottom line is not drawn yet is no box yet: every wait reads it as "not yet")
  return {top,bottom,left,rows:s.slice(top,bottom+1).map(l=>l.slice(left))};};
const popupHas=word=>s=>{const b=box(s);return !!b&&b.rows.some(l=>l.includes(word));};
const place=s=>{const m=(box(s)?box(s).rows.join('\n'):'').match(/(\d+)\/(\d+) · /);return m?[+m[1],+m[2]]:null;};
const body=s=>{const b=box(s);return b?b.rows.slice(1,-1).map(l=>l.replace(/^│\s?/,'').replace(/\s*│.*$/,'').trim()):[];};
const log=()=>{try{return fs.readFileSync(cfg.control+'/log','utf8').split('\n').filter(Boolean).map(l=>JSON.parse(l));}catch{return [];}};
const count=kind=>log().filter(e=>e[0]===kind).length;
const control=(name,value='')=>fs.writeFileSync(cfg.control+'/'+name,String(value));
const drop=name=>{try{fs.unlinkSync(cfg.control+'/'+name);}catch{}};
const write=(file,value)=>{fs.writeFileSync(file+'.new',value,{mode:0o600});fs.renameSync(file+'.new',file);};
const rename=async title=>{const cache=JSON.parse(fs.readFileSync(cfg.cache,'utf8'));cache.observed_at=Date.now()/1000;
  cache.route_panels[cfg.key][0].title=title;write(cfg.cache,JSON.stringify(cache));};
// 11-21: the press that opens the popup stands on the STATUS head under the REPO group.
// 12-01: STATUS, BACKLOG and MEM live in the records tab, MESSAGES in the requests tab: a press on the tab's name, on the tab row under NOW.
// 12-02: the names follow the screen language (`Work │ Talk │ Records` on an English one): the press finds the name in either.
const TAB_EN={'작업':'Work','소통':'Talk','기록':'Records'};
const tab=async name=>{await until(has(/(작업|Work)( \d+)? │ (소통|Talk).*│ (기록|Records)/),'the tab row');const spot=name==='작업'?await stillAt(/(작업|Work)( \d+)? │/):await stillAt(new RegExp('│ ('+name+'|'+TAB_EN[name]+')'));await press(spot.x+(name==='작업'?1:2),spot.y,0);};
const opened=async()=>{const spot=await stillAt('STATUS');await press(spot.x+2,spot.y,0);};
// (closed: the popup's top line is gone; a box whose bottom line went first is not closed yet)
const close=async()=>{await key('\x1b',300);await until(s=>!s.some(l=>l.includes('╭─')&&l.includes('✕ ─╮')),'closed');};
const edit=(from,to)=>fs.writeFileSync(cfg.doc,fs.readFileSync(cfg.doc,'utf8').replace(from,to));
const checks={};
(async()=>{try{
  if(cfg.scenario==='open'){
    // The button's read is slow (a scan of a slow disk); Fleet's collection is slower still.
    control('read-delay',1.5);control('vm-delay',4);
    // The button stands once a read has ended; wait for that (no read under way), not a fixed time.
    await tab('기록');await until(hasButton,'the button');await until(()=>count('read-start')>=1&&count('read-end')>=count('read-start'),'the first read ended');
    const r0=count('read-start'),v0=count('vm');
    // 100 paints: no read. The count is taken once the typed letters stand on the panel (the paints reached it).
    for(let i=0;i<100;i++){child.write('a');await sleep(10);}
    await until(has(/❯ a+/),'the paints on the panel');checks.reads_after_paints=count('read-start')-r0;
    // The press: the document stands under a second; Fleet's lines are not there yet.
    const began=Date.now();await opened();
    let r=await until(popupHas('NEWEST_DOC_LINE'),'the document in the popup');
    checks.doc_ms=Date.now()-began;checks.fleet_early=popupHas('FLEET_STATUS_LINE')(r.s);
    checks.popup_reads=count('read-start')-r0;
    // Closed and opened again while Fleet's collection is still out: the document stands under a second
    // (the document part lets the table's place go when it ends) and the collection is not asked again.
    const r2=count('read-start');
    await until(()=>count('vm')>=v0+1,'Fleet\'s collection started');      // its start is in the log before the count
    const v3=count('vm');await close();
    const reopened=Date.now();await opened();
    await until(popupHas('NEWEST_DOC_LINE'),'the document on reopening');checks.reopen_doc_ms=Date.now()-reopened;
    checks.reopen_doc_reads=count('read-start')-r2;checks.reopen_doc_vm=count('vm')-v3;
    // Reading on while Fleet's part is out: the line at the top stays when Fleet's lines come in above it.
    await key('\x1b[6~',300);r=await until(s=>!!place(s),'the place');
    const topBefore=body(await screen())[0],placeBefore=place(await screen());
    r=await until(s=>{const p=place(s);return p&&placeBefore&&p[1]>placeBefore[1];},'Fleet\'s lines arrived',15000);
    checks.fleet_ms=Date.now()-began;checks.vm_started=count('vm')-v0;checks.top_before=topBefore;checks.top_after=body(r.s)[0];
    checks.place=[placeBefore,place(r.s)];
    await key('\x1b[5~',300);await step('\x1b[5~',popupHas('FLEET_STATUS_LINE'),'Fleet\'s head line after PgUp');
    checks.head_visible=true;
    checks.first_body=body(await screen())[0];
    await close();
    // Closed and opened again at once: the rows read last, no read.
    const r1=count('read-start'),v1=count('vm');await opened();
    await until(popupHas('FLEET_STATUS_LINE'),'the rows read last');await sleep(300);
    checks.reopen_reads=count('read-start')-r1;checks.reopen_vm=count('vm')-v1;
    await close();
    // Fleet's collection fails: the document stands, no lines above it; not kept, so the next opening reads again.
    control('vm-delay',0);control('vm-fail');
    edit('- 다음 일','- CHANGED_A 바뀐 줄');await sleep(2500);       // the watch event: the value is read again
    const v2=count('vm');await opened();
    await until(popupHas('CHANGED_A'),'the changed document');await sleep(500);
    checks.fail_head=popupHas('FLEET_STATUS_LINE')(await screen());checks.fail_vm=count('vm')-v2;
    await close();drop('vm-fail');
    await opened();r=await until(popupHas('FLEET_STATUS_LINE'),'Fleet\'s lines on the next opening');
    checks.next_vm=count('vm')-v2;
    await close();
    // The document's read fails: Fleet's word, dim, never an empty popup; the next opening reads it.
    edit('CHANGED_A','CHANGED_B');await sleep(2500);
    control('doc-fail');await opened();
    r=await until(popupHas(cfg.unreadable),'the unreadable word');checks.unread_frame=box(r.s).rows;
    await close();drop('doc-fail');await opened();
    r=await until(popupHas('CHANGED_B'),'the document on the next opening');checks.after_unread=true;
    await close();
  }
  if(cfg.scenario==='crash'){
    // The button's first read dies (a worker that exits): no button, then the next projection event asks again.
    control('read-delay',1.2);control('read-crash');
    await until(has('READY_'+cfg.harness),'the panel');await tab('기록');
    // The first read's own end in the log (its worker exits right after it), not a fixed wait.
    await until(()=>count('read-end')>=1,'the first read ended');
    checks.button_after_crash=hasButton(await screen());checks.reads_failed=count('read-end');
    // Events while a read is under way: it asks again once it ends, never beside it.
    const started=count('read-start'),ended=count('read-end');
    // 12-01: the route's title stands in the work tab; the head of the status, in the records tab.
    await tab('작업');
    for(const title of ['표 하나','표 둘','표 셋']){await rename(title);await until(has(title),'the route renamed '+title);await sleep(250);}
    await tab('기록');
    // One of those events asked again, and that read ends in the log: wait for it, not a fixed wait.
    await until(()=>count('read-start')>started||count('read-end')>ended,'the events asked again');
    await until(()=>count('read-end')>=count('read-start'),'the read after the events ended');
    checks.reads_failing=count('read-start');
    const events=log().filter(e=>e[0]==='read-start'||e[0]==='read-end').sort((a,b)=>a[2]-b[2]);
    let live=0,most=0;for(const e of events){live+=e[0]==='read-start'?1:-1;most=Math.max(most,live);}
    checks.most_at_once=most;
    // The disk answers again: the next event gives the button.
    drop('read-crash');drop('read-delay');await rename('表 넷');
    await until(hasButton,'the button after the read works again');checks.button_after=true;
    // That read's end is in the log before the quiet stretch is counted (no read is left under way).
    await until(()=>count('read-end')>=count('read-start'),'the button read ended');
    const r0=count('read-start');await sleep(800);checks.reads_when_quiet=count('read-start')-r0;
  }
  if(cfg.scenario==='width'){
    // Fleet's lines are slow and the window narrows while they are out: rows laid out at the old width are
    // not kept as the new width's; the popup opened again stands with its document, then the new width's lines.
    control('read-delay',0);control('vm-delay',3);
    await tab('기록');await until(hasButton,'the button');await sleep(300);
    await opened();await until(popupHas('NEWEST_DOC_LINE'),'the document');
    const v0=count('vm');
    cols=110;term.resize(cols,rows);child.resize(cols,rows);await sleep(300);
    // The old width's collection comes back and is not this width's: the popup asks once more for the new width.
    await until(()=>count('vm')>=v0+2,'the new width asked',15000);
    await close();
    const began=Date.now();await opened();
    await until(popupHas('NEWEST_DOC_LINE'),'the document on reopening');await sleep(600);
    checks.width_doc_ms=Date.now()-began;
    checks.width_old_lines=popupHas('W01')(await screen());     // the old width's rows must not stand
    await until(popupHas('W01'),'the new width\'s lines',15000);checks.width_new_lines=true;
    const v1=count('vm');await close();await opened();
    await until(popupHas('W01'),'the rows read last at this width');
    checks.width_reopen_vm=count('vm')-v1;
    await close();
  }
  if(cfg.scenario==='backlog'){
    // 11-21: the BACKLOG part under the REPO group (its head and its first three items, `+N` for the rest); a press on an item opens the BACKLOG popup
    // standing on it; the group of this window's campaign is open on top and the others are folded; an item with detail opens under its row.
    // 11-26 (panel B): the items are the ones the person ranked (`priority:`), three at most; the head `BACKLOG +N · Discuss n ›`.
    // (12-02: the records tab's head counts the topics and the jobs, `BACKLOG 1 · 6 ›`.)
    await tab('기록');await until(s=>s.some(l=>/BACKLOG \d+ · \d+ +/.test(l)),'the BACKLOG head');
    const panel=await screen();
    checks.head=panel.find(l=>/BACKLOG \d+ · /.test(l));checks.items=panel.filter(l=>/BL_ITEM|BL_OTHER_ITEM/.test(l)).length;
    checks.ranked=panel.filter(l=>l.includes('BL_TOPIC')).length;   // (a title is cut at the panel's width)
    checks.status_head=panel.some(l=>/STATUS(?: \+\d+)? +/.test(l));
    const spot=await at('BL_TOPIC');await press(spot.x,spot.y,0);
    let r=await until(popupHas('BL_ITEM_ONE'),'the BACKLOG popup');
    const b=box(r.s);checks.title=b.rows[0];checks.band=b.rows.at(-1);
    checks.stands=body(r.s).some(l=>l.startsWith('▶ ')&&l.includes('BL_TOPIC'));
    r={s:await step('k',popupHas('[Kind]'),'individual jobs grouped by kind')};
    checks.other_folded=body(r.s).some(l=>l.includes('▸')&&l.includes('TBD 2'));
    checks.other_hidden=!popupHas('BL_OTHER_ITEM')(r.s);
    const chosen=s=>body(s).find(l=>l.startsWith('▶ '))||'';
    // ↑/↓ move the chosen line: each move is waited for before the next key.
    const move=async bytes=>{const was=chosen(await screen());return step(bytes,s=>chosen(s)!==was,'the chosen line moved by '+JSON.stringify(bytes));};
    // Typed as a person types: each letter stands in the finder's line before the next one.
    const type=async(line,text)=>{for(let n=1;n<=text.length;n++)await step(text[n-1],popupHas(line+text.slice(0,n)),'"'+text.slice(0,n)+'" typed');};
    r=await step('\r',popupHas('BL_DETAIL_NOTE'),'the detail under the item');checks.detail=true;
    r=await step('\r',s=>!!box(s)&&!popupHas('BL_DETAIL_NOTE')(s),'the detail closed');checks.detail_closed=true;
    for(let i=0;i<4;i++)await move('\x1b[B');
    r=await step('\r',popupHas('BL_OTHER_ITEM'),'the folded group opened');checks.group_opened=true;
    // PgDn/PgUp move the chosen line (the window follows): to the end of what there is, and back to the first line (11-26: the board's first group head).
    r=await step('\x1b[6~',s=>chosen(s).includes('full document'),'PgDn to the end');checks.pgdn_end=true;
    r=await step('\x1b[5~',s=>chosen(s).includes('FIX 4'),'PgUp to the first line');checks.pgup_top=true;
    // 11-26 (scheme A): the board's own keys, typed as a person types them. `t` shows the Discuss items only, and Esc undoes that, not the popup.
    r=await step('t',s=>popupHas('state Discuss')(s)&&popupHas('showing 1 of 6')(s)&&body(s).some(l=>/Discuss +BL_ITEM_ONE/.test(l))&&!popupHas('BL_ITEM_TWO')(s),'the Discuss items');checks.discuss=true;
    // (each Esc is waited for by its own screen: the next key is not read as Alt+key)
    r=await step('\x1b',s=>!!box(s)&&popupHas('showing 6 ·')(s)&&!popupHas('state Discuss')(s),'the filter undone by Esc');checks.esc_filter=true;
    // `a`, `d`, `k`: grouped by area (case and blanks folded: `Panel` and `panel` are one group), by date, and by kind again.
    r=await step('a',s=>popupHas('[Area]')(s)&&popupHas('Panel 2')(s)&&popupHas('No area 4')(s),'grouped by area');checks.area=true;
    r=await step('d',s=>popupHas('[Date]')(s)&&popupHas('2026-11-20 1')(s)&&popupHas('No date 5')(s),'grouped by date');checks.date=true;
    r=await step('k',s=>popupHas('[Kind]')(s)&&popupHas('FIX 4')(s),'grouped by kind');checks.kind=true;
    // `/` finds a title: the keys typed are the finder's (the `t` and `e` of "three" neither filter nor do anything else); Korean is typed whole.
    await step('/',popupHas('/ Title:'),'the finder');await type('/ Title: ','three');checks.typing=true;
    r=await step('\r',s=>popupHas('find Title "three"')(s)&&/BL_ITEM_THREE/.test(chosen(s))&&!popupHas('BL_ITEM_TWO')(s)&&!popupHas('state Discuss')(s),'the title found');checks.find=true;
    await step('\x1b',s=>!!box(s)&&!popupHas('find Title')(s),'the find undone by Esc');
    await step('/',popupHas('/ Title:'),'the finder again');await step('셋째',popupHas('/ Title: 셋째'),'the Korean typed');
    r=await step('\r',s=>popupHas('find Title "셋째"')(s)&&/BL_ITEM_THREE/.test(chosen(s)),'the Korean title found');checks.find_korean=true;
    // `/` then Tab finds an area's name.
    await step('\x1b',s=>!!box(s)&&!popupHas('find Title')(s),'the Korean find undone by Esc');
    await step('/',popupHas('/ Title:'),'the finder for an area');await step('\t',popupHas('/ Area:'),'the area finder');await type('/ Area: ','PANEL');
    r=await step('\r',s=>popupHas('find Area "PANEL"')(s)&&popupHas('BL_ITEM_ONE')(s)&&popupHas('BL_ITEM_TWO')(s)&&!popupHas('BL_ITEM_THREE')(s),'the area found');checks.find_area=true;
    // Home and End: the first and the last item of the view (End opens the folded TBD group the last item is in).
    await step('\x1b',s=>!!box(s)&&!popupHas('find Area')(s),'the area find undone by Esc');
    r=await step('\x1b[F',s=>/BL_LOOSE/.test(chosen(s)),'End');checks.end=true;
    r=await step('\x1b[H',s=>/BL_ITEM_ONE/.test(chosen(s)),'Home');checks.home=true;
    await step('\x1b[C',s=>{const x=box(s);return !!x&&x.rows[0].includes('ROUTE');},'the next section after BACKLOG');checks.next_section=true;
    await step('\x1b[D',s=>{const x=box(s);return !!x&&x.rows[0].includes('BACKLOG');},'BACKLOG again by ←');checks.back=true;
    await close();
    // 11-26 (panel B): the presses of the new rows, in the real host. The BACKLOG head opens the board; the MESSAGES head (a message is one row,
    // its time at the right end) opens the MESSAGES popup; the STATUS head is one row and opens the status popup (`opened`, the other scenarios).
    {const spot=await at(/BACKLOG \d+ · \d+/);await press(spot.x+2,spot.y,0);r=await until(popupHas('BL_ITEM_ONE'),'the board from the BACKLOG head');
     checks.backlog_head=box(r.s).rows[0].includes('BACKLOG');await close();}
    // 12-01: MESSAGES stands in the requests tab, beneath the requests box.
    await tab('소통');
    await until(has('BL_MSG_ONE'),'the message in the requests tab');
    {const s=await screen();checks.message_row=s.find(l=>l.includes('BL_MSG_ONE'))||'';}
    {const spot=await at(/MESSAGES(?: \+\d+)? +/);await press(spot.x+2,spot.y,0);r=await until(s=>{const x=box(s);return !!x&&x.rows[0].includes('MESSAGES');},'the MESSAGES popup from its head');
     checks.messages_head=popupHas('BL_MSG_ONE')(r.s);await close();}
    await tab('기록');await until(s=>s.some(l=>/BACKLOG \d+ · \d+ +/.test(l)),'the records tab again');
    // 12-01: the REPO row no longer carries the STATUS and BACKLOG buttons, in a short window too; the heads stay in the records tab.
    rows=16;term.resize(cols,rows);child.resize(cols,rows);await sleep(300);
    {const s=await screen();checks.repo_row=s.find(l=>/│ +REPO /.test(l))||'';checks.repo_row_buttons=/REPO .*›/.test(checks.repo_row);}
    checks.folded_backlog=true;
    {const spot=await at(/STATUS(?: \+\d+)? +/);if(spot){await press(spot.x+2,spot.y,0);await until(s=>{const x=box(s);return !!x&&x.rows[0].includes('STATUS');},'the status popup from the STATUS head');checks.folded_status=true;await close();}}
    rows=40;term.resize(cols,rows);child.resize(cols,rows);await sleep(300);
  }
  if(cfg.scenario==='mem'){
    // 11-20: the MEM section's records are one row each (12-02: up to two); a press on a record opens the MEM popup (the MESSAGES popup's frame and keys) on it.
    // STATUS, BOARD and BACKLOG arrive together from askStatus and move MEM down
    // three rows. Two identical scans before that read finishes can both be stale.
    const records=async()=> (await until(s=>!box(s)&&hasButton(s)&&has(/│ MEM +│/)(s)
      &&has('MEMREC_ONE')(s)&&has('MEMREC_TWO')(s),'the records tab with STATUS and both memories')).s;
    // Every popup lists MEM in its footer. Only the title identifies the open section. (12-22: a list, read from the store when it opens.)
    const memOpen=s=>box(s)?.rows[0].includes('MEM')&&popupHas('MEM_THIRD')(s),twoOpen=popupHas('│ MEMREC_TWO_BODY');
    await tab('기록');
    const panel=await records();
    checks.rows=panel.filter(l=>l.includes('MEMREC')).length;
    // (12-02: a record on up to two rows: the long one's second row ends in `…`, its end not there.)
    {const i=panel.findIndex(l=>l.includes('MEMREC_ONE'));checks.row_cut=i>=0&&(panel[i+1]||'').includes('…')&&!panel.some(l=>l.includes('MEMREC_ONE_END'));}
    const spot=await at('MEMREC_TWO');await press(spot.x,spot.y,0);
    let r=await until(s=>memOpen(s)&&twoOpen(s),'the MEM popup on the record, open',10000);
    const b=box(r.s);checks.title=b.rows[0];checks.foot=b.rows.at(-1);
    checks.chosen=body(r.s).find(l=>l.includes('▶'))||'';checks.day=body(r.s)[0];
    await close();
    // The head opens it too; ←→ walk the sections (MEM is the last).
    await records();
    const head=await at(/│ MEM +│/);await press(head.x+2,head.y,0);
    r=await until(memOpen,'the MEM popup from its head',10000);checks.head_first=body(r.s)[1];checks.head_open=twoOpen(r.s);
    await step('\x1b[D',s=>{const b=box(s);return !!b&&!b.rows[0].includes('MEM');},'a section before MEM');
    await step('\x1b[C',memOpen,'MEM again by →');checks.walk=true;
    await close();
  }
  fs.writeFileSync(cfg.result,JSON.stringify({checks}));
}catch(error){console.error(error.stack);process.exitCode=1;}
finally{try{child.write('\x1b');child.write('\x15');}catch{}await sleep(300);try{child.kill();}catch{}}
})();
"""


def route_row(rid, title):
    return {'id': rid, 'title': title, 'state': 'working', 'worker_stage': 'one-shot', 'shape': 'one-shot-owner',
            'stages': [{'name': 'one-shot', 'st': 'active'}], 'harness': 'claude', 'model': 'Opus 5.5', 'effort': 'high'}


class PanelPaintTargetsTest(unittest.TestCase):
    def test_press_uses_the_panel_on_screen_while_new_layout_is_prepared(self):
        # Hold displayLines' callback: the new layout exists but no new frame has been painted.
        script = r"""
const fs=require('fs'),vm=require('vm'),assert=require('assert');
const src=fs.readFileSync(process.argv[1],'utf8');
const cut=(a,b)=>src.slice(src.indexOf(a),src.indexOf(b,src.indexOf(a)));
const code=cut('function panelContent(){','function height(){')+
  cut('function rebuildDisplay() {','async function blockAction(')+
  cut('function panelMouse(code,x,y,release){','function displayReporter(');
const calls=[],shown=[{row:3,left:1,right:20,action:'popup:MEM'}],
  next=[{row:3,left:1,right:20,action:'popup:STATUS'}];
let held;
const c={panelHits:shown,panelHitsPlacement:'same',placement:()=> 'same',
 panelViewNow:()=>({rows:['new layout'],hits:next}),routeArea:null,routeScroll:0,
 popupNow:()=>null,relay:false,ended:false,fleetView:false,schedule(){},height:()=>10,
 rebuilding:false,rebuildPending:false,deliveryNote:()=>null,expanded:true,
 displayLines:(lines,height,done)=>{held=done;},
 geometry:()=>({side:true,folded:false,left:false,panelColumn:0}),panelRow:()=>0,panelColumns:()=>40,
 paste:false,dragging:false,settings:null,terminal:{modes:{mouseTrackingMode:'none'}},
 panelAction:action=>calls.push(action)};
vm.createContext(c);vm.runInContext(code,c);
c.rebuildDisplay();assert.equal(typeof held,'function');
c.panelMouse(0,3,4,false);
assert.deepStrictEqual(calls,['popup:MEM'],'press must target the layout still on screen');
"""
        result = subprocess.run(['node', '-e', script, str(ROOT / 'utilities/session-shell/host.cjs')],
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode, 0, result.stderr)


class PtyTest(unittest.TestCase):
    """Part B: the real host over a synthetic root."""

    @classmethod
    def setUpClass(cls):
        cls.node = shutil.which('node')
        if not cls.node or not shutil.which('npm'):
            raise unittest.SkipTest('native PTY dependency builder needs node/npm')
        cls.temporary = tempfile.TemporaryDirectory(prefix='hsfp-', dir='/tmp')
        cls.addClassCleanup(cls.temporary.cleanup)
        cls.root = Path(cls.temporary.name)
        spec = importlib.util.spec_from_file_location('shell_status_fast_isolation', ROOT / 'tools/run-tests.py')
        runner = importlib.util.module_from_spec(spec); sys.modules[spec.name] = runner; spec.loader.exec_module(runner)
        cls.env = runner.build_isolated_env(cls.root, repo_root=ROOT)
        cls.env['CLAUDE_CONFIG_DIR'] = str(cls.root / 'native-claude')
        cls.env['FLEET_NOW_LANG'] = 'ko'
        policy = Path(cls.env.get('XDG_CONFIG_HOME') or Path(cls.env['HOME']) / '.config') / 'hearting/session-shell.json'
        policy.parent.mkdir(parents=True, exist_ok=True)
        policy.write_text(json.dumps({'enabled': True, 'layout': 'side', 'side_width': 40, 'side_min_columns': 132}))
        policy.chmod(0o600)
        cls.env['npm_config_cache'] = str(cls.root / 'npm-cache')
        cls.env['npm_config_devdir'] = str(cls.root / 'node-gyp')
        cls.env['npm_config_userconfig'] = str(cls.root / 'npmrc'); (cls.root / 'npmrc').write_text('')
        sys.path[:0] = [str(ROOT / 'tools/install'), str(ROOT / 'utilities')]
        import session_shell_install
        with mock.patch.dict(os.environ, cls.env, clear=True):
            assets = session_shell_install.prepare_assets()
        cls.env['NODE_PATH'] = str(assets / 'node_modules')
        cache = Path(cls.env['XDG_STATE_HOME']) / 'hearting/human-waits'
        cache.mkdir(mode=0o700, parents=True, exist_ok=True); cache.chmod(0o700)
        cls.lock = os.open(cache / '.projection.lock', os.O_CREAT | os.O_RDWR, 0o600)
        cls.addClassCleanup(os.close, cls.lock)
        fcntl.flock(cls.lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        cls.fake = cls.root / 'native.py'; cls.fake.write_text(FAKE_NATIVE)
        cls.launcher = cls.root / 'launcher.cjs'; cls.launcher.write_text(LAUNCHER)
        cls.driver = cls.root / 'driver.cjs'; cls.driver.write_text(DRIVER)
        catalog = json.loads((ROOT / 'tools/i18n/messages.json').read_text())['messages']
        cls.unreadable = catalog['fleet.output.unreadable']['ko']

    def run_case(self, scenario):
        case = self.root / scenario; case.mkdir(mode=0o700)
        control = case / 'control'; control.mkdir()
        project, doc = make_root(case / 'tree')
        key = 'claude\0' + SID
        target = Path(self.env['XDG_STATE_HOME']) / 'hearting/human-waits/projection.json'
        value = json.loads(target.read_text()) if target.exists() else {
            'schema_version': 3, 'items': [], 'by_session': {}, 'total': 0, 'older': 0, 'complete': True,
            'route_panels': {}, 'route_status': {}, 'route_sessions': {}}
        value.update(observed_at=time.time())
        value['route_panels'][key] = [route_row('rt-b000000000000001', '현황 팝업 구현')]
        value['route_status'][key] = 'route 1 ⠏1'; value['route_sessions'][key] = time.time() + 3600
        target.write_text(json.dumps(value)); target.chmod(0o600)
        vm = case / 'vm.json'
        # The width case's line is long enough to be clipped at the popup's width: its tail tells the width it was read at.
        line = ' '.join('W%02d' % n for n in range(1, 41)) if scenario == 'width' else 'FLEET_STATUS_LINE'
        vm.write_text(json.dumps({'repos': [{'id': 'proj', 'name': 'proj', 'status': {
            'routes': 1, 'questions': 0, 'campaigns': [{'campaign': 'camp-000', 'line': line}], 'next': '다음 일'}}],
            'system': {}, 'routes': [], 'sessions': [{'tag': 'e1', 'repo_id': 'proj', 'harness': 'claude', 'state': 'idle',
                                                      'title': '이 창'}]}, ensure_ascii=False))
        if scenario == 'mem':
            # 11-20: two saved memory records (global, so any folder reads them); 12-22: in the case's own store, their save times in its
            # journal. A third is older than the five the panel holds: only the popup's own reading has it.
            journal = Path(self.env['XDG_STATE_HOME']) / 'agent-memory/write-events.jsonl'
            journal.parent.mkdir(parents=True, exist_ok=True)
            stamp = time.strftime('%Y-%m-%dT%H:%M:%S', time.localtime(time.time() - 300))
            journal.write_text('\n'.join(json.dumps({'ts': stamp, 'action': 'add', 'type': 'decision', 'tier': 'durable', 'scope': 'global',
                                                    'id': 'mem-%d' % n, 'snippet': snippet}) for n, snippet in enumerate((
                'MEMREC_ONE first record body line, which goes on and on so that the one row cuts it short of its end MEMREC_ONE_END',
                'MEMREC_TWO second record')) ) + '\n')
            today = time.strftime('%Y-%m-%d', time.localtime(time.time() - 300))
            kept = [('MEMREC_ONE first record body line, which goes on and on so that the one row cuts it short of its end MEMREC_ONE_END', today),
                    ('MEMREC_TWO second record\nMEMREC_TWO_BODY', today), *(('MEM_OLD %d' % n, '2026-01-02') for n in range(3)), ('MEM_THIRD', '2026-01-01')]
            store = Path(self.env['XDG_DATA_HOME']) / 'hearting/memory'; store.mkdir(parents=True, exist_ok=True)
            db = sqlite3.connect(str(store / 'memory.db'))
            db.execute('CREATE TABLE records (id, tier, scope, type, cwd_origin, created, updated, body, headline, topics, artifact_refs, status, injection_flag)')
            db.executemany("INSERT INTO records VALUES (?, 'durable', 'global', 'decision', '', ?, ?, ?, ?, '[]', '[]', 'active', 0)",
                           [('mem-%d' % n, day, day, text, text.split('\n')[0]) for n, (text, day) in reversed(list(enumerate(kept)))])
            db.commit(); db.close()
        if scenario == 'backlog':
            (control / 'messages').write_text('')
            # 11-21: a backlog document in the artifact root: this window's campaign group (the newest document's folder) first, another group folded.
            (case / 'tree' / '.agent_reports' / 'backlog.md').write_text(
                '# 시험용 백로그\n갱신 2026-11-21 11:02\n\n## 2026-02-11_camp-001\n- BL_OTHER_ITEM 다른 캠페인의 일\n\n'
                '## 2026-01-10_camp-000\n### BL_TOPIC\n- BL_ITEM_ONE 첫째 일\n  kind: fix\n  date: 2026-11-20\n  state: discuss\n  area: Panel\n  priority: 2\n  note: BL_DETAIL_NOTE 맥락\n'
                '- BL_ITEM_TWO 둘째 일\n  kind: Fix\n  area:  panel \n  priority: 1\n- BL_ITEM_THREE 셋째 일\n  kind: fix\n  priority: 3\n- BL_ITEM_FOUR 넷째 일\n  kind: fix\n  priority: 4\n\n'
                '## Unassigned\n- BL_LOOSE 캠페인 없는 일\n', encoding='utf-8')
        backend = case / 'backend'
        backend.write_text(BACKEND.format(python=sys.executable, utilities=str(ROOT / 'utilities'), tools=str(ROOT / 'tools'),
                                          sid=SID, vm=str(vm), control=str(control)))
        backend.chmod(0o700)
        config = {'harness': 'claude', 'sid': SID, 'key': key, 'python': sys.executable, 'fake': str(self.fake),
                  'entry': str(ROOT / 'utilities/session-shell/entry.py'), 'launcher': str(self.launcher),
                  'backend': str(backend), 'diagnostic': str(case / 'display-errors'), 'cache': str(target),
                  'project': str(project), 'result': str(case / 'result.json'), 'control': str(control),
                  'doc': str(doc), 'scenario': scenario, 'unreadable': self.unreadable}
        (case / 'config.json').write_text(json.dumps(config))
        env = dict(self.env, LOOP_CONFIG=str(case / 'config.json'))
        child = subprocess.Popen([self.node, str(self.driver)], env=env, cwd=project, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, text=True, start_new_session=True)
        try:
            _out, err = child.communicate(timeout=240)
        except subprocess.TimeoutExpired:
            os.killpg(child.pid, signal.SIGTERM); child.communicate(timeout=10); raise
        diagnostic = (case / 'display-errors').read_text() if (case / 'display-errors').exists() else ''
        self.assertEqual(child.returncode, 0, err + diagnostic)
        return json.loads((case / 'result.json').read_text())['checks']

    def test_the_popup_stands_at_once_and_is_never_empty(self):
        checks = self.run_case('open')
        print(json.dumps({'event': 'status-popup-fast-pty', 'campaigns': CAMPAIGNS, 'doc_ms': checks['doc_ms'],
                          'fleet_ms': checks['fleet_ms']}), flush=True)
        self.assertEqual(checks['reads_after_paints'], 0, checks)
        # The document under a second though the button's read takes 1.5 s and Fleet's collection 4 s;
        # Fleet's lines are not there yet, and the popup read nothing again.
        self.assertLess(checks['doc_ms'], 1000, checks)
        self.assertFalse(checks['fleet_early'], checks)
        self.assertEqual(checks['popup_reads'], 0, checks)
        self.assertEqual(checks['vm_started'], 1, checks)
        # Closed and opened again while Fleet's collection was still out: the document stood under a second,
        # and that collection was not asked again.
        self.assertLess(checks['reopen_doc_ms'], 1000, checks)
        self.assertEqual((checks['reopen_doc_reads'], checks['reopen_doc_vm']), (0, 0), checks)
        # Fleet's lines come in above it, and the line being read stays at the top of the popup.
        self.assertGreater(checks['fleet_ms'], 3000, checks)
        self.assertEqual(checks['top_before'], checks['top_after'], checks)
        self.assertGreater(checks['place'][1][1], checks['place'][0][1], checks)
        self.assertTrue(checks['head_visible'], checks)
        # Opened again at once: the rows read last, no read.
        self.assertEqual((checks['reopen_reads'], checks['reopen_vm']), (0, 0), checks)
        # Fleet's collection failed: the document stands, no lines above it, and the next opening reads again.
        self.assertFalse(checks['fail_head'], checks)
        self.assertEqual(checks['fail_vm'], 1, checks)
        self.assertEqual(checks['next_vm'], 2, checks)
        # The document's read failed: Fleet's word, dim, in the popup; the next opening reads it.
        self.assertTrue(any(self.unreadable in row for row in checks['unread_frame']), checks['unread_frame'])
        self.assertTrue(checks['after_unread'])

    def test_a_memory_record_is_up_to_two_rows_and_a_press_opens_the_mem_popup_on_it(self):
        checks = self.run_case('mem')
        self.assertEqual(checks['rows'], 2, checks)                      # each record's first row (12-02: up to two rows a record)
        self.assertTrue(checks['row_cut'], checks)                        # the long record's second row ends in `…`, its end is not there
        self.assertIn('MEM', checks['title'], checks)
        self.assertRegex(checks['chosen'], '▶ ◆ decision +MEMREC_TWO second record', checks)   # the popup stands on it, its body under it
        self.assertRegex(checks['day'], '(오늘|어제) 2 ─', checks)
        self.assertRegex(checks['head_first'], '▶ ◆ decision +MEMREC_ONE', checks)               # from the head: the top, nothing opened
        self.assertFalse(checks['head_open'], checks)
        self.assertTrue(checks['walk'], checks)

    def test_the_backlog_part_lists_three_items_and_its_popup_opens_on_the_one_pressed(self):
        checks = self.run_case('backlog')
        # 11-26 (panel B): the three the person ranked first, in that order (the fourth ranked and the unranked ones are `+N`); Discuss counts the document's.
        self.assertEqual(checks['items'], 0, checks)
        self.assertEqual(checks['ranked'], 1, checks)
        self.assertRegex(checks['head'], r'BACKLOG 1 · 6 +', checks)      # one topic, six jobs in the document (12-02: both counted)
        self.assertTrue(checks['status_head'], checks)
        self.assertIn('BACKLOG', checks['title'], checks)
        self.assertIn('╰─ STATUS · BOARD · BACKLOG · ', checks['band'], checks)   # (12-08: the memo board's part after STATUS)
        self.assertTrue(checks['stands'], checks)                                         # the popup stands on the item pressed
        self.assertTrue(checks['other_folded'] and checks['other_hidden'], checks)        # the FIX sort is open, the unsorted one folded
        self.assertTrue(checks['detail'] and checks['detail_closed'], checks)             # the indented lines under an item
        self.assertTrue(checks['group_opened'], checks)
        self.assertTrue(checks['pgdn_end'] and checks['pgup_top'], checks)                # PgDn/PgUp move the chosen line, not only the window
        self.assertTrue(checks['next_section'] and checks['back'], checks)
        # 11-26 (scheme A): the board's keys, in the real host over a pty
        for name in ('discuss', 'esc_filter', 'area', 'date', 'kind', 'typing', 'find', 'find_korean', 'find_area', 'end', 'home'):
            self.assertTrue(checks[name], (name, checks))
        # 11-26 (panel B): the BACKLOG head, the MESSAGES head (its message one row, the time at the right end, in the requests tab).
        # 12-01: the REPO row carries no STATUS/BACKLOG buttons any more; the STATUS head of the records tab opens the status popup.
        for name in ('backlog_head', 'messages_head', 'folded_backlog', 'folded_status'):
            self.assertTrue(checks[name], (name, checks))
        self.assertRegex(checks['message_row'], r'│  → peer BL_MSG_ONE .* \d\d[:-]\d\d │', checks)
        self.assertFalse(checks['repo_row_buttons'], checks)

    def test_a_late_fleet_part_of_another_width_is_not_kept(self):
        checks = self.run_case('width')
        print(json.dumps({'event': 'status-popup-fast-width', 'campaigns': CAMPAIGNS,
                          'doc_ms': checks['width_doc_ms'], 'old_lines': checks['width_old_lines']}), flush=True)
        # Opened again at the new width before its own lines are in: the old width's rows do not stand.
        self.assertFalse(checks['width_old_lines'], checks)
        self.assertTrue(checks['width_new_lines'], checks)
        # The lines read at this width are kept: opened again, no collection.
        self.assertEqual(checks['width_reopen_vm'], 0, checks)

    def test_a_failed_first_read_is_asked_again_one_worker_at_a_time(self):
        checks = self.run_case('crash')
        self.assertFalse(checks['button_after_crash'], checks)
        self.assertGreaterEqual(checks['reads_failed'], 1, checks)
        self.assertEqual(checks['most_at_once'], 1, checks)
        # A failure is asked again at the events, and by nothing else: a quiet panel reads nothing.
        self.assertGreaterEqual(checks['reads_failing'], 2, checks)
        self.assertTrue(checks['button_after'], checks)
        self.assertEqual(checks['reads_when_quiet'], 0, checks)


if __name__ == '__main__':
    unittest.main()
