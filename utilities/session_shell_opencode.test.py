"""The real TUI module observes native route renders without a polling timer."""
import os, sys  # noqa: E401
if __name__ == "__main__" and not os.environ.get("HEARTING_TEST_ISOLATED"):  # a direct run re-enters under tools/run-tests.py isolation
    os.execv(sys.executable, [sys.executable, os.path.join(os.path.dirname(os.path.abspath(__file__)), "../tools/run-tests.py"), "--direct-run", sys.executable, *sys.orig_argv[1:]])
from pathlib import Path
import json
import shutil
import subprocess
import tempfile
import unittest

ROOT=Path(__file__).resolve().parents[1]
PROBE=r"""
const fs=require('node:fs'),net=require('node:net'),vm=require('node:vm');
const actual=fs.readFileSync(process.argv[1],'utf8'),events=[],slots=[],timers=[];
let route={type:'session',sessionID:'ses_first'},listener,model={modelID:'fixture-model',variant:'high'},modelThrows=false;
process.env.HEARTING_SHELL_SOCKET=process.argv[2];process.env.HEARTING_SHELL_TOKEN='private-fixture';
const context=vm.createContext({process,Buffer,Promise,Number,Set,JSON,
 setTimeout,clearTimeout,setInterval:(fn,ms)=>{timers.push([fn,ms]);return 1;},clearInterval:()=>{}});
const module=new vm.SourceTextModule(actual,{context});
const socket=()=>{const callbacks={};return {on(event,callback){callbacks[event]=callback;if(event==='connect')queueMicrotask(callback);return this;},
  write(raw){events.push(JSON.parse(raw));callbacks.data?.('{}\n');},destroy(){}};};
const netModule=new vm.SyntheticModule(['default'],function(){this.setExport('default',{connect:socket});},{context});
const fsModule=new vm.SyntheticModule(['readFileSync'],function(){this.setExport('readFileSync',fs.readFileSync);},{context});
(async()=>{
 await module.link(name=>name==='node:net'?netModule:name==='node:fs'?fsModule:Promise.reject(Error('unexpected import '+name)));
 await module.evaluate();
 const servers=[{status:{status:'connected'}},{status:{status:'failed'}},{status:{status:'disabled'}}];
 const dispose=module.namespace.default.setup({ui:{router:{current:()=>route},model:{current:()=>{if(modelThrows)throw Error('model read failed');return model;}},
   slot:options=>{slots.push(options);return ()=>{};}},
   data:{session:{status:()=> 'idle',get:id=>({location:'loc-'+id})},location:{mcp:{server:{list:()=>servers}}},listen:fn=>{listener=fn;return ()=>{};}}});
 const drain=()=>new Promise(resolve=>setImmediate(resolve));
 if(process.argv[3]==='rapid'){
   route={type:'session',sessionID:'ses_third'};for(const slot of slots)slot.render({});
   listener({details:{type:'fixture-native-update',data:{}}});await drain();
 }else if(process.argv[3]==='effort'){
   // No slot render at all: only native events arrive, as when the person changes effort.
   model={modelID:'fixture-model',variant:'max'};listener({details:{type:'fixture-native-update',data:{}}});await drain();
 }else if(process.argv[3]==='switch'){
   route={type:'session',sessionID:'ses_second'};model={modelID:'second-model',variant:'low'};
   listener({details:{type:'fixture-native-update',data:{}}});await drain();
 }else if(process.argv[3]==='throwing'){
   modelThrows=true;
   for(const type of ['session.execution.started','session.execution.succeeded'])listener({details:{type,data:{sessionID:'ses_first'}}});
   await drain();route={type:'session',sessionID:'ses_second'};listener({details:{type:'session.execution.started',data:{sessionID:'ses_second'}}});await drain();
 }else if(process.argv[3]==='events'){
   for(const slot of slots)slot.render({});await drain();
   for(const [type,reply] of [['session.execution.started'],['permission.asked'],['permission.replied','once'],['form.created'],['form.replied'],
                      ['form.created'],['form.cancelled'],['permission.asked'],['permission.replied','reject'],['session.execution.succeeded'],
                      ['session.execution.started'],['session.execution.interrupted'],['session.execution.started'],['session.execution.failed']])
     listener({details:{type,data:{sessionID:'ses_first',...(reply?{reply}:{})}}});
   await drain();
 }else if(process.argv[3]==='variant'){
   for(const slot of slots)slot.render({});await drain();
   model={modelID:'fixture-model',variant:'low'};
   listener({details:{type:'session.updated',data:{sessionID:'ses_first'}}});await drain();
 }else{
   for(const slot of slots)slot.render({});await drain();
   route={type:'session',sessionID:'ses_second'};for(const slot of slots)slot.render({});await drain();
   route={type:'home'};for(const slot of slots)slot.render({});await drain();
 }
 dispose();await drain();
 console.log(JSON.stringify({events,timers:timers.map(item=>item[1]),slots:slots.length}));
})().catch(error=>{console.error(error.stack);process.exitCode=1;});
"""


class OpenCodeShellSelectionTest(unittest.TestCase):
    def probe(self,mode='normal'):
        node=shutil.which('node')
        if not node:self.skipTest('node unavailable')
        with tempfile.TemporaryDirectory(prefix='shell-oc-event-') as root:
            result=subprocess.run([node,'--experimental-vm-modules','-e',PROBE,
                str(ROOT/'adapters/opencode/tui/hearting-session-shell.js'),str(Path(root)/'private.sock'),mode],
                capture_output=True,text=True,timeout=10)
        self.assertEqual(result.returncode,0,result.stderr)
        return json.loads(result.stdout)

    def test_native_route_mounts_change_the_selected_session_without_timer_or_bus_traffic(self):
        data=self.probe()
        self.assertEqual(data['timers'],[])
        selections=[row['sid'] for row in data['events'] if row.get('event') in ('start','select')]
        self.assertEqual(selections,['ses_first','ses_second'])
        self.assertTrue(any(row.get('event')=='deselect' and row['sid']=='ses_second' for row in data['events']))

    def test_model_and_mcp_counts_are_display_observations_without_a_sidebar_slot(self):
        data=self.probe()
        shown=[row for row in data['events'] if row.get('op')=='display-observation']
        self.assertTrue(any(row.get('model')=='fixture-model' and row.get('effort')=='high' for row in shown))
        self.assertTrue(any(row.get('mcp')=={'total':3,'connected':1,'failed':1} for row in shown))
        self.assertFalse(any(row.get('op')=='display-subscribe' for row in data['events']))
        self.assertEqual(data['slots'],1,'only the app lifecycle slot; no sidebar.content section')

    def test_a_variant_only_change_is_observed_on_the_next_event_without_a_slot_render(self):
        data=self.probe('variant')
        shown=[row for row in data['events'] if row.get('op')=='display-observation']
        self.assertTrue(any(row.get('effort')=='high' for row in shown))
        self.assertTrue(any(row.get('model')=='fixture-model' and row.get('effort')=='low' for row in shown))

    def test_an_answered_or_approved_wait_resumes_the_turn_at_once(self):
        # Spec rule 26 table: as Claude's and Codex's PostToolUse after a wait, the
        # native reply leaves `waiting` now, not at the turn's end. Review RV-PR1560
        # follow-up 4: a rejected permission resumes nothing, and a turn the person
        # stopped (Esc) is idle, not a wait; a failed turn keeps its wait.
        data=self.probe('events')
        events=[row['event'] for row in data['events'] if row.get('op')=='event' and row.get('event') not in ('select','idle','deselect')]
        self.assertEqual(events,['submit','blocked','working','blocked','working','blocked','working','blocked','stop',
                                 'submit','stop','submit','blocked'])

    def test_an_effort_change_is_observed_from_an_event_without_a_render(self):
        data=self.probe('effort')
        shown=[row for row in data['events'] if row.get('op')=='display-observation' and row.get('model')]
        efforts=[row['effort'] for row in shown]  # later observations carry the known fields again
        self.assertEqual(efforts[0],'high');self.assertEqual(efforts[-1],'max')
        self.assertEqual(data['timers'],[])

    def test_a_new_selection_observes_its_model_at_once(self):
        data=self.probe('switch')
        shown=[row for row in data['events'] if row.get('op')=='display-observation' and row.get('model')]
        self.assertEqual((shown[-1]['model'],shown[-1]['effort']),('second-model','low'))
        self.assertIn('ses_second',[row['sid'] for row in data['events'] if row.get('event')=='select'])
        self.assertEqual(data['timers'],[])

    def test_a_throwing_model_read_never_drops_a_lifecycle_send(self):
        data=self.probe('throwing')
        events=[(row['event'],row['sid']) for row in data['events'] if row.get('op')=='event' and row.get('event') not in ('idle','deselect')]
        self.assertEqual(events,[('select','ses_first'),('submit','ses_first'),('stop','ses_first'),
                                 ('select','ses_second'),('submit','ses_second')])
        self.assertEqual(data['timers'],[])

    def test_a_queued_old_selection_cannot_be_reported_after_the_native_route_moves(self):
        data=self.probe('rapid')
        selections=[row['sid'] for row in data['events'] if row.get('event') in ('start','select')]
        self.assertEqual(selections,['ses_third'])


if __name__=='__main__':unittest.main()
