#!/usr/bin/env python3
"""Release-watch recovery and passive, birth-bound waiting reasons."""
import os
import sys
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools")]
import session_shell
from fleet.collectors.procscan import read_proc_start


class UpgradeReasonTest(unittest.TestCase):
    def test_real_replaced_parent_is_watched_again(self):
        script = r'''
const fs=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict'),path=require('node:path'),os=require('node:os');
const src=fs.readFileSync(process.argv[1],'utf8');
const code=src.slice(src.indexOf('function retryReleaseWatch('),src.indexOf('// The old host\'s conditions'));
const root=fs.mkdtempSync(path.join(os.tmpdir(),'hearting-watch-test-'));
const parent=path.join(root,'a','b');fs.mkdirSync(parent,{recursive:true});fs.writeFileSync(path.join(parent,'host.cjs'),'');
let detections=0;
const c={fs,path,process:{env:{HEARTING_SHELL_HOST_PATH:path.join(parent,'host.cjs')}},SUCCESSION:true,ended:false,relay:false,
 setTimeout,clearTimeout,detectRelease(){detections++}};
vm.createContext(c);vm.runInContext('let releaseWatchRetry,releaseWatchDelay=1000,releaseWatchGeneration=0;const releaseWatchers=[];'+code,c);
(async()=>{
 try{
  vm.runInContext('watchRelease()',c);
  fs.renameSync(parent,parent+'-old');fs.mkdirSync(parent);fs.writeFileSync(path.join(parent,'host.cjs'),'');
  await new Promise(resolve=>setTimeout(resolve,1800));
  assert(vm.runInContext('releaseWatchGeneration',c)>=2);assert(detections>=2);
 }finally{
  vm.runInContext('clearTimeout(releaseWatchRetry);for(const w of releaseWatchers)w.close()',c);
  fs.rmSync(root,{recursive:true,force:true});
 }
})().catch(e=>{console.error(e);process.exitCode=1});
'''
        result = subprocess.run(["node", "-e", script, str(ROOT / "utilities/session-shell/host.cjs")],
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_rearm_and_refusal_mirror(self):
        script = r'''
const fs0=require('node:fs'),vm=require('node:vm'),assert=require('node:assert/strict'),path=require('node:path');
const src=fs0.readFileSync(process.argv[1],'utf8');
const watch=src.slice(src.indexOf('function retryReleaseWatch('),src.indexOf('// The old host\'s conditions'));
const refusal=src.slice(src.indexOf('function successionSafe('),src.indexOf('// Every reason to look again'));
let failed=true,serial=0,created=[],timers=[],stats={};
const fake={statSync(p){return {dev:1,ino:stats[p]||1}},lstatSync(){return {}},watch(p,cb){
  if(p==='/a'&&failed){failed=false;throw Error('unavailable')}
  const w={path:p,cb,closed:false,events:{},on(k,f){this.events[k]=f},close(){this.closed=true}};created.push(w);return w;
}};
const c={fs:fake,path,process:{env:{HEARTING_SHELL_HOST_PATH:'/a/b/host.cjs'}},SUCCESSION:true,ended:false,relay:false,
 setTimeout(fn,ms){const t={fn,ms,unref(){}};timers.push(t);return t},detectRelease(){serial++}};
vm.createContext(c);vm.runInContext('let releaseWatchRetry,releaseWatchDelay=1000,releaseWatchGeneration=0;const releaseWatchers=[];'+watch,c);
vm.runInContext('watchRelease()',c);assert.equal(timers.length,1);assert.equal(timers[0].ms,1000);
timers.shift().fn();assert(created.some(w=>w.path==='/a'&&!w.closed));
const parent=created.findLast(w=>w.path==='/a'&&!w.closed);parent.events.error();assert.equal(timers.length,1);
timers.shift().fn();const current=created.findLast(w=>w.path==='/a'&&!w.closed);
stats['/a']=2;current.cb('rename','unrelated');assert.equal(timers.length,1);assert(serial>0);
let r={relay:false,activated:true,ended:false,running:true,succeeding:false,state:'idle',paste:false,keyTail:'',
 block:{focused:false},settings:null,fleetView:null,currentDelivery:null,releasing:false,heldBytes:0,table:null,
 actionWorker:null,dragging:false,settingsPaste:false,displayVTs:new Set(),rebuilding:false,checkingNativeSelection:false,
 modelReading:false,mouseInput:{pending:()=>false},terminal:{modes:{bracketedPasteMode:true}},empty:true};
vm.createContext(r);vm.runInContext(refusal,r);
const cases=[{}, {state:'working'},{paste:true},{keyTail:'x'},{settingsPaste:true},{block:{focused:true}},
 {settings:{}},{fleetView:{}},{table:{}},{currentDelivery:'x'},{releasing:true},{heldBytes:1},
 {actionWorker:{}},{dragging:true},{displayVTs:new Set([1])},{rebuilding:true},{checkingNativeSelection:true},
 {modelReading:true},{mouseInput:{pending:()=>true}},{terminal:{modes:{bracketedPasteMode:false}}},{empty:false},
 {relay:true},{activated:false},{ended:true},{running:false},{succeeding:true}];
for(const changes of cases){const x={...r,...changes};vm.createContext(x);vm.runInContext(refusal,x);
 for(const skip of [true,false])assert.equal(!x.successionSafe(skip),!!x.successionRefusal(skip),JSON.stringify(changes));}
'''
        result = subprocess.run(["node", "-e", script, str(ROOT / "utilities/session-shell/host.cjs")],
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_reason_is_read_only_and_bound_to_the_same_host(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            root.chmod(0o700)
            start = read_proc_start(os.getpid())
            binding = {"harness": "claude", "sid": "test-sid", "native_pid": os.getpid(),
                       "native_start": start, "host_pid": os.getpid(), "host_start": start,
                       "incarnation": "a" * 48, "socket": str(root / "control.sock")}
            path = root / "native-display.json"
            record = {"schema": "hearting-native-display-v1", "harness": "claude", "sid": "test-sid",
                      "pid": os.getpid(), "start": start, "host_pid": os.getpid(), "host_start": start,
                      "incarnation": "a" * 48, "values": {"upgrade_reason": "popup-open"}}
            path.write_text(json.dumps(record)); path.chmod(0o600)
            with mock.patch.object(session_shell, "valid_binding", return_value=True):
                self.assertEqual(session_shell.upgrade_wait_reason(binding), "popup-open")
                record["incarnation"] = "b" * 48
                path.write_text(json.dumps(record))
                self.assertIsNone(session_shell.upgrade_wait_reason(binding))
                record["incarnation"] = "a" * 48
                record["values"]["upgrade_reason"] = None
                path.write_text(json.dumps(record))
                self.assertIsNone(session_shell.upgrade_wait_reason(binding))

    def test_all_reason_codes_have_sorted_translations(self):
        catalog = json.loads((ROOT / "tools/i18n/messages.json").read_text())["messages"]
        keys = [key for key in catalog if key.startswith("session_shell.upgrade_reason_")]
        self.assertEqual(keys, sorted(keys))
        self.assertEqual(set(keys), {"session_shell.upgrade_reason_" + r.replace("-", "_")
                                     for r in session_shell.UPGRADE_REASONS})
        self.assertTrue(all(catalog[key].get("ko") and catalog[key].get("en") for key in keys))

    def test_reason_fits_the_existing_notice_line_in_a_narrow_panel(self):
        script = r'''
const assert=require('node:assert/strict'),view=require(process.argv[1]),catalog=require(process.argv[2]).messages;
for(const language of ['en','ko'])for(const [key,words] of Object.entries(catalog)){
 if(!key.startsWith('session_shell.upgrade_reason_'))continue;
 const text=catalog['session_shell.upgrade_pending'][language]+': '+words[language];
 const result=view.render({width:32,height:30,side:true,model:{tidy_notice:text,tidy_quiet:true,tidy_upgrade:true},state:'idle'});
 const rows=result.rows.map(row=>row.map(part=>part.text||'').join(''));
 assert(rows.some(row=>row.includes(text)),language+' '+key+' '+JSON.stringify(rows));
}
'''
        result = subprocess.run(["node", "-e", script, str(ROOT / "utilities/session-shell/panel-view.cjs"),
                                 str(ROOT / "tools/i18n/messages.json")],
                                capture_output=True, text=True, timeout=20)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_fleet_collects_the_reason_without_a_control_request(self):
        from fleet.collectors import shell_upgrade_view
        session = SimpleNamespace(harness="claude", session_id="test-sid", session_aliases=None,
                                  old_shell=False, shell_upgrade_reason=None)
        binding = {"harness": "claude", "sid": "test-sid"}
        with mock.patch.object(session_shell, "bindings", return_value=[binding]), \
             mock.patch.object(session_shell, "release_behind", return_value=True), \
             mock.patch.object(session_shell, "upgrade_wait_reason", return_value="popup-open"), \
             mock.patch.object(session_shell, "control") as control:
            shell_upgrade_view([session])
        self.assertTrue(session.old_shell)
        self.assertEqual(session.shell_upgrade_reason, "popup-open")
        control.assert_not_called()


if __name__ == "__main__":
    unittest.main()
