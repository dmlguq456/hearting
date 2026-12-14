"""The panel gear is the same modal editor on every side of a session."""
import os
import sys
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])

from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "utilities"), str(ROOT / "tools"), str(ROOT / "tools/install")]
import session_shell as shell
import fixture_env
from fleet.explorer import focus, model_catalog


class SettingsPopupTest(unittest.TestCase):
    def test_fleet_sees_all_three_saved_profiles_and_windows(self):
        with tempfile.TemporaryDirectory() as tmp, fixture_env.patched_environment(Path(tmp), ROOT), \
             mock.patch.object(model_catalog, "read_catalogs", return_value={}):
            view = shell.panel_model_settings()["models"]
            changes = []
            for harness in ("claude", "codex", "opencode"):
                model, effort = view[harness]["profiles"]["deep"]
                changes.extend([[harness, "profile", "deep", model, "low" if effort == "high" else "high"],
                                [harness, "context-window", 600000]])
            answer = shell.panel_model_settings(changes)
            self.assertEqual(answer["saved"], list(range(6)))
            after = focus.read_model_config(refresh=False)
            for harness, _, name, model, effort in changes[::2]:
                self.assertEqual(after["profile_map"][harness][name], [model, effort])
                self.assertEqual(after["context"][harness], 600000)

    def test_only_displayed_variants_windows_and_the_exact_follow_target(self):
        from fleet.explorer.runtime import ExplorerRuntime
        data = {"profiles": ["deep"], "efforts": ["low", "high"], "context": {"opencode": 800000},
                "profile_map": {"opencode": {"deep": ["vendor/model", "fast"]}},
                "model_choices": {"opencode": ["vendor/model"]},
                "catalog_sources": {"opencode": {"state": "available", "variants": {"vendor/model": ["fast"]}}},
                "profile_target": {"opencode": {"deep": "tier/large"}},
                "token_units": {"800k": 800000, "750K": 750000}}
        focus.follow_into(data, [{"harness": "opencode", "cells": [
            {"target": "tier/large", "model": "vendor/model", "state": "follow", "why": "followed",
             "since": {"from": "vendor/old", "date": "2026-12-01", "effort_was": "slow"}}]}])
        settings = mock.Mock()
        settings.set_model.return_value = {"status": "changed"}
        with mock.patch.object(focus, "read_model_config", return_value=data), \
             mock.patch.object(ExplorerRuntime, "_model_settings_module", return_value=settings):
            view = shell.panel_model_settings()["models"]["opencode"]
            self.assertEqual(view["choices"], [["vendor/model", ("fast", "runtime-default")]])
            self.assertEqual(view["follow"]["tier/large"]["undo"], "vendor/old@slow")
            self.assertEqual(view["windows"], [800000])
            answer = shell.panel_model_settings([
                ["opencode", "profile", "deep", "vendor/model", "high"],
                ["opencode", "profile", "deep", "unknown", "fast"],
                ["opencode", "context-window", 750000],
                ["opencode", "follow", "profile/deep", "keep"],
                ["opencode", "follow", "tier/large", "vendor/wrong"],
                ["opencode", "profile", "deep", "vendor/model", "fast"],
                ["opencode", "follow", "tier/large", "vendor/old@slow"]])
            self.assertFalse(answer["ok"])
            self.assertEqual(answer["saved"], [5, 6])
            self.assertEqual([call.args for call in settings.set_model.call_args_list],
                             [("opencode", "tier/large", "vendor/old@slow"),
                              ("opencode", "profile/deep", "vendor/model@fast")])

    def test_fleet_reports_which_section_survived_a_partial_write(self):
        settings = shell._fleet_settings_module()
        saved = {}
        calls = []

        def write(values, *, config, section, dry_run=False):
            calls.append((section, dry_run))
            if section == "steward" and not dry_run:
                raise OSError("busy")

        with mock.patch.object(settings, "set_allocation", side_effect=write), self.assertRaises(OSError):
            shell.fleet_settings_apply({"allocation_gate": 70, "steward_interval": 3600}, committed=saved)
        self.assertEqual(saved, {"allocation_gate": 70})
        self.assertEqual(calls, [("allocation", True), ("steward", True), ("allocation", False), ("steward", False)])

    def test_editor(self):
        script = r"""
const assert=require('node:assert/strict'),fs=require('node:fs'),vm=require('node:vm');
const dir=process.argv[1],v=require(dir+'/panel-view.cjs'),ui=require(dir+'/settings-popup.cjs');
const labels=Object.fromEntries(Object.entries(require(dir+'/../../tools/i18n/messages.json').messages)
 .filter(([k])=>k.startsWith('fleet.session_panel.')).map(([k,x])=>[k.split('.').pop(),x.ko]));
const long='provider/'+('a'.repeat(90))+'END';
const models=Object.fromEntries(['claude','codex','opencode'].map(h=>[h,{profiles:{top:['x','high'],deep:['x','high']},
 choices:[['x',['low','high','max']],[long,['fast','slow']]],clearable:[],context:800000,windows:[600000,800000,1000000],
 follow:{'tier/top':{state:'follow',profile:'top',undo:'old@high'}}}]));
const s=ui.create({...v.defaults,side_width:38},labels);
const key=k=>ui.key(s,k),down='\x1b[B',right='\x1b[C',esc='\x1b',enter='\r';
const draw=(width=120,height=26,side=true)=>v.render({settings:s,width,height,side,model:{labels}});
const plain=a=>a.rows.map(row=>row.map(p=>p.text).join('')).join('\n');
const hit=action=>ui.press(s,draw().hits.find(h=>h.action===action).action);
const active=()=>ui.items(s)[s.index];
assert(plain(draw()).includes('읽는 중'));
key('\x1b[Z');key(right);assert.equal(ui.edits(s).length,0);
ui.loaded(s,'fleet',{ok:true,fleet:{...v.fleetDefaults,allocation_gate:0}});
ui.loaded(s,'models',{ok:true,models});
assert.equal(active().key,'allocation_strategy');
assert.deepEqual(draw(120,26,true),draw(120,26,false));
assert.deepEqual(draw(120,26).frame,{left:22,top:2,width:76,height:22});
for(const width of [32,38,80,120])for(const height of [8,14,24,40]){
 const a=draw(width,height),b=plain(a);assert(b.includes('▶')&&b.includes('s 저장')&&b.includes('Esc'),b);
 assert(a.frame.height<=height&&a.frame.width<=width);
 for(const row of b.split('\n'))assert([...row].reduce((n,c)=>n+(c.codePointAt(0)>0x2e7f?2:1),0)<=width,row);
}
key('/');key('간격');assert.equal(active().key,'steward_interval');key(enter);
assert.equal(s.page,'');assert.equal(s.index,9);
for(let i=0;i<6;i++)key('-');
assert(plain(draw()).includes('2시간 → 1시간'));
hit('row:7:up');assert.equal(s.value.allocation_gate,1);
hit('row:7:down');assert.equal(s.value.allocation_gate,0);
key('/');key('steward');assert.equal(active().key,'steward_interval');key(esc);
key('\x1b[Z');assert.equal(active().key,'claude');key(down);key(enter);
assert.equal(s.page,'codex');key(down);key(enter);key(down);key(enter);
assert.equal(s.pick.model,long);assert.deepEqual(ui.items(s).map(r=>r.name),['fast','slow']);
key(down);assert.equal(ui.edits(s).length,1);key(esc);assert.equal(active().name,long);
for(let i=0;i<16;i++)key(right);assert(plain(draw(38,24)).includes('END'));
key(enter);key(down);key(enter);assert.deepEqual(s.value['codex/profile/deep'],[long,'slow']);
assert.equal(ui.edits(s).length,2);assert(plain(draw()).includes('미저장 2'));
key('\t');assert.equal(active().target,'tier/top');key(right);assert.equal(s.value[active().key],'old@high');
key('\t');key(right);assert.equal(s.value[active().key],1000000);
key(esc);key('d');assert.equal(s.value.steward_interval,7200);assert.equal(s.value.side_width,40);
assert.equal(s.value['codex/profile/deep'][1],'slow');key('/');key('간격');key(enter);key('-');
const calls=[];
async function write(op,settings){
 calls.push([op,settings]);
 if(op==='model-settings')return {ok:false,saved:[0,1],models:{...models,codex:{...models.codex,context:1000000}}};
 if(op==='display-settings')return {ok:true,settings};
 return {ok:true};
}
(async()=>{
 assert.equal(await ui.save(s,write),false);
 assert.deepEqual(calls[0],['fleet-settings',{steward_interval:6600}]);
 assert.deepEqual(calls[1][1],[['codex','profile','deep',long,'slow'],['codex','follow','tier/top','old@high'],['codex','context-window',1000000]]);
 assert.equal(s.before.side_width,40);assert.deepEqual(s.failed,['codex/context-window']);
 assert(plain(draw()).includes('저장 실패'));assert.deepEqual(ui.edits(s),['codex/context-window']);
 assert.equal(await ui.save(s,async(op,values)=>{calls.push([op,values]);return {ok:true,saved:[0]};}),true);
 assert.deepEqual(calls.slice(3),[['model-settings',[['codex','context-window',1000000]]]]);
 assert.deepEqual(ui.edits(s),[]);

 // Real host input, including split UTF-8, paste delimiters and a read from a dismissed opening.
 const src=fs.readFileSync(dir+'/host.cjs','utf8'),readers=[],writes=[];
 const context={settingsPopup:ui,settings:null,displayConfiguration:v.defaults,epoch:0,block:{leave(){}},
   queueDisplay(){},queueLayout(){},setTimeout,clearTimeout,foldByHand(){},panelView:v,
   source:()=>new Promise(resolve=>readers.push(resolve)),
   readAction:(req,op)=>{if(req.action==='write')writes.push([op,req]);return Promise.resolve({ok:false});}};
 vm.createContext(context);
 vm.runInContext(src.slice(src.indexOf('function openSettings(){'),src.indexOf('function panelMouse(')),context);
 context.openSettings();context.cancelSettings();context.openSettings();
 readers[0]({ok:true,fleet:{...v.fleetDefaults,allocation_gate:55}});await Promise.resolve();
 assert.equal(context.settings.fleetBefore,null);readers[1]({ok:true,fleet:v.fleetDefaults});await Promise.resolve();
 context.settings.labels=labels;
 for(const byte of Buffer.from('/\x1b[200~간격\x1b[201~\r-'))context.settingsInput(Buffer.from([byte]));
 assert.equal(context.settings.value.steward_interval,6600);
 context.settingsInput(Buffer.from('\x1b[200~s\r\x1b[201~'));context.cancelSettings();assert.deepEqual(writes,[]);
})().catch(e=>{console.error(e);process.exitCode=1;});
"""
        done = subprocess.run(["node", "-e", script, str(ROOT / "utilities/session-shell")],
                              capture_output=True, text=True, timeout=20)
        self.assertEqual(done.returncode, 0, done.stderr)


if __name__ == "__main__":
    unittest.main()
