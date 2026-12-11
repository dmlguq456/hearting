"""The memo board's `e` in the panel (12-08): the person's own editor on their copy of the board, over the whole window.

`e` in the BOARD popup asks the backend for the board (``board`` ``open``: made from the template the first time, with the person's
copy of it beside the board under its root) and opens ``$VISUAL`` (else ``$EDITOR``, else ``vi``) on the copy as Fleet's explorer
opens (``openFull``: every key the editor's, Ctrl+] too). When the editor ends well, a changed copy is saved (``board`` ``save`` with
the sign it was read with; no 12-second end, as the steward popup's save) and the popup opens again saying what came of it: the
stewards told, none to tell, only blank lines, nothing changed, or not saved because the board changed meanwhile (the copy stays and
its path is said). An editor that failed (`:cq`, none found) saves nothing; one that ended at once (a GUI editor that does not wait)
leaves the copy. `q` opens the questions board (the summary's shortcut).

The host's own code runs in a `vm` (its `boardEdit`, popup rows, popup keys, `closePopup` and `readAction`'s timer); the backend's
answers are canned (the backend is `tools/fleet/tests/test_session_board.py`'s) and each editor is a real `/bin/sh` run, no PTY.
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
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
HOST = ROOT / "utilities/session-shell/host.cjs"

from fleet.config import ui_text  # noqa: E402

NAMES = ("popup_board", "board_told", "board_no_steward", "board_notice_failed", "board_same", "board_changed", "board_failed",
         "board_unread", "board_blank", "board_quick", "board_editor_failed", "board_busy", "board_unwritten")

SCRIPT = r"""
const fs=require('node:fs'),vm=require('node:vm'),path=require('node:path'),cp=require('node:child_process'),assert=require('node:assert/strict');
const source=fs.readFileSync(process.argv[1],'utf8'),input=JSON.parse(fs.readFileSync(0,'utf8'));
const cut=(from,to)=>{const a=source.indexOf(from),b=source.indexOf(to,a);assert(a>=0&&b>a,from);return source.slice(a,b);};
const body=[cut('let boardEditing=false','// Footer is serialized'),cut('function tableRows(inner){','// The status popup is on its list screen'),
  cut('let tableTail=','function exact('),cut('function closePopup(){','// ←→: the next or previous')].join('\n');
// The chain's next step is waited for (the save asked, the note stood), never a fixed wait: under load the editor's real
// `/bin/sh` run and the promise steps take what they take, and a fixed settle misses them.
const until=(what,ready,ms=10000)=>new Promise((done,fail)=>{const end=Date.now()+ms;(function wait(){
  if(ready())return done();if(Date.now()>end)return fail(new Error('not settled: '+what));setTimeout(wait,4);})();});
let copies=0;
function host(lang,editor,wait=0){
  const c={Buffer,JSON,fs,path,require,clearTimeout,setTimeout,asked:[],answers:[],opened:[],full:[],table:null,relay:false,currentDelivery:null,
    fleetView:undefined,process:{env:{VISUAL:editor},cwd:()=>'/p'},labels:input.labels[lang],label:(n,f)=>c.labels[n]||f,queueDisplay(){},
    readAction(extra,op){c.asked.push({op,...extra});return new Promise(done=>c.answers.push(done));},
    openPopup(name){c.opened.push(name);c.table={kind:name,loaded:true,rows:[[{text:'# board'}]]};},
    // Fleet's full-window program, as the host opens it: here the editor runs to its end (no PTY), then `done` with its exit code.
    openFull(command,args,editor,done){c.full.push({command,args,editor});c.table=null;const run=cp.spawnSync(command,args,{stdio:'ignore'});
      setTimeout(()=>done(run.status),wait);return true;},
    listed:k=>k==='STATUS'||k==='BACKLOG'||k==='BOARD',statusListing:()=>false,blockAction(){},heldStop(){},actionLines:[],
    moveRow(){},moveSection(){},enterRow(){},boardOn:()=>false,popupBack:()=>false,block:{focused:false,escaped(){},leave(){}}};
  vm.createContext(c);vm.runInContext(body+';this.note=()=>boardNote;this.editing=()=>boardEditing;',c);return c;}
// The backend's `open`: the person's copy of the board beside it (here a scratch folder).
const opened=text=>{const copy=path.join(input.copies,'board-'+(copies++)+'.md');fs.writeFileSync(copy,text,{mode:0o600});
  return {ok:true,text,sign:'s1',path:'/p/.agent_reports/board.md',copy};};
// (12-10: what the edit came to stands on the popup's top row, over its rows, as `popupNow` puts it)
const rows=c=>[...(c.note()?[c.note(),'']:[]),...c.tableRows(40).map(r=>r.map(p=>p.text).join(''))];
const plain=v=>JSON.parse(JSON.stringify(v));
(async()=>{
  const out={};
  for(const lang of ['ko','en']){
    // `e` in the BOARD popup: the board and its copy, the editor on the copy, the changed copy saved with the sign it was read with.
    let c=host(lang,input.append,2100);c.table={kind:'BOARD',loaded:true,rows:[]};
    assert.equal(c.tableInput(Buffer.from('e')).length,0);
    assert.deepEqual(plain(c.asked.at(-1)),{op:'board',cwd:'/p',step:'open'});
    let o=opened('# 메모판\n');c.answers.shift()(o);await until('the editor ran and the save is asked',()=>c.answers.length>0);
    assert.deepEqual(plain([c.full[0].command,c.full[0].args,c.full[0].editor]),['/bin/sh',['-c',input.append+' "$1"','editor',o.copy],true]);
    assert.deepEqual(plain(c.asked.at(-1)),{op:'board',cwd:'/p',step:'save',sign:'s1',copy:o.copy});
    assert.equal(fs.readFileSync(o.copy,'utf8'),'# 메모판\n- 새 일\n');
    c.answers.shift()({ok:true,changed:1,stewards:3,lost:false});await until('the note stands',()=>!c.editing());
    out[lang+'_told']=rows(c)[0];assert.deepEqual(c.opened,['BOARD']);assert(!c.editing());
    // No steward to tell; only blank lines changed (stewards there, no one told); a notice not queued.
    for(const [name,answer] of [['none',{changed:1,stewards:0}],['blank',{changed:0,stewards:3}],['lost',{changed:2,stewards:3,lost:true}]]){
      c=host(lang,input.append);c.boardEdit();c.answers.shift()(opened('x\n'));await until('the save is asked',()=>c.answers.length>0);
      c.answers.shift()({ok:true,lost:false,...answer});await until('the note stands',()=>!c.editing());out[lang+'_'+name]=rows(c)[0];}
    // The board changed meanwhile: nothing written, the person's text kept in the copy whose path is said.
    c=host(lang,input.append);c.boardEdit();o=opened('x\n');c.answers.shift()(o);await until('the save is asked',()=>c.answers.length>0);
    c.answers.shift()({ok:false,reason:'changed',path:'/p/.agent_reports/board.md',copy:o.copy});await until('the note stands',()=>!c.editing());
    out[lang+'_changed']=rows(c)[0];out[lang+'_kept']=fs.readFileSync(o.copy,'utf8');out[lang+'_copy']=o.copy;
    // 12-09 (part 2): another write held the board (busy), and a board that could not be written, are said as such; the copy stays.
    for(const why of ['busy','board-unwritten']){
      c=host(lang,input.append);c.boardEdit();o=opened('x\n');c.answers.shift()(o);await until('the save is asked',()=>c.answers.length>0);
      c.answers.shift()({ok:false,reason:why,path:'/p/.agent_reports/board.md',copy:o.copy});await until('the note stands',()=>!c.editing());
      out[lang+'_'+why]=rows(c)[0].replace(o.copy,'<copy>');assert(fs.existsSync(o.copy));}
    // The editor left it as it was, after a while: nothing is saved and its copy goes.
    c=host(lang,'true',2100);c.boardEdit();o=opened('x\n');c.answers.shift()(o);await until('the note stands',()=>!c.editing());
    assert.equal(c.asked.length,1);out[lang+'_same']=rows(c)[0];assert(!fs.existsSync(o.copy));
    // The popup closed: its note goes with it.
    c.closePopup();c.table={kind:'BOARD',loaded:true,rows:[[{text:'# board'}]]};out[lang+'_after']=rows(c)[0];
    // An editor that ended at once with nothing written (a GUI editor that does not wait): nothing saved, the copy stays.
    c=host(lang,'true');c.boardEdit();o=opened('x\n');c.answers.shift()(o);await until('the note stands',()=>!c.editing());
    assert.equal(c.asked.length,1);out[lang+'_quick']=rows(c)[0];assert(fs.existsSync(o.copy));
    // An editor that failed: `:cq` after writing (exit 1) and none found (127). Nothing saved; a copy with a change stays.
    for(const [name,editor] of [['cq',input.cq],['missing','/nonexistent/editor-xyz']]){
      c=host(lang,editor);c.boardEdit();o=opened('x\n');c.answers.shift()(o);await until('the note stands',()=>!c.editing());
      assert.equal(c.asked.length,1);out[lang+'_'+name]=rows(c)[0];out[lang+'_'+name+'_copy']=fs.existsSync(o.copy);}
    // `q`: the questions board; another popup takes no `e`.
    c=host(lang,'true');c.table={kind:'BOARD',loaded:true,rows:[]};c.tableInput(Buffer.from('q'));assert.deepEqual(c.opened,['QUESTIONS']);
    c=host(lang,'true');c.table={kind:'STATUS',loaded:true,rows:[]};c.tableInput(Buffer.from('e'));assert.equal(c.asked.length,0);
  }
  // The save is waited for however long it takes (as the steward popup's); any other read keeps its 12 seconds.
  const timers=[];
  const r={JSON,Buffer,path,__dirname:'/h',actionWorker:undefined,process:{env:{HEARTING_SHELL_PYTHON:'x'}},queueProjection(){},checkRelease(){},binding:()=>({}),
    setTimeout:(f,ms)=>{timers.push(ms);return timers.length;},clearTimeout(){},
    cp:{spawn(){return {on(){},stdin:{on(){},end(){}},stdout:{setEncoding(){},on(){}},kill(){}};}}};
  vm.createContext(r);vm.runInContext(cut('function readAction(',"// The popup's own reader"),r);
  r.readAction({step:'save'},'board',true);out.save_timers=timers.splice(0);
  r.readAction({step:'open'},'board',true);out.open_timers=timers.splice(0);
  process.stdout.write(JSON.stringify(out));
})().catch(e=>{console.error(e);process.exit(1);});
"""


class BoardEdit(unittest.TestCase):
    def test_e_edits_the_copy_in_the_persons_editor_and_says_what_came_of_it(self):
        labels = {}
        for lang in ("ko", "en"):
            with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": lang}):
                labels[lang] = {name: ui_text("fleet.session_panel." + name) for name in NAMES}
        with tempfile.TemporaryDirectory(prefix="sbe-") as scratch:
            append, cq, copies = Path(scratch) / "append.sh", Path(scratch) / "cq.sh", Path(scratch) / "copies"
            append.write_text("#!/bin/sh\nprintf '%s\\n' '- 새 일' >> \"$1\"\n", encoding="utf-8")
            cq.write_text("#!/bin/sh\nprintf '%s\\n' '- 쓰다 만 줄' >> \"$1\"\nexit 1\n", encoding="utf-8")
            for script in (append, cq):
                script.chmod(0o755)
            copies.mkdir()
            done = subprocess.run(["node", "-e", SCRIPT, str(HOST)], capture_output=True, text=True, timeout=120,
                                  input=json.dumps({"labels": labels, "append": str(append), "cq": str(cq), "copies": str(copies)}))
        self.assertEqual(done.returncode, 0, done.stderr)
        out = json.loads(done.stdout)
        self.assertEqual([out["ko_" + k] for k in ("told", "none", "blank", "lost", "same", "cq", "missing")],
                         ["저장함 · 감독 3에게 알림", "저장함 · 받을 감독 없음", "저장함 · 빈 줄만 바뀌어 알리지 않음", "저장함 · 알림을 등록하지 못함",
                          "바뀐 것 없음", "편집기가 1(으)로 끝나 저장하지 않음", "편집기가 127(으)로 끝나 저장하지 않음"])
        self.assertEqual([out["en_" + k] for k in ("told", "none", "blank", "lost", "same", "cq", "missing")],
                         ["saved · told 3 steward(s)", "saved · no steward to tell", "saved · only blank lines changed, no one told",
                          "saved · a notice was not queued", "nothing changed", "the editor ended with 1 · nothing saved",
                          "the editor ended with 127 · nothing saved"])
        self.assertEqual(out["ko_changed"], "저장 안 함: 그 사이 판이 바뀜 · 고친 글: " + out["ko_copy"])
        self.assertEqual(out["en_changed"], "not saved: the board changed meanwhile · your text: " + out["en_copy"])
        self.assertEqual((out["ko_kept"], out["en_kept"]), ("x\n- 새 일\n", "x\n- 새 일\n"))
        self.assertEqual([out[lang + "_" + why] for lang in ("ko", "en") for why in ("busy", "board-unwritten")],
                         ["저장 안 함: 다른 쓰기가 판을 쥐고 있음 · 고친 글: <copy>", "저장 못 함: 판을 쓰지 못함 · 고친 글: <copy>",
                          "not saved: another write holds the board · your text: <copy>",
                          "not saved: the board could not be written · your text: <copy>"])
        self.assertTrue(out["ko_quick"].startswith("편집기가 바로 끝남 · 사본은 그대로: "), out["ko_quick"])
        self.assertTrue(out["en_quick"].startswith("the editor ended at once · your copy stays: "), out["en_quick"])
        self.assertEqual([out[lang + "_" + k + "_copy"] for lang in ("ko", "en") for k in ("cq", "missing")], [True, False, True, False])
        self.assertEqual((out["ko_after"], out["en_after"]), ("# board", "# board"))
        self.assertEqual((out["save_timers"], out["open_timers"]), ([], [12000]))


if __name__ == "__main__":
    unittest.main()
