"""The memo board's `e` in the panel (12-08): the person's own editor on a private copy of the board, over the whole window.

`e` in the BOARD popup asks the backend for the board (``board`` ``open``: made from the template the first time), writes it to a
private copy and opens ``$VISUAL`` (else ``$EDITOR``, else ``vi``) on it as Fleet's explorer opens (``openFull``: every key the
editor's, Ctrl+] too). When the editor ends, a changed copy is saved (``board`` ``save`` with the sign it was read with) and the popup
opens again saying what came of it: the stewards told, none to tell, nothing changed, or not saved because the board changed
meanwhile, the person's text kept in the copy whose path it names. `q` opens the questions board (the summary's shortcut).

The host's own code runs in a `vm` (its `boardEdit`, its popup rows and its popup keys); the backend's answers are canned (the
backend is `tools/fleet/tests/test_session_board.py`'s) and the editor is a real `/bin/sh` run of a small script, without a PTY.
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

NAMES = ("popup_board", "board_told", "board_no_steward", "board_notice_failed", "board_same", "board_changed", "board_failed", "board_unread")

SCRIPT = r"""
const fs=require('node:fs'),vm=require('node:vm'),path=require('node:path'),cp=require('node:child_process'),assert=require('node:assert/strict');
const source=fs.readFileSync(process.argv[1],'utf8'),input=JSON.parse(fs.readFileSync(0,'utf8'));
const cut=(from,to)=>{const a=source.indexOf(from),b=source.indexOf(to,a);assert(a>=0&&b>a,from);return source.slice(a,b);};
const body=[cut('let boardEditing=false','// Footer is serialized'),cut('function tableRows(inner){','// The status popup is on its list screen'),
  cut('let tableTail=','function exact('),cut('function closePopup(){','// ←→: the next or previous')].join('\n');
const settle=()=>new Promise(done=>setTimeout(done,30));
function host(lang,editor){
  const c={Buffer,JSON,fs,path,require,clearTimeout,setTimeout,asked:[],answers:[],opened:[],full:[],table:null,relay:false,currentDelivery:null,fleetView:undefined,
    process:{env:{VISUAL:editor},cwd:()=>'/p'},labels:input.labels[lang],label:(n,f)=>c.labels[n]||f,queueDisplay(){},
    readAction(extra,op){c.asked.push({op,...extra});return new Promise(done=>c.answers.push(done));},
    openPopup(name){c.opened.push(name);c.table={kind:name,loaded:true,rows:[[{text:'# board'}]]};},
    // Fleet's full-window program, as the host opens it: here the editor runs to its end at once (no PTY), then `done`.
    openFull(command,args,editor,done){c.full.push({command,args,editor});c.table=null;const run=cp.spawnSync(command,args,{stdio:'ignore'});
      assert.equal(run.status,0);setTimeout(done,5);return true;},
    listed:k=>k==='STATUS'||k==='BACKLOG'||k==='BOARD',statusListing:()=>false,blockAction(){},heldStop(){},actionLines:[],
    moveRow(){},moveSection(){},enterRow(){},boardOn:()=>false,popupBack:()=>false,block:{focused:false,escaped(){},leave(){}}};
  vm.createContext(c);vm.runInContext(body+';this.note=()=>boardNote;this.editing=()=>boardEditing;',c);return c;}
const rows=c=>c.tableRows(40).map(r=>r.map(p=>p.text).join(''));
const scratch=c=>c.full[0].args[3];
(async()=>{
  const out={};
  for(const lang of ['ko','en']){
    // `e` in the BOARD popup: the board read, a private copy in the editor, the changed copy saved with the sign it was read with.
    let c=host(lang,input.append);c.table={kind:'BOARD',loaded:true,rows:[]};
    assert.equal(c.tableInput(Buffer.from('e')).length,0);
    assert.deepEqual(c.asked.at(-1),{op:'board',cwd:'/p',step:'open'});
    c.answers.shift()({ok:true,text:'# 메모판\n',sign:'s1',path:'/p/.agent_reports/board.md'});await settle();
    const full=c.full[0];
    assert.deepEqual(JSON.parse(JSON.stringify([full.command,full.args.slice(0,3),full.editor])),['/bin/sh',['-c',input.append+' "$1"','editor'],true]);
    assert.equal(path.basename(scratch(c)),'board.md');assert.equal((fs.statSync(scratch(c)).mode&0o777),0o600);
    assert.deepEqual(c.asked.at(-1),{op:'board',cwd:'/p',step:'save',sign:'s1',text:'# 메모판\n- 새 일\n'});
    c.answers.shift()({ok:true,changed:1,stewards:3,lost:false});await settle();
    out[lang+'_told']=rows(c)[0];assert.deepEqual(c.opened,['BOARD']);assert(!fs.existsSync(path.dirname(scratch(c))));assert(!c.editing());
    // No steward to tell.
    c=host(lang,input.append);c.boardEdit();c.answers.shift()({ok:true,text:'x\n',sign:'s'});await settle();
    c.answers.shift()({ok:true,changed:1,stewards:0,lost:false});await settle();out[lang+'_none']=rows(c)[0];
    // The board changed meanwhile: nothing written, the person's text kept in the copy whose path is said.
    c=host(lang,input.append);c.boardEdit();c.answers.shift()({ok:true,text:'x\n',sign:'s'});await settle();
    c.answers.shift()({ok:false,reason:'changed',path:'/p/.agent_reports/board.md'});await settle();
    out[lang+'_changed']=rows(c)[0];out[lang+'_kept']=fs.readFileSync(scratch(c),'utf8');out[lang+'_path']=scratch(c);
    fs.rmSync(path.dirname(scratch(c)),{recursive:true,force:true});
    // The editor left it as it was: nothing is saved.
    c=host(lang,'true');c.boardEdit();c.answers.shift()({ok:true,text:'x\n',sign:'s'});await settle();
    assert.equal(c.asked.length,1);out[lang+'_same']=rows(c)[0];assert(!fs.existsSync(path.dirname(scratch(c))));
    // The popup closed: its note goes with it.
    c.closePopup();c.table={kind:'BOARD',loaded:true,rows:[[{text:'# board'}]]};out[lang+'_after']=rows(c)[0];
    // `q`: the questions board; another popup takes no `e`.
    c=host(lang,'true');c.table={kind:'BOARD',loaded:true,rows:[]};c.tableInput(Buffer.from('q'));assert.deepEqual(c.opened,['QUESTIONS']);
    c=host(lang,'true');c.table={kind:'STATUS',loaded:true,rows:[]};c.tableInput(Buffer.from('e'));assert.equal(c.asked.length,0);
  }
  process.stdout.write(JSON.stringify(out));
})().catch(e=>{console.error(e);process.exit(1);});
"""


class BoardEdit(unittest.TestCase):
    def test_e_edits_a_copy_in_the_persons_editor_and_says_what_came_of_it(self):
        labels = {}
        for lang in ("ko", "en"):
            with mock.patch.dict(os.environ, {"FLEET_NOW_LANG": lang}):
                labels[lang] = {name: ui_text("fleet.session_panel." + name) for name in NAMES}
        with tempfile.TemporaryDirectory(prefix="sbe-") as scratch:
            append = Path(scratch) / "append.sh"
            append.write_text("#!/bin/sh\nprintf '%s\\n' '- 새 일' >> \"$1\"\n", encoding="utf-8")
            append.chmod(0o755)
            done = subprocess.run(["node", "-e", SCRIPT, str(HOST)], input=json.dumps({"labels": labels, "append": str(append)}),
                                  capture_output=True, text=True, timeout=120)
        self.assertEqual(done.returncode, 0, done.stderr)
        out = json.loads(done.stdout)
        self.assertEqual([out["ko_told"], out["ko_none"], out["ko_same"]], ["저장함 · 감독 3에게 알림", "저장함 · 받을 감독 없음", "바뀐 것 없음"])
        self.assertEqual([out["en_told"], out["en_none"], out["en_same"]], ["saved · told 3 steward(s)", "saved · no steward to tell", "nothing changed"])
        self.assertEqual(out["ko_changed"], "저장 안 함: 그 사이 판이 바뀜 · 고친 글: " + out["ko_path"])
        self.assertEqual(out["en_changed"], "not saved: the board changed meanwhile · your text: " + out["en_path"])
        self.assertEqual((out["ko_kept"], out["en_kept"]), ("x\n- 새 일\n", "x\n- 새 일\n"))
        self.assertEqual((out["ko_after"], out["en_after"]), ("# board", "# board"))


if __name__ == "__main__":
    unittest.main()
