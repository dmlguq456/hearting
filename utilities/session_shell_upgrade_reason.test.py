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
import session_tidy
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
vm.createContext(c);vm.runInContext('let releaseWatchRetry,releaseWatchStable,releaseWatchDelay=1000,releaseWatchGeneration=0;const releaseWatchers=[];'+code,c);
(async()=>{
 try{
  vm.runInContext('watchRelease()',c);
  fs.renameSync(parent,parent+'-old');fs.mkdirSync(parent);fs.writeFileSync(path.join(parent,'host.cjs'),'');
  await new Promise(resolve=>setTimeout(resolve,1800));
  assert(vm.runInContext('releaseWatchGeneration',c)>=2);assert(detections>=2);
 }finally{
  vm.runInContext('clearTimeout(releaseWatchRetry);clearTimeout(releaseWatchStable);for(const w of releaseWatchers)w.close()',c);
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
const active=()=>timers.filter(t=>!t.cancelled);
const fire=()=>{const t=active()[0];t.cancelled=true;t.fn()};
const fake={statSync(p){return {dev:1,ino:stats[p]||1}},lstatSync(){return {}},watch(p,cb){
  if(p==='/a'&&failed){failed=false;throw Error('unavailable')}
  const w={path:p,cb,closed:false,events:{},on(k,f){this.events[k]=f},close(){this.closed=true}};created.push(w);return w;
}};
const c={fs:fake,path,process:{env:{HEARTING_SHELL_HOST_PATH:'/a/b/host.cjs'}},SUCCESSION:true,ended:false,relay:false,
 setTimeout(fn,ms){const t={fn,ms,unref(){}};timers.push(t);return t},clearTimeout(t){if(t)t.cancelled=true},detectRelease(){serial++}};
vm.createContext(c);vm.runInContext('let releaseWatchRetry,releaseWatchStable,releaseWatchDelay=1000,releaseWatchGeneration=0;const releaseWatchers=[];'+watch,c);
vm.runInContext('watchRelease()',c);assert.equal(active().length,1);assert.equal(active()[0].ms,1000);
fire();assert(created.some(w=>w.path==='/a'&&!w.closed));
const parent=created.findLast(w=>w.path==='/a'&&!w.closed);parent.events.error();assert.equal(active().length,1);assert.equal(active()[0].ms,2000);
fire();const current=created.findLast(w=>w.path==='/a'&&!w.closed);
fire();assert.equal(vm.runInContext('releaseWatchDelay',c),1000); // stable attachment resets the delay
stats['/a']=2;current.cb('rename','unrelated');assert.equal(active().length,1);assert(serial>0);
let r={relay:false,activated:true,ended:false,running:true,succeeding:false,state:'idle',paste:false,keyTail:'',
 block:{focused:false},settings:null,fleetView:null,currentDelivery:null,releasing:false,heldBytes:0,table:null,
 actionWorker:null,dragging:false,settingsPaste:false,displayVTs:new Set(),rebuilding:false,checkingNativeSelection:false,
 modelReading:false,mouseInput:{pending:()=>false},terminal:{modes:{bracketedPasteMode:true}},empty:true,lastHold:'',sid:'s',DRAFT_REST_MS:600000,keyAt:0,performance:{now:()=>599999}};
vm.createContext(r);vm.runInContext(refusal,r);
const cases=[{}, {state:'working'},{paste:true},{keyTail:'x'},{settingsPaste:true},{block:{focused:true}},
 {settings:{}},{fleetView:{}},{table:{}},{currentDelivery:'x'},{releasing:true},{heldBytes:1},
 {actionWorker:{}},{dragging:true},{displayVTs:new Set([1])},{rebuilding:true},{checkingNativeSelection:true},
 {modelReading:true},{mouseInput:{pending:()=>true}},{terminal:{modes:{bracketedPasteMode:false}}},{empty:false},{empty:false,lastHold:'draft'},{sid:''},{empty:false,sid:''},
 {relay:true},{activated:false},{ended:true},{running:false},{succeeding:true}];
for(const changes of cases){const x={...r,...changes};vm.createContext(x);vm.runInContext(refusal,x);
 for(const skip of [true,false]){
  x.skip=skip;
  const original=vm.runInContext("!relay&&activated&&!ended&&running&&!succeeding&&state==='idle'&&!paste&&!keyTail&&!block.focused&&!settings&&!fleetView&&!currentDelivery&&!releasing&&heldBytes===0&&!table&&!actionWorker&&!dragging&&!settingsPaste&&displayVTs.size===0&&!rebuilding&&!checkingNativeSelection&&!modelReading&&!mouseInput.pending()&&terminal.modes.bracketedPasteMode&&(skip||empty&&!!sid)",x);
  assert.equal(x.successionSafe(skip),!!original,JSON.stringify(changes));
  assert.equal(!x.successionSafe(skip),!!x.successionRefusal(skip),JSON.stringify(changes));
 }}
const lazy={...r,block:{focused:true},mouseInput:{pending(){throw Error('must not be read')}}};
vm.createContext(lazy);vm.runInContext(refusal,lazy);assert.equal(lazy.successionSafe(),false);
for(const [changes,reason] of [[{lastHold:'draft'},'draft-standing'],[{lastHold:'draft',keyAt:-1},''],[{lastHold:'draft',keyAt:-1,sid:''},'state-unconfirmed'],
 [{lastHold:'draft',keyAt:-1,state:'working'},'native-busy'],[{lastHold:'input-unknown',keyAt:-1},'composer-unconfirmed'],[{lastHold:'unsettled',keyAt:-1},'composer-unconfirmed']]){
 const x={...r,empty:false,...changes};vm.createContext(x);vm.runInContext(refusal,x);assert.equal(x.successionRefusal(),reason,JSON.stringify(changes));
}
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
                                  pid=101, proc_start="start-1", old_shell=False, shell_upgrade_reason=None)
        binding = {"harness": "claude", "sid": "test-sid", "native_pid": 101, "native_start": "start-1"}
        with mock.patch.object(session_shell, "bindings", return_value=[binding]), \
             mock.patch.object(session_shell, "release_behind", return_value=True), \
             mock.patch.object(session_shell, "upgrade_wait_reason", return_value="popup-open"), \
             mock.patch.object(session_shell, "control") as control:
            shell_upgrade_view([session])
        self.assertTrue(session.old_shell)
        self.assertEqual(session.shell_upgrade_reason, "popup-open")
        control.assert_not_called()

    def test_fleet_reason_requires_the_row_or_parked_viewer_birth(self):
        from fleet.collectors import shell_upgrade_view
        binding = {"harness": "claude", "sid": "test-sid", "native_pid": 101, "native_start": "start-1"}
        def row(pid, start, viewer=None):
            return SimpleNamespace(harness="claude", session_id="test-sid", session_aliases=None,
                                   pid=pid, proc_start=start, old_shell=False,
                                   shell_upgrade_reason=None, _parked_viewer_process=viewer)
        rows = [row(101, "start-1"), row(102, "start-1"), row(101, "start-2"),
                row(999, "held", (101, "start-1")), row(101, "start-1", (102, "start-1"))]
        rows[3].session_id = "held-sid"
        rows[3].session_aliases = ["test-sid"]
        rows[3]._parked_viewer = "test-sid"
        rows.append(row(101, "start-1"))
        rows[-1]._parked_viewer = "test-sid"  # no viewer birth means unknown
        with mock.patch.object(session_shell, "bindings", return_value=[binding]), \
             mock.patch.object(session_shell, "release_behind", return_value=True), \
             mock.patch.object(session_shell, "upgrade_wait_reason", return_value="popup-open") as read:
            shell_upgrade_view(rows)
        self.assertEqual([r.shell_upgrade_reason for r in rows],
                         ["popup-open", None, None, "popup-open", None, None])
        self.assertEqual(read.call_count, 2)

    def _tidy_row(self, **kw):
        base = dict(harness="claude", session_id="test-sid", session_aliases=None,
                    pid=101, proc_start="start-1", old_shell=False,
                    shell_upgrade_reason=None, summary="활동 요약", cwd="/tmp/proj")
        base.update(kw)
        return SimpleNamespace(**base)

    def _tidy_binding(self, **kw):
        binding = {"harness": "claude", "sid": "test-sid", "native_pid": 101, "native_start": "start-1"}
        binding.update(kw)
        return binding

    def test_fleet_tidy_stage_shows_each_stage_and_keeps_summary(self):
        from fleet.collectors import shell_upgrade_view, steward as fleet_steward
        stages = ["카드 저장됨 — /compact 예약, 입력창 비면 입력",
                  "/compact 입력됨 — 압축 확인 중",
                  "압축 확인됨 — 이어서해 전송 대기"]
        for text in stages:
            with self.subTest(text=text):
                session = self._tidy_row()
                with mock.patch.object(session_shell, "bindings", return_value=[self._tidy_binding()]), \
                     mock.patch.object(session_shell, "release_behind", return_value=False), \
                     mock.patch.object(fleet_steward, "_shell_seat", return_value=SimpleNamespace(key="pane-key")), \
                     mock.patch.object(session_tidy, "session_seat", return_value=SimpleNamespace(key="pane-key")), \
                     mock.patch.object(session_tidy, "waiting_notice_display", return_value=("", [], "")), \
                     mock.patch.object(session_tidy, "stage_notice_display", return_value=(text, [])):
                    shell_upgrade_view([session])
                self.assertEqual(session.tidy_stage, text)
                self.assertEqual(session.summary, "활동 요약")

    def test_fleet_tidy_stage_yields_to_a_waiting_result(self):
        from fleet.collectors import shell_upgrade_view, steward as fleet_steward
        session = self._tidy_row()
        stage = mock.Mock(return_value=("단계 문구", []))
        with mock.patch.object(session_shell, "bindings", return_value=[self._tidy_binding()]), \
             mock.patch.object(session_shell, "release_behind", return_value=False), \
             mock.patch.object(fleet_steward, "_shell_seat", return_value=SimpleNamespace(key="pane-key")), \
             mock.patch.object(session_tidy, "session_seat", return_value=SimpleNamespace(key="pane-key")), \
             mock.patch.object(session_tidy, "waiting_notice_display", return_value=("완료 결과 줄", [], "done")), \
             mock.patch.object(session_tidy, "stage_notice_display", stage):
            shell_upgrade_view([session])
        self.assertEqual(session.tidy_stage, "")
        stage.assert_called_once()

    def test_fleet_tidy_stage_empty_after_expiry_skips_result_read(self):
        from fleet.collectors import shell_upgrade_view, steward as fleet_steward
        session = self._tidy_row()
        waiting = mock.Mock(return_value=("", [], ""))
        with mock.patch.object(session_shell, "bindings", return_value=[self._tidy_binding()]), \
             mock.patch.object(session_shell, "release_behind", return_value=False), \
             mock.patch.object(fleet_steward, "_shell_seat", return_value=SimpleNamespace(key="pane-key")), \
             mock.patch.object(session_tidy, "session_seat", return_value=SimpleNamespace(key="pane-key")), \
             mock.patch.object(session_tidy, "waiting_notice_display", waiting), \
             mock.patch.object(session_tidy, "stage_notice_display", return_value=("", [])):
            shell_upgrade_view([session])
        self.assertEqual(session.tidy_stage, "")
        waiting.assert_not_called()

    def test_fleet_tidy_stage_needs_one_exact_birth_matched_binding(self):
        from fleet.collectors import shell_upgrade_view, steward as fleet_steward
        cases = {
            "ended": (self._tidy_row(), []),
            "other-sid": (self._tidy_row(), [self._tidy_binding(sid="someone-else")]),
            "duplicate": (self._tidy_row(), [self._tidy_binding(), self._tidy_binding()]),
            "stale-start": (self._tidy_row(), [self._tidy_binding(native_start="stale")]),
            "alias-only-wrong-pid": (
                self._tidy_row(session_id="held-sid", session_aliases=["test-sid"], pid=999),
                [self._tidy_binding()]),
            "alias-only-same-pid": (
                self._tidy_row(session_id="held-sid", session_aliases=["test-sid"]),
                [self._tidy_binding()]),
        }
        for name, (session, rows) in cases.items():
            with self.subTest(case=name):
                seat = mock.Mock()
                with mock.patch.object(session_shell, "bindings", return_value=rows), \
                     mock.patch.object(session_shell, "release_behind", return_value=False), \
                     mock.patch.object(fleet_steward, "_shell_seat", seat):
                    shell_upgrade_view([session])
                self.assertEqual(session.tidy_stage, "")
                seat.assert_not_called()

    def test_fleet_tidy_stage_accepts_only_the_parked_viewer_sid(self):
        from fleet.collectors import shell_upgrade_view, steward as fleet_steward
        session = self._tidy_row(session_id="held-sid", session_aliases=["test-sid"],
                                 pid=999, proc_start="held",
                                 _parked_viewer="test-sid", _parked_viewer_process=(101, "start-1"))
        with mock.patch.object(session_shell, "bindings", return_value=[self._tidy_binding()]), \
             mock.patch.object(session_shell, "release_behind", return_value=False), \
             mock.patch.object(fleet_steward, "_shell_seat", return_value=SimpleNamespace(key="pane-key")), \
             mock.patch.object(session_tidy, "session_seat", return_value=SimpleNamespace(key="pane-key")), \
             mock.patch.object(session_tidy, "waiting_notice_display", return_value=("", [], "")), \
             mock.patch.object(session_tidy, "stage_notice_display", return_value=("단계 문구", [])):
            shell_upgrade_view([session])
        self.assertEqual(session.tidy_stage, "단계 문구")

    def test_fleet_tidy_stage_read_failure_keeps_the_row(self):
        from fleet.collectors import shell_upgrade_view, steward as fleet_steward
        session = self._tidy_row()
        with mock.patch.object(session_shell, "bindings", return_value=[self._tidy_binding()]), \
             mock.patch.object(session_shell, "release_behind", return_value=True), \
             mock.patch.object(session_shell, "upgrade_wait_reason", return_value="popup-open"), \
             mock.patch.object(fleet_steward, "_shell_seat", side_effect=RuntimeError("unreadable")):
            shell_upgrade_view([session])
        self.assertEqual(session.tidy_stage, "")
        self.assertTrue(session.old_shell)
        self.assertEqual(session.shell_upgrade_reason, "popup-open")
        self.assertEqual(session.summary, "활동 요약")

    def test_fleet_tidy_stage_no_window_keeps_the_row(self):
        from fleet.collectors import shell_upgrade_view, steward as fleet_steward
        session = self._tidy_row()
        with mock.patch.object(session_shell, "bindings", return_value=[self._tidy_binding()]), \
             mock.patch.object(session_shell, "release_behind", return_value=False), \
             mock.patch.object(fleet_steward, "_shell_seat", return_value=None):
            shell_upgrade_view([session])
        self.assertEqual(session.tidy_stage, "")

    def test_fleet_tidy_stage_reads_a_real_pane_reservation(self):
        import tempfile
        import time

        import session_tidy_clear as clear
        from fleet.collectors import shell_upgrade_view, steward as fleet_steward
        with tempfile.TemporaryDirectory() as tmp, \
             mock.patch.dict(os.environ, {"XDG_STATE_HOME": tmp, "FLEET_NOW_LANG": "Korean"}):
            sid = "00000000-0000-4000-8000-000000000222"
            hid = "codex"
            home = Path(tmp) / "project"
            home.mkdir()
            window = session_tidy._pane_seat_of("wT:pXY", endpoint="fake-local", socket_path="")
            seat = session_tidy.session_seat(window, hid, sid)
            clear._write_reservation({
                "schema": clear.SCHEMA, "nonce": "fixture", "status": "reserved",
                "harness": hid, "sid": sid,
                "seat": clear._booking_seat_fields(seat, hid, sid),
                "deadline": int(time.time()) + 300})
            expected = session_tidy.stage_notice_display(seat, hid, sid)[0]
            self.assertTrue(expected)
            session = self._tidy_row(harness=hid, session_id=sid, cwd=str(home),
                                     pid=124, proc_start="215")
            binding = {"harness": hid, "sid": sid, "native_pid": 124, "native_start": "215"}
            with mock.patch.object(session_shell, "bindings", return_value=[binding]), \
                 mock.patch.object(session_shell, "release_behind", return_value=False), \
                 mock.patch.object(fleet_steward, "_shell_seat", return_value=window):
                shell_upgrade_view([session])
            self.assertEqual(session.tidy_stage, expected)
            self.assertEqual(session.summary, "활동 요약")
            # The pane-seat path must not mint a project key (state-file write).
            self.assertEqual(list(Path(tmp).rglob("project-keys.json")), [])
            # Same reservation, stale birth: nothing is attached.
            stale = self._tidy_row(harness=hid, session_id=sid, cwd=str(home),
                                   pid=124, proc_start="215")
            with mock.patch.object(session_shell, "bindings",
                                   return_value=[{**binding, "native_start": "stale"}]), \
                 mock.patch.object(session_shell, "release_behind", return_value=False), \
                 mock.patch.object(fleet_steward, "_shell_seat", return_value=window):
                shell_upgrade_view([stale])
            self.assertEqual(stale.tidy_stage, "")

    def test_now_display_appends_stage_without_touching_now(self):
        from fleet.explorer.tables import _now_display, _seg_width
        self.assertEqual(_now_display({"now": "활동 요약", "tidy_stage": "단계 문구"}), "활동 요약 · 단계 문구")
        self.assertEqual(_now_display({"now": "", "tidy_stage": "단계 문구"}), "단계 문구")
        self.assertEqual(_now_display({"now": "활동 요약"}), "활동 요약")
        self.assertEqual(_now_display({}), "")
        long_now = "활동 요약 본문입니다 계속 이어지는 긴 요약 텍스트입니다"
        stage = "카드 저장됨 — /compact 예약, 입력창 비면 입력"
        for width in (34, 20):
            shown = _now_display({"now": long_now, "tidy_stage": stage}, width)
            self.assertLessEqual(_seg_width(shown), width)
            self.assertIn("활동", shown)
            self.assertIn("카드", shown)
        shown = _now_display({"now": long_now, "tidy_stage": stage}, 12)
        self.assertLessEqual(_seg_width(shown), 12)
        self.assertTrue(shown.startswith("활"))
        self.assertIn("카드", shown)
        # No stage: the summary text is returned untouched at any width.
        self.assertEqual(_now_display({"now": long_now}, 10), long_now)


if __name__ == "__main__":
    unittest.main()
